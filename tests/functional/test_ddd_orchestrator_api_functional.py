"""Functional (TDD red -> green): Authenticated RBAC APIs on IntakeHttp (8770) & Chief Arena web.py (8765)."""
from __future__ import annotations
import http.cookiejar
import json
import pathlib
import sys
import threading
import urllib.error
import urllib.request

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
import pytest
import intakefx as F
from orchestrator import auth as A, config as C, events as E, ingest as I, release as R, web as W
from orchestrator.chiefs import registry as CR
from orchestrator.intake import server as SR, service as SV, tokens as T

GHERKIN = (
    "Feature: API RBAC\n"
    "  Scenario: Dispatch requires auth and role\n"
    "    Given an authenticated caller\n"
    "    When dispatching to Hermes\n"
    "    Then RBAC enforces permissions\n"
)
KPIS = [{"measure": "coverage_lines", "op": ">=", "target": 85.0}]


def _http(method, url, body=None, headers=None, opener=None):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method, headers={"Content-Type": "application/json", **(headers or {})})
    op = opener or urllib.request.build_opener()
    try:
        with op.open(req, timeout=10) as r:
            raw = r.read().decode()
            return r.status, json.loads(raw) if raw else None
    except urllib.error.HTTPError as e:
        raw = e.read().decode()
        return e.code, json.loads(raw) if raw else None


@pytest.fixture
def intake_api(tmp_path):
    c = F.jira_cfg(tmp_path)
    c["hermes"]["store_dir"] = str(tmp_path / "hermes")
    c["chiefs"]["store_dir"] = str(tmp_path / "chiefs")
    reg = CR.ChiefRegistry(tmp_path / "chiefs", ttl_s=900)
    reg.register("den-chief", "DEN", "chief-den", ["tdd"], "FP3XXQXgsueYPRTktCuoxuanTJsbiNjw",
                 "keychain:chief.den.orch-token", by="chief:den-chief")
    tok_read, e_read = T.mint("reader", ["intake.read"])
    tok_sub, e_sub = T.mint("submitter", ["intake.submit", "intake.read"])
    F.put_secret(tmp_path, "chief.orch.intake-mcp-tokens", json.dumps({"agents": {**e_read, **e_sub}}))
    ctx = F.make_ctx(tmp_path, c)
    app = SV.build_http(c, ctx, starter=lambda item, actor: "wf-1")
    srv = SR.make_server(c, app, port=0)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{srv.server_address[1]}", tok_read, tok_sub
    srv.shutdown(); srv.server_close()


def test_intake_http_hermes_chiefs_and_verification_rbac(intake_api):
    url, tok_read, tok_sub = intake_api
    assert _http("GET", url + "/api/chiefs/health")[0] == 401
    assert _http("GET", url + "/api/verification/summary")[0] == 401
    assert _http("GET", url + "/api/hermes/orders")[0] == 401
    assert _http("POST", url + "/api/hermes/dispatch", {})[0] == 401

    h_read = {"Authorization": f"Bearer {tok_read}"}
    h_sub = {"Authorization": f"Bearer {tok_sub}"}

    code, health = _http("GET", url + "/api/chiefs/health", headers=h_read)
    assert code == 200 and health["chiefs"][0]["chief_id"] == "den-chief"
    code, vsum = _http("GET", url + "/api/verification/summary", headers=h_read)
    assert code == 200 and vsum["dockerfile"]["ok"] is True

    order = {"work_id": "ORCH-5", "chief": "den-chief", "family": "DEN", "command": "implement",
             "context": "token=cio_dummy_1234567890abcdef",
             "acceptance": GHERKIN, "kpis": KPIS}
    assert _http("POST", url + "/api/hermes/dispatch", order, headers=h_read)[0] == 403
    code, disp = _http("POST", url + "/api/hermes/dispatch", order, headers=h_sub)
    assert code == 202 and disp["order"]["work_id"] == "ORCH-5"
    assert "cio_dummy" not in json.dumps(disp) and "***MASKED***" in json.dumps(disp)

    assert _http("POST", url + "/api/hermes/receipts", {"work_id": "ORCH-5", "status": "delivered"}, headers=h_read)[0] == 403
    code, rec = _http("POST", url + "/api/hermes/receipts", {"work_id": "ORCH-5", "status": "delivered", "detail": "ok"}, headers=h_sub)
    assert code == 200 and rec["receipt"]["status"] == "delivered"

    code, orders = _http("GET", url + "/api/hermes/orders", headers=h_read)
    assert code == 200 and len(orders["orders"]) == 1


@pytest.fixture
def arena(fxrepo, tmp_path):
    c = C.load(path=fxrepo.cfg_path, env={})
    c["hermes"]["store_dir"] = str(tmp_path / "hermes")
    c["chiefs"]["store_dir"] = str(tmp_path / "chiefs")
    s = E.store(c); I.backfill(s, fxrepo.backfill)
    R.build(c, s, "fx", "MVP-1", fxrepo.c1); R.regress(c, s, "fx", "fx-1.0.0"); R.verify(c, s, "fx", "fx-1.0.0")
    users = A.Users({"ali": {"hash": A.hash_password("pw-manager", iterations=1000), "role": "release-manager"},
                     "vic": {"hash": A.hash_password("pw-viewer", iterations=1000), "role": "viewer"}})
    srv = W.make_server(c, users=users, store=s, lanes=lambda cfg: {}, port=0)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield srv
    srv.shutdown()


def test_web_arena_chiefs_verification_and_hermes_rbac(arena):
    base = f"http://127.0.0.1:{arena.server_address[1]}"
    jar = http.cookiejar.CookieJar()
    op = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar))

    assert _http("GET", base + "/api/chiefs/health", opener=op)[0] == 401
    assert _http("GET", base + "/api/verification/summary", opener=op)[0] == 401
    assert _http("GET", base + "/api/hermes/orders", opener=op)[0] == 401

    code, body = _http("POST", base + "/api/login", {"user": "vic", "password": "pw-viewer"}, opener=op)
    assert code == 200
    csrf_v = body["csrf"]
    assert _http("GET", base + "/api/chiefs/health", opener=op)[0] == 200
    assert _http("GET", base + "/api/verification/summary", opener=op)[0] == 200
    assert _http("GET", base + "/api/hermes/orders", opener=op)[0] == 200
    order = {"work_id": "ORCH-5", "chief": "den-chief", "family": "DEN", "command": "implement",
             "acceptance": GHERKIN, "kpis": KPIS}
    assert _http("POST", base + "/api/hermes/dispatch", order, headers={"X-CSRF-Token": csrf_v}, opener=op)[0] == 403

    jar2 = http.cookiejar.CookieJar()
    op2 = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar2))
    code, body2 = _http("POST", base + "/api/login", {"user": "ali", "password": "pw-manager"}, opener=op2)
    assert code == 200
    csrf_a = body2["csrf"]
    assert _http("POST", base + "/api/hermes/dispatch", order, opener=op2)[0] == 403
    code, disp = _http("POST", base + "/api/hermes/dispatch", order, headers={"X-CSRF-Token": csrf_a}, opener=op2)
    assert code == 202 and disp["order"]["work_id"] == "ORCH-5"
