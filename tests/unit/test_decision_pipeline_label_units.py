"""RED unit & journey tests for ORCH-21: Decision pipeline 2/8 (Outcome labelling at verification-loop close)."""
from __future__ import annotations

import gzip
import hashlib
import json
import os
import pathlib
import sys
import time

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[2] / "src"))

import pytest

from orchestrator import auth as A, config as C
from orchestrator.decision_llm import eval_harness, outcome_labeller as OL


def test_labelling_config_and_rbac():
    c = C.load(env={})
    lbl = c["decision_pipeline"]["labelling"]
    assert lbl["io_budget"]["max_reads"] >= 1
    assert lbl["io_budget"]["max_writes"] >= 1
    assert lbl["io_budget"]["max_network_calls"] == 0
    assert A.can("lead", "pipeline.label") is True
    assert A.can("orchestrator", "pipeline.label") is False
    assert A.can("viewer", "pipeline.label") is False


def test_intermediate_signals_stay_trace_final_labels_at_close_and_quality_scores(tmp_path):
    c = C.load(env={})
    c["decision_pipeline"]["labelling"]["output_file"] = str(tmp_path / "labelled.jsonl.gz")
    c["decision_pipeline"]["labelling"]["training_export_file"] = str(tmp_path / "closed.jsonl")
    c["decision_pipeline"]["labelling"]["preference_pairs_file"] = str(tmp_path / "pairs.jsonl")

    chains = [
        # Open chain: red CI followed by fix & green rerun, PR not merged yet -> trace only, no final label
        {
            "card_key": "ORCH-100",
            "area_tags": ["implementation"],
            "ci_runs": [
                {"run": 1, "status": "FAILURE", "summary": "lint failed"},
                {"run": 2, "status": "SUCCESS", "summary": "all green"},
            ],
            "review_events": [{"author": "app-arch", "verdict": "REQUEST_CHANGES", "body": "fix null guard"}],
            "pr_merged": False,
            "gates_green": True,
            "later_outcome": "",
            "chief_attempts": [
                {"answer": "skip guard", "rejected": True},
                {"answer": "add null guard", "rejected": False},
            ],
            "subagent_steps": [
                {"conversation_id": "s1", "summary": "bad patch", "status": "rejected", "redo_summary": "clean patch"}
            ],
        },
        # Closed positive after 2 iterations
        {
            "card_key": "ORCH-101",
            "area_tags": ["technology/architecture"],
            "ci_runs": [{"run": 1, "status": "FAILURE"}, {"run": 2, "status": "SUCCESS"}],
            "pr_merged": True,
            "gates_green": True,
            "later_outcome": "merged",
            "subagent_steps": [
                {"conversation_id": "s2", "summary": "wrong config", "status": "rejected", "redo_summary": "single loader config"}
            ],
        },
        # Closed positive after 7 iterations (lower quality score than 2 iterations)
        {
            "card_key": "ORCH-102",
            "area_tags": ["technology/architecture"],
            "ci_runs": [{"run": i, "status": "FAILURE"} for i in range(1, 7)] + [{"run": 7, "status": "SUCCESS"}],
            "pr_merged": True,
            "gates_green": True,
            "later_outcome": "merged",
        },
        # Closed negative (reverted / reopened / abandoned)
        {
            "card_key": "ORCH-103",
            "area_tags": ["data"],
            "ci_runs": [{"run": 1, "status": "SUCCESS"}],
            "pr_merged": True,
            "gates_green": True,
            "later_outcome": "reverted",
        },
    ]

    with pytest.raises(PermissionError):
        OL.label_chains(c, chains, actor={"user": "orch-1", "role": "orchestrator"})

    res = OL.label_chains(c, chains, actor={"user": "lead-1", "role": "lead"})
    assert res["metrics"]["open_chains_in_training_set"] == 0
    assert res["metrics"]["intermediate_signals_as_final"] == 0

    by_key = {r["card_key"]: r for r in res["records"]}
    # Open chain retains trace but has NO final label
    r100 = by_key["ORCH-100"]
    assert r100["loop_closed"] is False
    assert r100["final_label"] is None
    assert len(r100["trace_signals"]) == 3  # 2 ci_runs + 1 review change request

    # Closed positive + quality score comparison
    r101, r102, r103 = by_key["ORCH-101"], by_key["ORCH-102"], by_key["ORCH-103"]
    assert r101["loop_closed"] is True and r101["final_label"] == "positive"
    assert r102["loop_closed"] is True and r102["final_label"] == "positive"
    assert r101["verification_iterations"] == 2 and r102["verification_iterations"] == 7
    assert r101["quality_score"] > r102["quality_score"]
    assert r103["loop_closed"] is True and r103["final_label"] == "negative"

    # Nightly training export contains strictly closed chains (3 closed, 0 open)
    exported = [json.loads(line) for line in pathlib.Path(res["training_export_file"]).read_text().splitlines() if line.strip()]
    assert {e["card_key"] for e in exported} == {"ORCH-101", "ORCH-102", "ORCH-103"}
    assert "ORCH-100" not in {e["card_key"] for e in exported}

    # Later rollout rollback appends correction while preserving earlier positive history
    corr = OL.append_rollout_correction(
        c,
        res["records"],
        card_key="ORCH-101",
        new_label="negative",
        evidence={"rollout_stage": "10%", "reason": "SLO breach"},
        actor={"user": "lead-1", "role": "lead"},
    )
    updated_101 = {r["card_key"]: r for r in corr["records"]}["ORCH-101"]
    assert updated_101["final_label"] == "negative"
    assert [h["label"] for h in updated_101["label_history"]] == ["positive", "negative"]
    assert updated_101["label_history"][0]["reason"] == "verification_loop_close"
    assert updated_101["label_history"][1]["evidence"]["rollout_stage"] == "10%"

    # Preference pairs capture chief-rejected sub-agent redos in same area
    pairs = [json.loads(line) for line in pathlib.Path(res["preference_pairs_file"]).read_text().splitlines() if line.strip()]
    assert any(p["rejected"] == "wrong config" and p["chosen"] == "single loader config" and p["area_tags"] == ["technology/architecture"] for p in pairs)
    assert any(p["rejected"] == "skip guard" and p["chosen"] == "add null guard" for p in pairs)


