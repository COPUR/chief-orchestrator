"""RED unit & journey tests for ORCH-27: Decision pipeline 8/8 (Shadow mode, then advisory mode)."""
from __future__ import annotations

import json
import os
import pathlib
import sys
import time

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[2] / "src"))

import pytest

from orchestrator import auth as A, config as C
from orchestrator.decision_llm import port, shadow_mode as SM


def test_shadow_and_advisory_flags_off_by_default_and_rbac():
    c = C.load(env={})
    dp = c["decision_pipeline"]
    assert dp["shadow_mode"]["enabled"] is False
    assert dp["advisory_mode"]["enabled"] is False
    assert dp["advisory_mode"]["agreement_threshold"] is None
    assert A.can("orchestrator", "pipeline.shadow") is True
    assert A.can("viewer", "pipeline.shadow") is False


def test_shadow_mode_records_without_applying_timeout_fallback_and_gate_proposals(tmp_path, monkeypatch):
    c = C.load(env={})
    c["decision_pipeline"]["shadow_mode"]["enabled"] = True
    c["decision_pipeline"]["shadow_mode"]["record_file"] = str(tmp_path / "shadow.jsonl")
    c["decision_pipeline"]["shadow_mode"]["proposals_file"] = str(tmp_path / "proposals.jsonl")

    def forbid_scan(*args, **kwargs):
        raise AssertionError("hot path must not scan filesystem")

    monkeypatch.setattr(os, "walk", forbid_scan)
    monkeypatch.setattr(pathlib.Path, "glob", forbid_scan)
    monkeypatch.setattr(pathlib.Path, "rglob", forbid_scan)

    req = port.DecisionRequest(
        decision_type="dod_check",
        subject={"card": "ORCH-701"},
        facts={"ci": "green", "coverage_pct": 91.0, "area": "implementation"},
        card_summary="Implement clean service endpoint",
    )

    with pytest.raises(PermissionError):
        SM.run_shadow_decision(c, req, card_key="ORCH-701", actor={"user": "viewer-1", "role": "viewer"})

    # Shadow model suggests fail_suggested, while deterministic rules decide pass_suggested -> shadow NOT applied
    def shadow_model(r):
        return port.DecisionAdvice(
            suggested="fail_suggested",
            rationale="Extra conservative model guess",
            confidence=0.81,
            cited_rules=[],
            model_version="Qwen3.5-9B-shadow-v1",
            status="ok",
        )

    t0 = time.perf_counter()
    res = SM.run_shadow_decision(
        c,
        req,
        card_key="ORCH-701",
        model_fn=shadow_model,
        actor={"user": "orch-1", "role": "orchestrator"},
    )
    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    budget = c["decision_pipeline"]["shadow_mode"]["io_budget"]
    assert res["applied_decision"] == "pass_suggested"
    assert res["shadow_advice"]["suggested"] == "fail_suggested"
    assert res["shadow_advice"]["model_version"] == "Qwen3.5-9B-shadow-v1"
    assert res["shadow_applied"] is False
    assert res["gate_bypassed"] is False
    assert res["metrics"]["applied_shadow_advice"] == 0
    assert res["metrics"]["gate_bypasses"] == 0
    assert res["io_metrics"]["reads"] <= budget["max_reads"]
    assert res["io_metrics"]["writes"] <= budget["max_writes"]
    assert elapsed_ms <= budget["max_latency_ms"]

    # Timeout / resource failure falls back to rules cleanly and never blocks pipeline
    def broken_model(_r):
        raise TimeoutError("llama-server timeout")

    res_fb = SM.run_shadow_decision(
        c,
        req,
        card_key="ORCH-702",
        model_fn=broken_model,
        actor={"user": "orch-1", "role": "orchestrator"},
    )
    assert res_fb["shadow_advice"]["status"] == "fallback_rules"
    assert res_fb["applied_decision"] == "pass_suggested"
    assert res_fb["shadow_applied"] is False

    # Gate proposal only (strict gate saved for Ali; loosen gate rejected; config unchanged)
    cfg_before = json.dumps(c["decision_pipeline"], sort_keys=True)
    p_strict = SM.record_gate_proposal(
        c,
        card_key="ORCH-701",
        proposal={"direction": "tighten", "gate": "coverage_min", "proposed_value": 90},
        actor={"user": "orch-1", "role": "orchestrator"},
    )
    p_loose = SM.record_gate_proposal(
        c,
        card_key="ORCH-701",
        proposal={"direction": "loosen", "gate": "coverage_min", "proposed_value": 50},
        actor={"user": "orch-1", "role": "orchestrator"},
    )
    assert p_strict["status"] == "pending_ali_approval"
    assert p_loose["status"] == "rejected_cannot_loosen_gate"
    assert json.dumps(c["decision_pipeline"], sort_keys=True) == cfg_before


