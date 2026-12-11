"""Functional tests (TDD): Authenticated RBAC HTTP, MCP and Web Arena surfaces for Hermes, Chief Health & Verification."""
from __future__ import annotations

import json
import pathlib
import sys
import threading
import urllib.error
import urllib.request

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[2] / "src"))

import pytest
import intakefx as F
from orchestrator import auth as A, hermes as H, web as W
from orchestrator.chiefs import registry as CR
from orchestrator.intake import core as IC, mcp as MC, server as SR, tokens as T


def _req(url, method="GET", body=None, headers=None):
    data = None if body is None else (body if isinstance(body, bytes) else json.dumps(body).encode())
    hdrs = {"Content-Type": "application/json", **(headers or {})}
    req = urllib.request.Request(url, data=data, method=method, headers=hdrs)
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            raw = r.read()
            return r.status, json.loads(raw) if raw else None, r.headers
    except urllib.error.HTTPError as e:
        raw = e.read()
        return e.code, json.loads(raw) if raw else None, e.headers


@pytest.fixture
def ddd_http(tmp_path):
    c = F.make_cfg(
        tmp_path,
        overrides={
            "chiefs": {"store_dir": str(tmp_path / "chiefs"), "heartbeat_ttl_s": 900, "health_check_s": 60, "requeue_wait_s": 300},
            "hermes": {"store_dir": str(tmp_path / "hermes")},
            "verification": {"handoff_dir": str(tmp_path / "handoffs")},
        },
    )
    ctx = F.make_ctx(tmp_path, c)
    tw, ew = T.mint("lead-submitter", ["intake.submit", "intake.read"])
    tr, er = T.mint("observer-reader", ["intake.read"])
    reg = MC.TokenRegistry({"agents": {**ew, **er}})
    creg = CR.ChiefRegistry(tmp_path / "chiefs", ttl_s=900, clock=lambda: 1796901000.0)
    creg.register("den-chief", "DEN", "chief-den", ["tdd"], "kaneo-user-den1", "keychain:den", "test")
    hbridge = H.HermesBridge(tmp_path / "hermes", H.BoundedDesktopPolicy(allowed_apps=H.ALLOWED_DESKTOP_APPS))
    svc = IC.IntakeService(c, ctx.store)
    mcp_srv = MC.McpServer(c, svc, audit=lambda **kw: ctx.store.audit(**kw), hermes=hbridge)
    app = SR.IntakeHttp(c, svc, {}, mcp_srv, reg, hermes=hbridge, chief_registry=creg)
    srv = SR.make_server(c, app, port=0)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{srv.server_address[1]}", tw, tr
    srv.shutdown()
    srv.server_close()


