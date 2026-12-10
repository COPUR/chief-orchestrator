"""Unit (TDD red -> green): Hermes API-first bridge, bounded 24h desktop fallback, mask + hash-chained audit."""
from __future__ import annotations
import json
import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[2] / "src"))
import pytest

from orchestrator import config as C, hermes as H, kaneo_assign as KA

GHERKIN = (
    "Feature: Hermes API delivery\n"
    "  Scenario: Deliver work item via API\n"
    "    Given the orchestrator API is healthy\n"
    "    When a work order is dispatched\n"
    "    Then Hermes accepts and tracks it\n"
)
KPIS = [{"measure": "coverage_lines", "op": ">=", "target": 85.0}]


class Clock:
    def __init__(self, t=2000.0):
        self.t = t

    def __call__(self):
        return self.t


def _bridge(tmp_path, api_sender=None, gui_sender=None, fallback_gui_enabled=True, clock=None):
    c = C.load(env={})
    c["hermes"]["store_dir"] = str(tmp_path / "hermes")
    c["hermes"]["fallback_gui_enabled"] = fallback_gui_enabled
    return H.HermesBridge.from_config(c, api_sender=api_sender, gui_sender=gui_sender, clock=clock or Clock())


def test_order_requires_valid_fields_gherkin_kpis_and_bounded_apps(tmp_path):
    b = _bridge(tmp_path)
    with pytest.raises(H.HermesError, match="Gherkin"):
        b.dispatch({"work_id": "ORCH-5", "chief": "den-chief", "family": "DEN", "command": "implement",
                    "acceptance": "plain text", "kpis": KPIS})
    with pytest.raises(H.HermesError, match="kpis"):
        b.dispatch({"work_id": "ORCH-5", "chief": "den-chief", "family": "DEN", "command": "implement",
                    "acceptance": GHERKIN, "kpis": []})
    with pytest.raises(H.HermesError, match="allowed_apps"):
        b.dispatch({"work_id": "ORCH-5", "chief": "den-chief", "family": "DEN", "command": "implement",
                    "acceptance": GHERKIN, "kpis": KPIS, "allowed_apps": ["Terminal"]})
    with pytest.raises(H.HermesError, match="allowlist_ttl_s"):
        b.dispatch({"work_id": "ORCH-5", "chief": "den-chief", "family": "DEN", "command": "implement",
                    "acceptance": GHERKIN, "kpis": KPIS, "allowlist_ttl_s": 86401})


def test_api_first_dispatch_succeeds_without_gui_and_masks_secrets(tmp_path):
    sent_api, sent_gui = [], []
    b = _bridge(
        tmp_path,
        api_sender=lambda order: sent_api.append(order) or {"status": "delivered", "detail": "ok"},
        gui_sender=lambda order: sent_gui.append(order) or {"status": "delivered"},
    )
    res = b.dispatch({
        "work_id": "ORCH-5",
        "chief": "den-chief",
        "family": "DEN",
        "command": "implement API bridge",
        "context": "token=cio_1234567890abcdefghij1234",
        "acceptance": GHERKIN,
        "kpis": KPIS,
    })
    assert res["path_used"] == "api"
    assert res["status"] == "delivered"
    assert len(sent_api) == 1 and sent_gui == []
    assert "cio_1234567890" not in json.dumps(res)
    assert "***MASKED***" in res["context"]
    assert KA.verify_audit_chain(tmp_path / "hermes/audit.jsonl") is True
    lines = (tmp_path / "hermes/audit.jsonl").read_text().splitlines()
    assert len(lines) >= 1


def test_gui_fallback_only_when_api_fails_and_policy_holds(tmp_path):
    def failing_api(_order):
        raise RuntimeError("connection refused on 8770")

    b_disabled = _bridge(tmp_path / "d", api_sender=failing_api, gui_sender=lambda o: {"status": "delivered"},
                         fallback_gui_enabled=False)
    res_dis = b_disabled.dispatch({
        "work_id": "ORCH-5", "chief": "den-chief", "family": "DEN", "command": "implement",
        "acceptance": GHERKIN, "kpis": KPIS, "fallback_reason": "api_down",
    })
    assert res_dis["status"] == "failed" and res_dis["path_used"] == "none"

    b = _bridge(tmp_path / "g", api_sender=failing_api, gui_sender=lambda o: {"status": "delivered", "window": "1219"})
    with pytest.raises(H.HermesError, match="fallback_reason"):
        b.dispatch({"work_id": "ORCH-5", "chief": "den-chief", "family": "DEN", "command": "implement",
                    "acceptance": GHERKIN, "kpis": KPIS})

    res_gui = b.dispatch({
        "work_id": "ORCH-5", "chief": "den-chief", "family": "DEN", "command": "implement",
        "acceptance": GHERKIN, "kpis": KPIS, "fallback_reason": "8770 closed",
        "allowed_apps": ["Antigravity", "Docker Desktop"], "allowlist_ttl_s": 3600,
    })
    assert res_gui["path_used"] == "gui" and res_gui["status"] == "delivered"


def test_receipt_recording_and_expiry(tmp_path):
    clk = Clock(1000.0)
    b = _bridge(tmp_path, api_sender=lambda o: {"status": "delivered"}, clock=clk)
    b.dispatch({
        "work_id": "ORCH-6", "chief": "den-chief", "family": "DEN", "command": "test",
        "acceptance": GHERKIN, "kpis": KPIS, "allowlist_ttl_s": 60,
    })
    rec = b.record_receipt("ORCH-6", "blocked", detail="HTTP 400 API key not valid", actor="hermes")
    assert rec["status"] == "blocked"
    assert b.get_order("ORCH-6")["status"] == "blocked"
    with pytest.raises(H.HermesError, match="unknown"):
        b.record_receipt("ORCH-999", "failed", detail="missing", actor="hermes")
    clk.t += 120
    b.dispatch({
        "work_id": "ORCH-7", "chief": "den-chief", "family": "DEN", "command": "deploy",
        "acceptance": GHERKIN, "kpis": KPIS, "allowlist_ttl_s": 60,
    })
    clk.t += 120
    expired = b.expire_stale_orders()
    assert "ORCH-7" in expired
    assert b.get_order("ORCH-7")["status"] == "expired"


def test_hermes_and_verification_config_validation_and_env_overrides(tmp_path):
    c = C.load(env={
        "CHIEF_HERMES_STORE_DIR": str(tmp_path / "h"),
        "CHIEF_HERMES_API_URL": "http://127.0.0.1:9770",
        "CHIEF_HERMES_FALLBACK_GUI": "0",
    })
    assert c["hermes"]["store_dir"] == str(tmp_path / "h")
    assert c["hermes"]["api_url"] == "http://127.0.0.1:9770"
    assert c["hermes"]["fallback_gui_enabled"] is False

    bad_app_cfg = tmp_path / "bad_app.yaml"
    bad_app_cfg.write_text("hermes:\n  allowed_apps: [Terminal]\n")
    with pytest.raises(C.ConfigError, match="allowed_apps"):
        C.load(path=bad_app_cfg, env={})

    bad_cov_cfg = tmp_path / "bad_cov.yaml"
    bad_cov_cfg.write_text("verification:\n  min_coverage_pct: 80.0\n")
    with pytest.raises(C.ConfigError, match="min_coverage_pct"):
        C.load(path=bad_cov_cfg, env={})
