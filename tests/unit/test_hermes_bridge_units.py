"""Unit tests (TDD): HermesBridge API-first dispatch, bounded 24h GUI fallback, masking and hash-chained audit."""
from __future__ import annotations

import json
import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[2] / "src"))

import pytest
import intakefx as F
from orchestrator import hermes as H
from orchestrator.kaneo_assign import verify_audit_chain


def _order(**overrides):
    base = {
        "work_id": "ORCH-5-001",
        "chief": "plt-chief",
        "family": "PLT",
        "command": "implement hermes bridge",
        "context": "clean runtime context",
        "acceptance": F.GHERKIN,
        "kpis": F.KPIS,
        "allowed_apps": ["Antigravity", "Antigravity IDE", "Docker Desktop"],
        "allowlist_ttl_s": 3600,
    }
    base.update(overrides)
    return base


def test_bounded_desktop_policy_enforces_24h_and_allowlist():
    pol = H.BoundedDesktopPolicy(allowed_apps=H.ALLOWED_DESKTOP_APPS, max_ttl_s=86400)
    assert pol.validate(["Antigravity", "Antigravity", "Docker Desktop"], 86400) == (
        "Antigravity",
        "Docker Desktop",
    )
    with pytest.raises(H.HermesError, match="allowlist_ttl_s"):
        pol.validate(["Antigravity"], 86401)
    with pytest.raises(H.HermesError, match="allowlist_ttl_s"):
        pol.validate(["Antigravity"], 0)
    with pytest.raises(H.HermesError, match="allowlist_ttl_s"):
        pol.validate(["Antigravity"], True)  # type: ignore[arg-type]
    with pytest.raises(H.HermesError, match="disallowed"):
        pol.validate(["Terminal"], 600)
    with pytest.raises(H.HermesError, match="non-empty"):
        pol.validate([], 600)


def test_hermes_order_validates_fields_gherkin_and_kpis():
    pol = H.BoundedDesktopPolicy(allowed_apps=H.ALLOWED_DESKTOP_APPS)
    with pytest.raises(H.HermesError, match="work_id"):
        H.HermesOrder.from_dict(_order(work_id="bad id!"), pol)
    with pytest.raises(H.HermesError, match="chief"):
        H.HermesOrder.from_dict(_order(chief="BAD CHIEF"), pol)
    with pytest.raises(H.HermesError, match="family"):
        H.HermesOrder.from_dict(_order(family="bad"), pol)
    with pytest.raises(H.HermesError, match="command"):
        H.HermesOrder.from_dict(_order(command="   "), pol)
    with pytest.raises(H.HermesError, match="Gherkin"):
        H.HermesOrder.from_dict(_order(acceptance="no feature here"), pol)
    with pytest.raises(H.HermesError, match="kpis"):
        H.HermesOrder.from_dict(_order(kpis=[]), pol)


def test_api_first_dispatch_masks_secrets_and_chains_audit(tmp_path):
    now = [1796900000.0]
    bridge = H.HermesBridge(
        tmp_path / "hermes",
        H.BoundedDesktopPolicy(allowed_apps=H.ALLOWED_DESKTOP_APPS),
        clock=lambda: now[0],
    )
    synth_pat = "ghp_" + "a" * 36
    synth_bearer = "Bearer " + "z" * 24
    rec = bridge.dispatch(_order(context=f"use {synth_pat} and {synth_bearer}"), actor="lead")
    assert rec["path_used"] == "api"
    assert rec["status"] == "delivered"
    assert synth_pat not in rec["context"] and "***MASKED***" in rec["context"]
    assert synth_bearer.split()[1] not in rec["context"]

    fetched = bridge.get_order("ORCH-5-001")
    assert fetched is not None and fetched["work_id"] == "ORCH-5-001"
    assert len(bridge.list_orders(chief="plt-chief", status="delivered")) == 1
    assert verify_audit_chain(bridge.audit_path) is True


def test_gui_fallback_requires_reason_handles_failures_and_expires(tmp_path):
    now = [1796900000.0]
    pol = H.BoundedDesktopPolicy(allowed_apps=H.ALLOWED_DESKTOP_APPS, fallback_gui_enabled=True)

    def fail_api(_):
        raise RuntimeError("connection refused")

    bridge = H.HermesBridge(tmp_path / "h1", pol, api_sender=fail_api, gui_sender=lambda o: {"status": "delivered"}, clock=lambda: now[0])
    with pytest.raises(H.HermesError, match="fallback_reason"):
        bridge.dispatch(_order(work_id="W-NOREASON"))

    rec = bridge.dispatch(_order(work_id="W-GUI", fallback_reason="port 8770 down", allowlist_ttl_s=60), actor="lead")
    assert rec["path_used"] == "gui" and rec["status"] == "delivered"

    # Receipt update & TTL expiry
    rcpt = bridge.record_receipt("W-GUI", "blocked", detail="approval needed", actor="hermes")
    assert rcpt["status"] == "blocked"
    now[0] += 120.0
    expired = bridge.expire_stale_orders()
    assert expired == ["W-GUI"]
    assert bridge.get_order("W-GUI")["status"] == "expired"

    # GUI sender raises -> status=blocked; disabled fallback -> status=failed
    def fail_gui(_):
        raise TimeoutError("gui click denied")

    b_fail_gui = H.HermesBridge(tmp_path / "h2", pol, api_sender=fail_api, gui_sender=fail_gui, clock=lambda: now[0])
    assert b_fail_gui.dispatch(_order(work_id="W-BLOCK", fallback_reason="api down"))["status"] == "blocked"

    b_no_gui = H.HermesBridge(
        tmp_path / "h3",
        H.BoundedDesktopPolicy(allowed_apps=H.ALLOWED_DESKTOP_APPS, fallback_gui_enabled=False),
        api_sender=fail_api,
        clock=lambda: now[0],
    )
    assert b_no_gui.dispatch(_order(work_id="W-OFF"))["status"] == "failed"
    with pytest.raises(H.HermesError, match="status"):
        bridge.record_receipt("W-GUI", "bogus")
    with pytest.raises(H.HermesError, match="unknown work_id"):
        bridge.record_receipt("MISSING", "delivered")
