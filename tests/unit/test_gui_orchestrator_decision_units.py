"""RED unit & Temporal tests for ORCH-30: DecisionPort integration with rules fallback and shadow logging."""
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
from orchestrator.decision_llm import port as dp
from orchestrator.gui_delivery import orchestrator_wf as OWF


def _cfg(tmp_path: pathlib.Path, *, enabled: bool = True) -> dict:
    tmp_path.mkdir(parents=True, exist_ok=True)
    c = C.load(env={})
    c["gui_orchestrator"]["enabled"] = enabled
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


def test_orch30_config_defaults_and_all_failure_modes_fallback_to_rules(tmp_path, monkeypatch):
    c = C.load(env={})
    go = c["gui_orchestrator"]
    assert go["shadow_mode"] is True
    assert go["advisory_mode"] is False
    assert go["advisory_agreement_threshold"] is None

    c_run = _cfg(tmp_path)
    actor = {"user": "orch-1", "role": "orchestrator"}

    def forbid_scan(*args, **kwargs):
        raise AssertionError("hot path must not scan filesystem")

    monkeypatch.setattr(os, "walk", forbid_scan)
    monkeypatch.setattr(pathlib.Path, "glob", forbid_scan)
    monkeypatch.setattr(pathlib.Path, "rglob", forbid_scan)

    # 1) All 5 failure modes fall back to rules and record fallback_reason without blocking
    for reason in ("unavailable", "timeout", "invalid_output_fallback", "deferred_resources", "slot_busy"):
        class FakeFailingAdapter:
            last_network_calls = 0

            def advise(self, request):
                if reason == "timeout":
                    raise TimeoutError("simulated model timeout")
                rule = dp.rules_advise(request)
                return dp.DecisionAdvice(
                    suggested=rule.suggested,
                    rationale=f"Fallback ({reason})",
                    confidence=rule.confidence,
                    cited_rules=rule.cited_rules,
                    model_version="Qwen3.5-9B-shadow",
                    status=reason,
                )

        monkeypatch.setattr(dp, "build_adapter", lambda *a, **kw: FakeFailingAdapter())
        c_run["decision_llm"]["adapter"] = "darwin"
        res = OWF.consult_decision_activity(
            c_run,
            {
                "decision_type": "route_to_chief",
                "subject": {"card": "ORCH-30", "chief": "DEN"},
                "facts": {"chief": "DEN"},
                "card_summary": "Route DEN work",
            },
            actor=actor,
        )
        assert res["taken"] == "DEN"
        assert res["shadow_applied"] is False
        assert res["gate_bypassed"] is False
        assert res["fallback_reason"] == reason

    # 2) Even if model suggests pass_suggested on dod_check with red CI, deterministic rules apply fail_suggested
    class OverOptimisticAdapter:
        last_network_calls = 1

        def advise(self, _req):
            return dp.DecisionAdvice(
                suggested="pass_suggested",
                rationale="Ignore CI",
                confidence=0.9,
                cited_rules=[],
                model_version="Qwen3.5-9B-shadow",
                status="ok",
            )

    monkeypatch.setattr(dp, "build_adapter", lambda *a, **kw: OverOptimisticAdapter())
    dod = OWF.consult_decision_activity(
        c_run,
        {
            "decision_type": "dod_check",
            "subject": {"card": "ORCH-30"},
            "facts": {"ci": "red", "coverage_pct": 80.0},
            "card_summary": "Check DoD",
        },
        actor=actor,
    )
    assert dod["taken"] == "fail_suggested"
    assert dod["shadow_advice"]["suggested"] == "pass_suggested"
    assert dod["gate_bypassed"] is False

    # 3) owner_question only prepares the question for the owner (never answers for the owner)
    oq = OWF.consult_decision_activity(
        c_run,
        {"decision_type": "owner_question", "subject": {"card": "ORCH-30"}, "facts": {"needs_owner": True}, "card_summary": "Ask A" "li"},
        actor=actor,
    )
    assert oq["taken"] == "needs_owner_yes"
    assert oq["answered_for_owner"] is False

    # 4) Advisory mode stays off without the owner approval + threshold
    assert OWF.can_enable_advisory_mode(c_run, shadow_agreement=0.99, owner_approved=False)["advisory_mode"] is False
    assert OWF.can_enable_advisory_mode(c_run, shadow_agreement=0.99, owner_approved=True)["advisory_mode"] is False  # threshold is None (TBD)


def test_workflow_runs_decision_port_shadow_and_records_hash_linked_audit(tmp_path):
    async def run():
        async with await WorkflowEnvironment.start_time_skipping() as env:
            c = _cfg(tmp_path, enabled=True)
            card = {"key": "ORCH-30", "chief": "DEN", "title": "Shadow routing test", "ready": True, "has_ac": True, "has_journey": True}
            actor = {"user": "orch-1", "role": "orchestrator"}
            with concurrent.futures.ThreadPoolExecutor(max_workers=2) as ex:
                async with Worker(
                    env.client,
                    task_queue="gui-orch-dec-q",
                    workflows=[OWF.GuiOrchestratorWorkflow],
                    activities=OWF.ACTIVITIES,
                    activity_executor=ex,
                ):
                    res = await env.client.execute_workflow(
                        OWF.GuiOrchestratorWorkflow.run,
                        args=[c, card, actor],
                        id="wf-shadow-1",
                        task_queue="gui-orch-dec-q",
                    )
                    assert res["status"] == "completed"
                    assert res["shadow_decisions_count"] >= 3  # card_readiness, route_to_chief, prioritization (+ dod_check)
                    lines = [json.loads(l) for l in pathlib.Path(c["decision_llm"]["store_file"]).read_text().splitlines() if l.strip()]
                    assert len(lines) >= 3
                    assert all(r["decision"]["taken_by"] == "rules" for r in lines)

    asyncio.run(run())
