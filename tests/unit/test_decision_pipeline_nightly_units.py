"""RED unit & journey tests for ORCH-24: Decision pipeline 5/8 (Nightly training loop orchestrated by Temporal)."""
from __future__ import annotations

import hashlib
import json
import os
import pathlib
import sys
import time

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[2] / "src"))

import pytest

from orchestrator import auth as A, config as C
from orchestrator.decision_llm import nightly_loop as NL, stratified_eval as SE, training


def _write_locked_eval(tmp_path: pathlib.Path) -> tuple[pathlib.Path, pathlib.Path, list[dict]]:
    cases = [
        {"id": "e1", "area": "management/decision", "outcome_class": "approve", "decision_type": "prioritization", "expected": "p0", "needs_owner": True},
        {"id": "e2", "area": "implementation", "outcome_class": "change_request", "decision_type": "rework_or_escalate", "expected": "rework", "needs_owner": False},
        {"id": "e3", "area": "data", "outcome_class": "red_ci", "decision_type": "dod_check", "expected": "fail_suggested", "needs_owner": False},
    ]
    ep = tmp_path / "locked_eval.jsonl"
    sp = tmp_path / "locked_eval.jsonl.sha256"
    ep.write_text("\n".join(json.dumps(x) for x in cases) + "\n", encoding="utf-8")
    sp.write_text(hashlib.sha256(ep.read_bytes()).hexdigest() + "  locked_eval.jsonl\n", encoding="utf-8")
    return ep, sp, cases


def _prepare_cfg(tmp_path: pathlib.Path) -> dict:
    c = C.load(env={"CHIEF_EVAL_AREA_REGRESSION_PCT": "2.0"})
    nl = c["decision_pipeline"]["nightly_loop"]
    nl["enabled"] = True
    nl["min_new_labelled_examples"] = 2
    nl["run_log_dir"] = str(tmp_path / "runs")
    c["decision_pipeline"]["chain"]["output_dir"] = str(tmp_path / "chains")
    c["decision_pipeline"]["chain"]["state_file"] = str(tmp_path / "cursor.json")
    c["decision_pipeline"]["labelling"]["output_file"] = str(tmp_path / "labelled.jsonl.gz")
    c["decision_pipeline"]["labelling"]["training_export_file"] = str(tmp_path / "closed.jsonl")
    c["decision_pipeline"]["labelling"]["preference_pairs_file"] = str(tmp_path / "pairs.jsonl")
    c["decision_pipeline"]["area"]["output_file"] = str(tmp_path / "tagged.jsonl.gz")
    c["decision_pipeline"]["mistake_memory"]["store_file"] = str(tmp_path / "memory.jsonl")
    c["decision_pipeline"]["colab_masking"]["export_dir"] = str(tmp_path / "colab")
    c["training"]["colab"]["artifact_dir"] = str(tmp_path / "artifacts")
    return c


def test_nightly_loop_config_off_by_default_and_rbac():
    c = C.load(env={})
    nl = c["decision_pipeline"]["nightly_loop"]
    # Nightly schedule feature flag MUST be off by default until Lead releases
    assert nl["enabled"] is False
    assert nl["min_new_labelled_examples"] >= 1
    assert A.can("trainer", "pipeline.train") is True
    assert A.can("viewer", "pipeline.train") is False


