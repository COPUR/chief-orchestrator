"""RED unit & Temporal tests for ORCH-32: Verify and rollback step tied to CI and gate results."""
from __future__ import annotations

import asyncio
import concurrent.futures
import json
import os
import pathlib
import sys
import time

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[2] / "src"))

import pytest
from temporalio.testing import WorkflowEnvironment
from temporalio.worker import Worker

from orchestrator import config as C
from orchestrator.gui_delivery import orchestrator_wf as OWF


def _cfg(tmp_path: pathlib.Path) -> dict:
    tmp_path.mkdir(parents=True, exist_ok=True)
    c = C.load(env={})
    c["gui_orchestrator"]["enabled"] = True
    c["gui_orchestrator"]["verify"]["max_rework_rounds"] = 2
    c["gui_orchestrator"]["verify"]["verify_records_file"] = str(tmp_path / "verify.jsonl")
    c["gui_orchestrator"]["halt_state_file"] = str(tmp_path / "halt.json")
    c["decision_llm"]["store_file"] = str(tmp_path / "decisions.jsonl")
    gd = c["gui_delivery"]
    gd["adapter"] = "container"
    gd["action_log"] = str(tmp_path / "gui-actions.jsonl")
    gd["receipts_file"] = str(tmp_path / "gui-receipts.jsonl")
    gd["containers_snapshot_dir"] = str(tmp_path / "snapshots")
    gd["watch_state_file"] = str(tmp_path / "watch-state.json")
    pathlib.Path(gd["watch_state_file"]).write_text("{}")
    gd["resource_gate"]["slot_lock"] = str(tmp_path / "model-slot.lock")
    c["release"]["file_dir"] = str(tmp_path / "events")
    return c


def test_verify_config_idempotency_coverage_threshold_and_rollback(tmp_path, monkeypatch):
    c = C.load(env={})
    vf = c["gui_orchestrator"]["verify"]
    assert vf["min_coverage_pct"] >= 85.0
    assert vf["max_rework_rounds"] >= 1

    c_run = _cfg(tmp_path)
    actor = {"user": "orch-1", "role": "orchestrator"}
    viewer = {"user": "viewer-1", "role": "viewer"}

    with pytest.raises(PermissionError):
        OWF.verify_pr_and_gates_activity(c_run, {"head_sha": "abc1", "ci_green": True, "gates_green": True, "coverage_pct": 90.0}, actor=viewer)

    def forbid_scan(*args, **kwargs):
        raise AssertionError("hot path must not scan filesystem")

    monkeypatch.setattr(os, "walk", forbid_scan)
    monkeypatch.setattr(pathlib.Path, "glob", forbid_scan)
    monkeypatch.setattr(pathlib.Path, "rglob", forbid_scan)

    # 1) Green verification -> passes & second call for same head_sha is idempotent
    t0 = time.perf_counter()
    ok1 = OWF.verify_pr_and_gates_activity(
        c_run,
        {"card_key": "ORCH-32", "head_sha": "sha-green-1", "ci_green": True, "gates_green": True, "coverage_pct": 89.2, "deleted_tests": 0, "gitleaks_clean": True},
        actor=actor,
    )
    ok2 = OWF.verify_pr_and_gates_activity(
        c_run,
        {"card_key": "ORCH-32", "head_sha": "sha-green-1", "ci_green": True, "gates_green": True, "coverage_pct": 89.2, "deleted_tests": 0, "gitleaks_clean": True},
        actor=actor,
    )
    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    assert ok1["verified"] is True and ok1["action"] == "done" and ok1["deduplicated"] is False
    assert ok2["verified"] is True and ok2["deduplicated"] is True and ok2["io_metrics"]["writes"] == 0
    assert elapsed_ms <= vf["io_budget"]["max_latency_ms"]

    # 2) Coverage <= 85.0 or deleted test MUST fail verification
    cov_bad = OWF.verify_pr_and_gates_activity(
        c_run,
        {"card_key": "ORCH-32", "head_sha": "sha-cov-85", "ci_green": True, "gates_green": True, "coverage_pct": 85.0, "deleted_tests": 0, "gitleaks_clean": True},
        actor=actor,
    )
    del_bad = OWF.verify_pr_and_gates_activity(
        c_run,
        {"card_key": "ORCH-32", "head_sha": "sha-del-1", "ci_green": True, "gates_green": True, "coverage_pct": 92.0, "deleted_tests": 1, "gitleaks_clean": True},
        actor=actor,
    )
    assert cov_bad["verified"] is False and cov_bad["action"] == "rework"
    assert del_bad["verified"] is False and del_bad["action"] == "rework"

    # 3) SLO breach during staged rollout triggers rollback automatically & records it
    rolled_back = []
    rb = OWF.verify_pr_and_gates_activity(
        c_run,
        {"card_key": "ORCH-32", "head_sha": "sha-slo-1", "ci_green": True, "gates_green": True, "coverage_pct": 91.0, "gitleaks_clean": True, "slo_breach": True, "rollout_stage": "10%"},
        actor=actor,
        release_rollback_fn=lambda sha, stage: rolled_back.append((sha, stage)) or {"rolled_back": True},
    )
    assert rb["verified"] is False and rb["action"] == "rollback" and rb["rollback_triggered"] is True
    assert rolled_back == [("sha-slo-1", "10%")]


def test_workflow_bounded_rework_then_escalation_via_temporal(tmp_path):
    async def run():
        async with await WorkflowEnvironment.start_time_skipping() as env:
            c = _cfg(tmp_path)
            card = {
                "key": "ORCH-32",
                "chief": "DEN",
                "title": "Rework limit test",
                "ready": True,
                "verify_evidence": {
                    "head_sha": "sha-red-1",
                    "ci_green": False,
                    "gates_green": False,
                    "coverage_pct": 70.0,
                    "failure_summary": "CI red on DEN unit suite",
                    "gitleaks_clean": True,
                },
            }
            actor = {"user": "orch-1", "role": "orchestrator"}
            with concurrent.futures.ThreadPoolExecutor(max_workers=2) as ex:
                async with Worker(
                    env.client,
                    task_queue="gui-orch-ver-q",
                    workflows=[OWF.GuiOrchestratorWorkflow],
                    activities=OWF.ACTIVITIES,
                    activity_executor=ex,
                ):
                    res = await env.client.execute_workflow(
                        OWF.GuiOrchestratorWorkflow.run,
                        args=[c, card, actor],
                        id="wf-rework-cap",
                        task_queue="gui-orch-ver-q",
                    )
                    assert res["status"] == "escalated"
                    assert res["rework_rounds_sent"] == 2  # capped at max_rework_rounds=2
                    receipts = [json.loads(l) for l in pathlib.Path(c["gui_delivery"]["receipts_file"]).read_text().splitlines() if l.strip()]
                    assert len(receipts) == 3  # initial order + 2 bounded rework orders

    asyncio.run(run())