def test_intake_http_hermes_health_and_verification_rbac(ddd_http):
    url, tw, tr = ddd_http
    # Unauthenticated and bad origin blocked
    assert _req(url + "/api/chiefs/health")[0] == 401
    assert _req(url + "/api/chiefs/health", headers={"Authorization": "Bearer " + tr, "Origin": "https://evil.example"})[0] == 403

    # Reader can GET health, verification summary, orders, but cannot POST dispatch (403)
    code, health, _ = _req(url + "/api/chiefs/health", headers={"Authorization": "Bearer " + tr})
    assert code == 200 and health["chiefs"][0]["effective_status"] == "live"
    code, ver, _ = _req(url + "/api/verification/summary", headers={"Authorization": "Bearer " + tr})
    assert code == 200 and ver["dockerfile"]["ok"] is True

    payload = {
        "work_id": "ORCH-5-HTTP",
        "chief": "plt-chief",
        "family": "PLT",
        "command": "run hermes bridge",
        "context": "synthetic " + ("ghp_" + "b" * 36),
        "acceptance": F.GHERKIN,
        "kpis": F.KPIS,
    }
    assert _req(url + "/api/hermes/dispatch", "POST", payload, {"Authorization": "Bearer " + tr})[0] == 403

    # Submitter dispatches, masks synthetic secret, queries single order & updates receipt
    code, disp, _ = _req(url + "/api/hermes/dispatch", "POST", payload, {"Authorization": "Bearer " + tw})
    assert code == 202 and disp["order"]["status"] == "delivered" and "***MASKED***" in disp["order"]["context"]

    code, bad_disp, _ = _req(url + "/api/hermes/dispatch", "POST", {**payload, "acceptance": "invalid"}, {"Authorization": "Bearer " + tw})
    assert code == 422

    assert _req(url + "/api/hermes/orders/ORCH-5-HTTP", headers={"Authorization": "Bearer " + tr})[0] == 200
    assert _req(url + "/api/hermes/orders/MISSING", headers={"Authorization": "Bearer " + tr})[0] == 404
    code, rcpt, _ = _req(
        url + "/api/hermes/receipts",
        "POST",
        {"work_id": "ORCH-5-HTTP", "status": "delivered", "detail": "ok"},
        {"Authorization": "Bearer " + tw},
    )
    assert code == 200 and rcpt["receipt"]["status"] == "delivered"

    # MCP Hermes tools over /mcp
    rpc = {"jsonrpc": "2.0", "id": 10, "method": "tools/call", "params": {"name": "list_hermes_orders", "arguments": {}}}
    code, mres, _ = _req(url + "/mcp", "POST", rpc, {"Authorization": "Bearer " + tr})
    assert code == 200 and len(mres["result"]["structuredContent"]["orders"]) == 1


def test_web_arena_hermes_and_health_routes_enforce_session_csrf_and_rbac(tmp_path):
    c = F.make_cfg(
        tmp_path,
        overrides={
            "chiefs": {"store_dir": str(tmp_path / "chiefs"), "heartbeat_ttl_s": 900, "health_check_s": 60, "requeue_wait_s": 300},
            "hermes": {"store_dir": str(tmp_path / "hermes")},
            "verification": {"handoff_dir": str(tmp_path / "handoffs")},
        },
    )
    users = A.Users(
        {
            "viewer1": {"hash": A.hash_password("pw-v", iterations=1000), "role": "viewer"},
            "lead1": {"hash": A.hash_password("pw-l", iterations=1000), "role": "release-manager"},
        }
    )
    srv = W.make_server(c, users=users, port=0)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{srv.server_address[1]}"
    try:
        assert _req(base + "/api/chiefs/health")[0] == 401
        _, vlogin, vhdr = _req(base + "/api/login", "POST", {"user": "viewer1", "password": "pw-v"})
        vcookie = vhdr.get("Set-Cookie").split(";", 1)[0]
        assert _req(base + "/api/chiefs/health", headers={"Cookie": vcookie})[0] == 200
        assert _req(base + "/api/hermes/orders", headers={"Cookie": vcookie})[0] == 200
        assert _req(base + "/api/verification/summary", headers={"Cookie": vcookie})[0] == 200

        order = {
            "work_id": "ORCH-5-WEB",
            "chief": "plt-chief",
            "family": "PLT",
            "command": "arena dispatch",
            "acceptance": F.GHERKIN,
            "kpis": F.KPIS,
        }
        assert _req(
            base + "/api/hermes/dispatch",
            "POST",
            order,
            headers={"Cookie": vcookie, "X-CSRF-Token": vlogin["csrf"]},
        )[0] == 403

        _, llogin, lhdr = _req(base + "/api/login", "POST", {"user": "lead1", "password": "pw-l"})
        lcookie = lhdr.get("Set-Cookie").split(";", 1)[0]
        code, wdisp, _ = _req(
            base + "/api/hermes/dispatch",
            "POST",
            order,
            headers={"Cookie": lcookie, "X-CSRF-Token": llogin["csrf"]},
        )
        assert code == 202 and wdisp["order"]["work_id"] == "ORCH-5-WEB"
    finally:
        srv.shutdown()
        srv.server_close()