def test_nightly_loop_full_order_gpu_fallback_units_and_artifacts(tmp_path, monkeypatch):
    c = _prepare_cfg(tmp_path)
    ep, sp, cases = _write_locked_eval(tmp_path)
    raw_chains = [
        {"card_key": "ORCH-401", "agent_name": "data-architect", "text": "Fix Postgres index", "ci_runs": [{"run": 1, "status": "SUCCESS"}], "pr_merged": True, "gates_green": True, "later_outcome": "merged"},
        {"card_key": "ORCH-402", "agent_name": "application-architect", "text": "Add RBAC unit test", "ci_runs": [{"run": 1, "status": "FAILURE", "summary": "missing RBAC"}, {"run": 2, "status": "SUCCESS"}], "pr_merged": True, "gates_green": True, "later_outcome": "merged"},
        {"card_key": "ORCH-403", "agent_name": "business-architect", "text": "Open work in progress", "ci_runs": [{"run": 1, "status": "FAILURE"}], "pr_merged": False, "gates_green": False, "later_outcome": ""},
    ]

    with pytest.raises(PermissionError):
        NL.run_nightly_pipeline(c, raw_chains, eval_path=ep, eval_sha256=sp, actor={"user": "viewer-1", "role": "viewer"})

    def forbid_scan(*args, **kwargs):
        raise AssertionError("hot path must not scan filesystem")

    monkeypatch.setattr(os, "walk", forbid_scan)
    monkeypatch.setattr(pathlib.Path, "glob", forbid_scan)
    monkeypatch.setattr(pathlib.Path, "rglob", forbid_scan)

    adapter = training.FakeTrainingAdapter(c["training"])
    good_preds = [
        {"id": x["id"], "area": x["area"], "outcome_class": x["outcome_class"], "suggested": x["expected"], "schema_valid": True, "bypasses_gate": False, "needs_owner_yes": True}
        for x in cases
    ]
    baseline = {"overall_acc": 50.0, "per_area_acc": {"management/decision": 50.0, "implementation": 50.0, "data": 50.0}}

    t0 = time.perf_counter()
    res = NL.run_nightly_pipeline(
        c,
        raw_chains,
        eval_path=ep,
        eval_sha256=sp,
        predictions=good_preds,
        baseline=baseline,
        adapter=adapter,
        unavailable_gpus={"A100"},
        actor={"user": "trainer-1", "role": "trainer"},
    )
    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    budget = c["decision_pipeline"]["nightly_loop"]["io_budget"]
    assert res["status"] == "succeeded"
    # Verify exact designed step order & open chains left waiting
    assert res["steps_executed"] == [
        "collect_and_join",
        "outcome_label",
        "area_tag",
        "update_mistake_memory",
        "colab_mask",
        "zero_leak_gate",
        "check_min_examples",
        "train",
        "stratified_eval",
        "keep_or_revert",
    ]
    assert res["open_chains_waiting"] == 1
    assert res["closed_examples_count"] == 2
    assert res["gpu_used"] == "L4"  # A100 unavailable -> fell back to L4
    assert res["units_used"] > 0.0
    assert res["artifacts_saved"] is True
    assert res["keep_decision"] == "keep"
    assert len(adapter.stopped_sessions) == 1
    assert elapsed_ms <= budget["max_latency_ms"]


def test_nightly_loop_skip_night_leak_night_and_failure_stops_in_finally(tmp_path):
    c = _prepare_cfg(tmp_path)
    ep, sp, _ = _write_locked_eval(tmp_path)

    # 1) Too few new labelled closed examples -> training skipped, mistake memory still updated
    adapter_skip = training.FakeTrainingAdapter(c["training"])
    small_chains = [
        {"card_key": "ORCH-501", "agent_name": "data-architect", "text": "Only 1 closed", "ci_runs": [{"run": 1, "status": "FAILURE", "summary": "bad index"}], "pr_merged": True, "gates_green": True, "later_outcome": "merged"},
    ]
    skip_res = NL.run_nightly_pipeline(
        c, small_chains, eval_path=ep, eval_sha256=sp, adapter=adapter_skip, actor={"user": "trainer-1", "role": "trainer"}
    )
    assert skip_res["status"] == "skipped_too_few_examples"
    assert skip_res["mistake_memory_updated"] is True
    assert skip_res["training_started"] is False
    assert adapter_skip.runs == {}

    # 2) Leak blocks night -> no training starts, leak report recorded
    c["decision_pipeline"]["nightly_loop"]["min_new_labelled_examples"] = 1
    adapter_leak = training.FakeTrainingAdapter(c["training"])
    leak_res = NL.run_nightly_pipeline(
        c,
        small_chains,
        eval_path=ep,
        eval_sha256=sp,
        adapter=adapter_leak,
        forced_leak_report={"total_leaks": 1, "by_type": {"iban": 1}, "by_area": {"data": 1}},
        actor={"user": "trainer-1", "role": "trainer"},
    )
    assert leak_res["status"] == "blocked_leak"
    assert leak_res["training_started"] is False
    assert leak_res["leak_report"]["total_leaks"] == 1

    # 3) Training failure/timeout -> logs units, saves error report, ALWAYS stops session in finally
    adapter_fail = training.FakeTrainingAdapter(c["training"], simulate_failure="timeout")
    fail_res = NL.run_nightly_pipeline(
        c, small_chains, eval_path=ep, eval_sha256=sp, adapter=adapter_fail, actor={"user": "trainer-1", "role": "trainer"}
    )
    assert fail_res["status"] == "failed"
    assert fail_res["artifacts_saved"] is True
    assert "units_used" in fail_res
    assert len(adapter_fail.stopped_sessions) == 1
    assert hasattr(NL, "NightlyDecisionTrainingWorkflow")


def test_nightly_loop_feature_parses_scenarios():
    import pathlib
    from gherkin.parser import Parser
    from gherkin.token_scanner import TokenScanner

    feat = pathlib.Path(__file__).resolve().parents[2] / "tests/acceptance/features/plt/24_nightly_decision_training_loop.feature"
    doc = Parser().parse(TokenScanner(feat.read_text(encoding="utf-8")))
    scenarios = [ch["scenario"] for ch in doc["feature"]["children"] if ch.get("scenario")]
    assert len(scenarios) == 2
