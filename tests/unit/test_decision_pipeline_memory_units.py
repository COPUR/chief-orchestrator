"""RED unit & journey tests for ORCH-26: Decision pipeline 7/8 (Mistake memory tagged by area and retrieved at decision time)."""
from __future__ import annotations

import hashlib
import json
import os
import pathlib
import sys
import time

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[2] / "src"))

import pytest

from orchestrator import config as C
from orchestrator.decision_llm import activities, eval_harness, mistake_memory as MM, port


def test_mistake_memory_nightly_update_even_when_training_skipped_and_lessons_tagged(tmp_path):
    c = C.load(env={})
    c["decision_pipeline"]["mistake_memory"]["store_file"] = str(tmp_path / "memory.jsonl")
    c["decision_pipeline"]["mistake_memory"]["top_k"] = 2

    chains = [
        # Closed negative chain in implementation area
        {
            "card_key": "ORCH-301",
            "area_tags": ["implementation"],
            "loop_closed": True,
            "final_label": "negative",
            "later_outcome": "reverted",
            "trace_signals": [{"kind": "ci_run", "status": "FAILURE", "summary": "missing RBAC check on webhook"}],
            "subagent_steps": [
                {"conversation_id": "s10", "status": "rejected", "summary": "hardcoded port 8080", "redo_summary": "read port from single config loader", "area_tags": ["implementation"]}
            ],
        },
        # Open chain with trace signal and sub-agent redo in data area
        {
            "card_key": "ORCH-302",
            "area_tags": ["data"],
            "loop_closed": False,
            "final_label": None,
            "trace_signals": [{"kind": "ci_run", "status": "FAILURE", "summary": "unbounded Postgres full scan in migration"}],
            "subagent_steps": [
                {"conversation_id": "s11", "status": "rejected", "summary": "SELECT * in loop", "redo_summary": "indexed batch query", "area_tags": ["data"]}
            ],
        },
    ]

    # Missing store returns empty cleanly before first update
    empty_ret = MM.retrieve_lessons(c, area="data", query_text="postgres", actor={"user": "orch-1", "role": "orchestrator"})
    assert empty_ret["lessons"] == [] and empty_ret["io_metrics"]["reads"] == 0

    with pytest.raises(PermissionError):
        MM.update_mistake_memory(c, chains, actor={"user": "viewer-1", "role": "viewer"}, training_skipped=True)

    # Runs even when training is skipped, and second update merges existing store
    upd = MM.update_mistake_memory(c, chains, actor={"user": "orch-1", "role": "orchestrator"}, training_skipped=True)
    assert upd["status"] == "ok" and upd["training_skipped"] is True
    assert upd["lessons_written"] >= 3
    upd2 = MM.update_mistake_memory(c, chains[:1], actor={"user": "orch-1", "role": "orchestrator"}, training_skipped=True)
    assert upd2["total_lessons"] == upd["total_lessons"] and upd2["io_metrics"]["reads"] == 1

    stored = [json.loads(l) for l in pathlib.Path(upd["store_file"]).read_text().splitlines() if l.strip()]
    assert any("implementation" in r["area_tags"] and r["evidence_ref"]["card_key"] == "ORCH-301" and r["final_label"] == "negative" for r in stored)
    assert any(r["kind"] == "subagent_rejection" and "implementation" in r["area_tags"] for r in stored)
    # Trace from open chain stays final_label=None (does not forge closed verdict)
    assert any(r["evidence_ref"]["card_key"] == "ORCH-302" and r["final_label"] is None for r in stored)


def test_mistake_memory_retrieval_io_budget_locked_fixture_and_zero_gate_change(tmp_path, monkeypatch):
    c = C.load(env={})
    c["decision_llm"]["adapter"] = "container"
    c["decision_llm"]["store_file"] = str(tmp_path / "decisions.jsonl")
    c["decision_pipeline"]["mistake_memory"]["store_file"] = str(tmp_path / "memory.jsonl")
    c["decision_pipeline"]["mistake_memory"]["top_k"] = 2

    root = pathlib.Path(__file__).resolve().parents[2]
    fx_path = root / "regression" / "decision-memory-fixture.jsonl"
    sha_path = root / "regression" / "decision-memory-fixture.jsonl.sha256"
    fx_rows = eval_harness.load_locked_eval(fx_path, sha_path)
    assert hashlib.sha256(fx_path.read_bytes()).hexdigest() == sha_path.read_text().split()[0]

    MM.update_mistake_memory(c, fx_rows, actor={"user": "orch-1", "role": "orchestrator"}, training_skipped=True)

    def forbid_scan(*args, **kwargs):
        raise AssertionError("hot path must not scan filesystem")

    monkeypatch.setattr(os, "walk", forbid_scan)
    monkeypatch.setattr(pathlib.Path, "glob", forbid_scan)
    monkeypatch.setattr(pathlib.Path, "rglob", forbid_scan)

    # Filtered retrieval for data area within top_k and I/O budget
    t0 = time.perf_counter()
    ret = MM.retrieve_lessons(c, area="data", query_text="postgres index query", actor={"user": "orch-1", "role": "orchestrator"})
    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    budget = c["decision_pipeline"]["mistake_memory"]["io_budget"]
    assert 1 <= len(ret["lessons"]) <= 2
    assert all("data" in ls["area_tags"] for ls in ret["lessons"])
    assert ret["io_metrics"]["reads"] <= budget["max_reads"]
    assert elapsed_ms <= budget["max_latency_ms"]

    # Relevance metric on fixture
    rel = MM.evaluate_retrieval_relevance(
        c,
        queries=[
            {"area": "data", "query": "postgres index"},
            {"area": "implementation", "query": "hardcoded port"},
        ],
        actor={"user": "orch-1", "role": "orchestrator"},
    )
    assert rel["metrics"]["retrieval_relevance"] == 1.0

    # Retrieval passes context into run_decision_activity WITHOUT altering gates
    req_without = port.DecisionRequest(
        decision_type="dod_check",
        subject={"card": "ORCH-99"},
        facts={"ci": "red", "coverage_pct": 88.0},
        card_summary="Data query change",
    )
    req_with = port.DecisionRequest(
        decision_type="dod_check",
        subject={"card": "ORCH-99"},
        facts={"ci": "red", "coverage_pct": 88.0, "area": "data"},
        card_summary="Data postgres index query change",
    )
    res_no = activities.run_decision_activity(c, actor={"user": "orch-wf", "role": "orchestrator"}, request=req_without, taken_by="rules", rationale="baseline")
    res_yes = activities.run_decision_activity(c, actor={"user": "orch-wf", "role": "orchestrator"}, request=req_with, taken_by="rules", rationale="with memory")
    assert res_yes["gate_bypassed"] is False
    assert res_yes["advice"]["suggested"] == res_no["advice"]["suggested"] == "fail_suggested"
    assert len(res_yes["record"]["inputs"]["retrieved_precedents"]) >= 1
    assert any("[data]" in p for p in res_yes["record"]["inputs"]["retrieved_precedents"])
