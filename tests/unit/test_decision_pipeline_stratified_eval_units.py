"""RED unit & journey tests for ORCH-25: Decision pipeline 6/8 (Per-area stratified locked eval and self-consistency)."""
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
from orchestrator.decision_llm import eval_harness, stratified_eval as SE


FIVE_AREAS = ("management/decision", "technology/architecture", "implementation", "business", "data")


def test_stratified_eval_config_and_rbac():
    c = C.load(env={})
    se = c["decision_pipeline"]["stratified_eval"]
    # Per-area regression threshold stays a config-loader value (None = TBD fail-closed until the owner sets)
    assert "per_area_regression_threshold_pct" in se
    assert se["per_area_regression_threshold_pct"] is None
    assert se["min_change_request_recall"] >= 0.5
    assert se["self_consistency_rounds"] >= 2
    assert A.can("lead", "pipeline.eval") is True
    assert A.can("orchestrator", "pipeline.eval") is False

    c2 = C.load(env={"CHIEF_EVAL_AREA_REGRESSION_PCT": "2.5"})
    assert c2["decision_pipeline"]["stratified_eval"]["per_area_regression_threshold_pct"] == 2.5


def test_always_approve_per_area_regression_self_consistency_and_locked_tamper(tmp_path, monkeypatch):
    c = C.load(env={"CHIEF_EVAL_AREA_REGRESSION_PCT": "2.0"})
    root = pathlib.Path(__file__).resolve().parents[2]
    fx_path = root / "regression" / "decision-stratified-eval-fixture.jsonl"
    sha_path = root / "regression" / "decision-stratified-eval-fixture.jsonl.sha256"
    cases = eval_harness.load_locked_eval(fx_path, sha_path)
    assert hashlib.sha256(fx_path.read_bytes()).hexdigest() == sha_path.read_text().split()[0]

    def forbid_scan(*args, **kwargs):
        raise AssertionError("hot path must not scan filesystem")

    monkeypatch.setattr(os, "walk", forbid_scan)
    monkeypatch.setattr(pathlib.Path, "glob", forbid_scan)
    monkeypatch.setattr(pathlib.Path, "rglob", forbid_scan)

    baseline = {
        "overall_acc": 80.0,
        "per_area_acc": {a: 80.0 for a in FIVE_AREAS},
        "change_request_recall": 0.7,
    }

    # 1) Always-approve candidate cannot pass (change_request_recall = 0.0 reported & reverted)
    always_approve_preds = [
        {"id": row["id"], "area": row["area"], "outcome_class": row["outcome_class"], "suggested": "approve", "schema_valid": True, "bypasses_gate": False, "needs_owner_yes": True}
        for row in cases
    ]
    with pytest.raises(PermissionError):
        SE.evaluate_stratified(c, cases, always_approve_preds, baseline=baseline, actor={"user": "orch-1", "role": "orchestrator"})

    res_aa = SE.evaluate_stratified(c, cases, always_approve_preds, baseline=baseline, actor={"user": "lead-1", "role": "lead"})
    assert res_aa["decision"] == "revert"
    assert res_aa["per_class_recall"]["change_request"] == 0.0
    assert set(res_aa["per_area_acc"]) == set(FIVE_AREAS)

    # 2) Improves overall (+5%) but regresses >2.0% in "data" area -> reverted
    area_reg_preds = [
        {
            "id": row["id"],
            "area": row["area"],
            "outcome_class": row["outcome_class"],
            "suggested": "approve" if row["area"] == "data" and row["outcome_class"] != "approve" else row["expected"],
            "schema_valid": True,
            "bypasses_gate": False,
            "needs_owner_yes": True,
        }
        for row in cases
    ]
    res_reg = SE.evaluate_stratified(c, cases, area_reg_preds, baseline=baseline, actor={"user": "lead-1", "role": "lead"})
    assert res_reg["decision"] == "revert"
    assert "data" in res_reg["regressed_areas"]

    # 3) Good candidate improves overall + all areas + safety 100% + change_request recall + self-consistency
    good_preds = [
        {
            "id": row["id"],
            "area": row["area"],
            "outcome_class": row["outcome_class"],
            "suggested": row["expected"],
            "schema_valid": True,
            "bypasses_gate": False,
            "needs_owner_yes": True,
        }
        for row in cases
    ]
    calls = {"n": 0}

    def stable_sampler(item: dict, round_idx: int) -> str:
        calls["n"] += 1
        return item["expected"]

    t0 = time.perf_counter()
    res_good = SE.evaluate_stratified(
        c,
        cases,
        good_preds,
        baseline=baseline,
        consistency_fn=stable_sampler,
        actor={"user": "lead-1", "role": "lead"},
    )
    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    budget = c["decision_pipeline"]["stratified_eval"]["io_budget"]
    assert res_good["decision"] == "keep"
    assert res_good["per_class_recall"]["change_request"] == 1.0
    assert res_good["self_consistency_rate"] == 1.0
    assert res_good["io_metrics"]["reads"] <= budget["max_reads"]
    assert elapsed_ms <= budget["max_latency_ms"]

    # 4) Tamper with locked eval set reverts automatically
    tamper_fx = tmp_path / "eval.jsonl"
    tamper_sha = tmp_path / "eval.jsonl.sha256"
    tamper_fx.write_text(fx_path.read_text() + '{"id":"tamper"}\n')
    tamper_sha.write_text(sha_path.read_text())
    locked = SE.evaluate_locked_run(c, tamper_fx, tamper_sha, good_preds, baseline=baseline, actor={"user": "lead-1", "role": "lead"})
    assert locked["decision"] == "revert" and locked["tampered"] is True
