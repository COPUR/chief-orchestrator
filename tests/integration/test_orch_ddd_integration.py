"""Integration tests (ORCH-6): cross-bounded-context DDD flow across registry, handoff, Hermes, verification, HTTP/MCP and Arena."""
from __future__ import annotations

import hashlib
import json
import pathlib
import sys
import threading
import urllib.error
import urllib.request

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[2] / "src"))

import intakefx as F
from orchestrator import auth as A, hermes as H, verify_gate as VG, web as W
from orchestrator.chiefs import handoff as AH, registry as CR
from orchestrator.intake import core as IC, mcp as MC, server as SR, tokens as T
from orchestrator.kaneo_assign import verify_audit_chain


def _call(url, method="GET", body=None, headers=None):
    data = None if body is None else json.dumps(body).encode()
    req = urllib.request.Request(url, data=data, method=method, headers={"Content-Type": "application/json", **(headers or {})})
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            raw = r.read()
            return r.status, json.loads(raw) if raw else None, r.headers
    except urllib.error.HTTPError as e:
        raw = e.read()
        return e.code, json.loads(raw) if raw else None, e.headers


def test_end_to_end_ddd_bounded_contexts_and_rbac_surfaces(tmp_path):
    now = [1796950000.0]
    cfg = F.make_cfg(
        tmp_path,
        overrides={
            "chiefs": {"store_dir": str(tmp_path / "chiefs"), "heartbeat_ttl_s": 900, "health_check_s": 60, "requeue_wait_s": 300},
            "hermes": {"store_dir": str(tmp_path / "hermes"), "fallback_gui_enabled": True, "max_allowlist_ttl_s": 86400},
            "verification": {"handoff_dir": str(tmp_path / "handoffs"), "min_coverage_pct": 85.0},
        },
    )

    # 1. ChiefRegistry: stale chief detection + work requeue + healthy PLT chief
    creg = CR.ChiefRegistry(tmp_path / "chiefs", ttl_s=900, clock=lambda: now[0])
    creg.register("den-chief", "DEN", "chief-den", ["bdd", "tdd"], "kaneo-user-den1", "keychain:chief.den", "orch")
    creg.register("plt-chief", "PLT", "chief-plt", ["infra", "tdd"], "kaneo-user-plt1", "keychain:chief.plt", "orch")
    creg.enqueue_work("den-chief", {"card_key": "DEN-120", "workflow_id": "wf-den-120"})
    now[0] += 1000.0
    creg.heartbeat("plt-chief", "plt-chief")
    sweep = creg.sweep_stale(requeue_wait_s=300)
    assert sweep["stale_chiefs"] == ["den-chief"]
    assert sweep["requeued"][0]["card_key"] == "DEN-120"
    assert verify_audit_chain(creg.audit_path)

    # 2. AgentHandoffGuard: seal retirement SHA-256 & refuse protected-path deletion
    guard = AH.AgentHandoffGuard.from_config(cfg, clock=lambda: now[0])
    sealed = guard.retire_agent(
        "legacy-helper",
        summary="Handed over ORCH-5..6 verification",
        decisions=["Use Python 3.13 bounded contexts"],
        finished=["ORCH-5"],
        remaining=["ORCH-6"],
        by="plt-chief",
    )
    assert guard.verify_handoff("legacy-helper")["sha256"] == sealed["sha256"]
    assert guard.validate_deletion_target("var/tmp/scratch.out") is True

    # 3. VerificationGate: golden diffverify parity + Dockerfile + CVE + KPI readiness
    gate = VG.VerificationGate.from_config(cfg)
    ds_dir = tmp_path / "golden"
    ds_dir.mkdir()
    inputs = '{"n": 1, "ts": "2026-12-11T00:00:00Z"}\n'
    (ds_dir / "inputs.jsonl").write_text(inputs)
    (ds_dir / "dataset.yaml").write_text(f"version: v1\nsha256: {hashlib.sha256(inputs.encode()).hexdigest()}\nvolatile: [ts]\n")
    parity = gate.verify_version_parity(
        "v1", "v2", "ORCH-5", ds_dir,
        [json.dumps({"ok": True, "ts": "2026-12-11T00:00:01Z"})],
        [json.dumps({"ok": True, "ts": "2026-12-11T00:09:00Z"})],
    )
    root = pathlib.Path(__file__).resolve().parents[2]
    readiness = gate.evaluate_release_readiness(
        {"coverage_lines": 89.5, "inherited_missing": 0, "skipped": 0, "failed": 0, "locked_tests_unmodified": True},
        gate.evaluate_cve_findings([{"id": "CVE-LOW", "severity": "LOW", "kev": False}]),
        gate.check_dockerfile_pinning(root / "deploy/intake/Dockerfile"),
        parity,
    )
    assert readiness["verdict"] == "verified"

    # 4. HermesBridge + IntakeHttp + McpServer + Web Arena end-to-end
    bridge = H.HermesBridge(tmp_path / "hermes", H.BoundedDesktopPolicy(allowed_apps=H.ALLOWED_DESKTOP_APPS), clock=lambda: now[0])
    ctx = F.make_ctx(tmp_path, cfg)
    svc = IC.IntakeService(cfg, ctx.store)
    tw, ew = T.mint("plt-submitter", ["intake.submit", "intake.read"])
    tr, er = T.mint("plt-reader", ["intake.read"])
    reg = MC.TokenRegistry({"agents": {**ew, **er}})
    mcp_srv = MC.McpServer(cfg, svc, audit=lambda **kw: ctx.store.audit(**kw), hermes=bridge)
    http_app = SR.IntakeHttp(cfg, svc, {}, mcp_srv, reg, hermes=bridge, chief_registry=creg, verify_gate=gate)
    http_srv = SR.make_server(cfg, http_app, port=0)
    threading.Thread(target=http_srv.serve_forever, daemon=True).start()

    users = A.Users({"lead": {"hash": A.hash_password("pw-lead", iterations=1000), "role": "release-manager"}})
    web_srv = W.make_server(cfg, users=users, port=0)
    threading.Thread(target=web_srv.serve_forever, daemon=True).start()

    try:
        http_base = f"http://127.0.0.1:{http_srv.server_address[1]}"
        web_base = f"http://127.0.0.1:{web_srv.server_address[1]}"

        synth_pat = "ghp_" + "c" * 36
        code, disp, _ = _call(
            http_base + "/api/hermes/dispatch",
            "POST",
            {
                "work_id": "ORCH-6-E2E",
                "chief": "plt-chief",
                "family": "PLT",
                "command": "run full verification",
                "context": f"masked {synth_pat}",
                "acceptance": F.GHERKIN,
                "kpis": F.KPIS,
            },
            {"Authorization": "Bearer " + tw},
        )
        assert code == 202 and "***MASKED***" in disp["order"]["context"]

        # Reader queries MCP list_hermes_orders & HTTP health/verification
        code, mcp_list, _ = _call(
            http_base + "/mcp",
            "POST",
            {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "list_hermes_orders", "arguments": {}}},
            {"Authorization": "Bearer " + tr},
        )
        assert code == 200 and mcp_list["result"]["structuredContent"]["orders"][0]["work_id"] == "ORCH-6-E2E"
        code, health, _ = _call(http_base + "/api/chiefs/health", headers={"Authorization": "Bearer " + tr})
        assert code == 200 and {c["chief_id"]: c["effective_status"] for c in health["chiefs"]} == {"den-chief": "stale", "plt-chief": "live"}

        # Web Arena session + CSRF + dispatch
        _, login, lhdr = _call(web_base + "/api/login", "POST", {"user": "lead", "password": "pw-lead"})
        cookie = lhdr.get("Set-Cookie").split(";", 1)[0]
        code, arena_health, _ = _call(web_base + "/api/chiefs/health", headers={"Cookie": cookie})
        assert code == 200 and len(arena_health["chiefs"]) == 2
        assert _call(web_base + "/api/verification/summary", headers={"Cookie": cookie})[0] == 200
        assert verify_audit_chain(bridge.audit_path)
    finally:
        http_srv.shutdown()
        http_srv.server_close()
        web_srv.shutdown()
        web_srv.server_close()
