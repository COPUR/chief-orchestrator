"""Acceptance journey (TDD red -> green): E2E API + Arena GUI authenticated workflow across all bounded contexts."""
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
from orchestrator import auth as A, config as C, events as E, web as W
from orchestrator.chiefs import handoff as HF, registry as CR
from orchestrator.intake import server as SR, service as SV, tokens as T

GHERKIN = (
    "Feature: Orchestrator E2E DDD Journey\n"
    "  Scenario: Dispatch work, detect stale chief, retire with handoff, verify readiness\n"
    "    Given an authenticated operator and intake agent\n"
    "    When work is dispatched via API and verified\n"
    "    Then Chief health, Hermes orders and Verification summary reflect the live state\n"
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


def test_e2e_ddd_orchestrator_api_and_arena_journey(tmp_path):
    c = C.load(env={})
    c["hermes"]["store_dir"] = str(tmp_path / "hermes")
    c["chiefs"]["store_dir"] = str(tmp_path / "chiefs")
    c["intake"]["store_dir"] = str(tmp_path / "intake")
    c["intake"]["secrets"]["dir"] = str(tmp_path / "secrets")
    c["intake"]["secrets"]["keychain"] = False
    c["reports"]["kpi_file"] = str(tmp_path / "kpi.json")

    reg = CR.ChiefRegistry(tmp_path / "chiefs", ttl_s=900)
    reg.register("den-chief", "DEN", "chief-den", ["tdd", "bdd"], "FP3XXQXgsueYPRTktCuoxuanTJsbiNjw",
                 "keychain:chief.den.orch-token", by="chief:den-chief")

    tok, entry = T.mint("orch-e2e", ["intake.submit", "intake.read"])
    F.put_secret(tmp_path, "chief.orch.intake-mcp-tokens", json.dumps({"agents": entry}))
    ctx = F.make_ctx(tmp_path, c)
    intake_srv = SR.make_server(c, SV.build_http(c, ctx, starter=lambda item, actor: "wf-e2e"), port=0)
    threading.Thread(target=intake_srv.serve_forever, daemon=True).start()

    store = E.FileStore(tmp_path / "events")
    users = A.Users({"ali": {"hash": A.hash_password("pw-manager", iterations=1000), "role": "release-manager"}})
    arena_srv = W.make_server(c, users=users, store=store, lanes=lambda cfg: {"den": []}, port=0)
    threading.Thread(target=arena_srv.serve_forever, daemon=True).start()

    try:
        intake_url = f"http://127.0.0.1:{intake_srv.server_address[1]}"
        arena_url = f"http://127.0.0.1:{arena_srv.server_address[1]}"

        # 1) Intake API health & dispatch
        assert _http("GET", intake_url + "/healthz") == (200, {"ok": True})
        hdrs = {"Authorization": f"Bearer {tok}"}
        code, disp = _http("POST", intake_url + "/api/hermes/dispatch", {
            "work_id": "ORCH-7", "chief": "den-chief", "family": "DEN", "command": "deploy",
            "acceptance": GHERKIN, "kpis": KPIS,
        }, headers=hdrs)
        assert code == 202 and disp["order"]["path_used"] == "api"

        # 2) Arena GUI login + verification + orders parity
        jar = http.cookiejar.CookieJar()
        op = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar))
        code, _ = _http("POST", arena_url + "/api/login", {"user": "ali", "password": "pw-manager"}, opener=op)
        assert code == 200
        code, orders = _http("GET", arena_url + "/api/hermes/orders", opener=op)
        assert code == 200 and orders["orders"][0]["work_id"] == "ORCH-7"
        code, ch = _http("GET", arena_url + "/api/chiefs/health", opener=op)
        assert code == 200 and ch["chiefs"][0]["effective_status"] == "live"
        code, ver = _http("GET", arena_url + "/api/verification/summary", opener=op)
        assert code == 200 and ver["dockerfile"]["ok"] is True

        # 3) Non-deletion guard & handoff check
        guard = HF.AgentHandoffGuard.from_config(c, store_dir=tmp_path / "handoffs")
        with pytest.raises(HF.ProtectedArtifactError):
            guard.validate_deletion_target("skills/kaneo-card-protocol/SKILL.md")
        ret = guard.retire_agent("retired-agent", "clean handoff", ["d1"], ["ORCH-1"], ["ORCH-7"])
        assert guard.verify_handoff("retired-agent")["valid"] is True and ret["sha256"]
    finally:
        intake_srv.shutdown(); intake_srv.server_close()
        arena_srv.shutdown()