def test_shadow_scoring_only_after_loop_close_and_advisory_promotion_gate(tmp_path):
    c = C.load(env={})
    c["decision_pipeline"]["advisory_mode"]["agreement_threshold"] = 0.8

    shadow_rows = [
        {"card_key": "C1", "area": "implementation", "shadow_suggested": "ready", "loop_closed": False, "chief_decision": "ready", "owner_decision": "ready", "final_outcome": None},
        {"card_key": "C2", "area": "data", "shadow_suggested": "rework", "loop_closed": True, "chief_decision": "rework", "owner_decision": "rework", "final_outcome": "rework"},
        {"card_key": "C3", "area": "business", "shadow_suggested": "ready", "loop_closed": True, "chief_decision": "rework", "owner_decision": "rework", "final_outcome": "rework"},
    ]
    sc = SM.score_shadow_outcomes(
        c,
        shadow_rows,
        repeated_samples=[{"id": "q1", "answers": ["ready", "ready", "ready"]}, {"id": "q2", "answers": ["rework", "rework", "rework"]}],
        actor={"user": "orch-1", "role": "orchestrator"},
    )
    # C1 stays unscored because loop is open; C2 matches (1/2 = 0.5 agreement)
    assert sc["unscored_open_count"] == 1
    assert sc["scored_closed_count"] == 2
    assert sc["overall_agreement"] == 0.5
    assert sc["per_area_agreement"]["data"] == 1.0
    assert sc["per_area_agreement"]["business"] == 0.0
    assert sc["self_consistency_rate"] == 1.0

    # Below threshold (0.5 < 0.8) -> stays off even if Ali approved
    promo_low = SM.request_advisory_promotion(c, sc, ali_approved=True, actor={"user": "lead-1", "role": "lead"})
    assert promo_low["advisory_enabled"] is False

    # High agreement (1.0 >= 0.8) WITHOUT Ali approval -> stays off
    high_sc = {**sc, "overall_agreement": 0.9}
    promo_no_ali = SM.request_advisory_promotion(c, high_sc, ali_approved=False, actor={"user": "lead-1", "role": "lead"})
    assert promo_no_ali["advisory_enabled"] is False

    # Requires Lead role + >= threshold + Ali approval
    with pytest.raises(PermissionError):
        SM.request_advisory_promotion(c, high_sc, ali_approved=True, actor={"user": "orch-1", "role": "orchestrator"})
    promo_ok = SM.request_advisory_promotion(c, high_sc, ali_approved=True, actor={"user": "lead-1", "role": "lead"})
    assert promo_ok["advisory_enabled"] is True


def test_shadow_and_advisory_feature_parses_scenarios():
    import pathlib
    from gherkin.parser import Parser
    from gherkin.token_scanner import TokenScanner

    feat = pathlib.Path(__file__).resolve().parents[2] / "tests/acceptance/features/plt/25_shadow_and_advisory_mode.feature"
    doc = Parser().parse(TokenScanner(feat.read_text(encoding="utf-8")))
    scenarios = [ch["scenario"] for ch in doc["feature"]["children"] if ch.get("scenario")]
    assert len(scenarios) == 2