def test_labelling_io_budget_and_locked_fixture_integrity(tmp_path, monkeypatch):
    c = C.load(env={})
    c["decision_pipeline"]["labelling"]["output_file"] = str(tmp_path / "labelled.jsonl.gz")
    c["decision_pipeline"]["labelling"]["training_export_file"] = str(tmp_path / "closed.jsonl")
    c["decision_pipeline"]["labelling"]["preference_pairs_file"] = str(tmp_path / "pairs.jsonl")

    root = pathlib.Path(__file__).resolve().parents[2]
    fx_path = root / "regression" / "decision-label-fixture.jsonl"
    sha_path = root / "regression" / "decision-label-fixture.jsonl.sha256"
    fx_chains = eval_harness.load_locked_eval(fx_path, sha_path)
    expected_sha = sha_path.read_text(encoding="utf-8").split()[0]
    assert hashlib.sha256(fx_path.read_bytes()).hexdigest() == expected_sha

    def forbid_scan(*args, **kwargs):
        raise AssertionError("hot path must not scan filesystem")

    monkeypatch.setattr(os, "walk", forbid_scan)
    monkeypatch.setattr(pathlib.Path, "glob", forbid_scan)
    monkeypatch.setattr(pathlib.Path, "rglob", forbid_scan)

    t0 = time.perf_counter()
    res = OL.label_chains(c, fx_chains, actor={"user": "lead-1", "role": "lead"})
    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    budget = c["decision_pipeline"]["labelling"]["io_budget"]
    assert res["io_metrics"]["reads"] <= budget["max_reads"]
    assert res["io_metrics"]["writes"] <= budget["max_writes"]
    assert res["io_metrics"]["network_calls"] <= budget["max_network_calls"]
    assert elapsed_ms <= budget["max_latency_ms"]

    # Fixture accuracy check: known outcomes match expected_label
    by_key = {r["card_key"]: r for r in res["records"]}
    for item in fx_chains:
        assert by_key[item["card_key"]]["final_label"] == item["expected_label"]

    with gzip.open(res["output_file"], "rt", encoding="utf-8") as fh:
        stored = [json.loads(l) for l in fh if l.strip()]
    assert len(stored) == len(fx_chains)
