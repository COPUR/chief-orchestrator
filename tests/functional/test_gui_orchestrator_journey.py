"""RED E2E functional journey & nightly simulator volume tests for ORCH-33."""
from __future__ import annotations

import asyncio
import concurrent.futures
import hashlib
import json
import os
import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[2] / "src"))

import pytest
from temporalio.testing import WorkflowEnvironment
from temporalio.worker import Worker

from orchestrator import config as C
from orchestrator.gui_delivery import orchestrator_wf as OWF, port as gdp


ROOT = pathlib.Path(__file__).resolve().parents[2]


def _cfg(tmp_path: pathlib.Path) -> dict:
    tmp_path.mkdir(parents=True, exist_ok=True)
    c = C.load(env={})
    c["gui_orchestrator"]["enabled"] = True
    c["gui_orchestrator"]["verify"]["max_rework_rounds"] = 2
    c["gui_orchestrator"]["verify"]["verify_records_file"] = str(tmp_path / "verify.jsonl")
    c["gui_orchestrator"]["halt_state_file"] = str(tmp_path / "halt.json")
    c["decision_llm"]["adapter"] = "container"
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


def _load_locked_journey_fixture() -> dict[str, dict]:
    fx_p = ROOT / "regression" / "gui-orchestrator-journey-fixture.jsonl"
    sha_p = ROOT / "regression" / "gui-orchestrator-journey-fixture.jsonl.sha256"
    expected = sha_p.read_text(encoding="utf-8").strip().split()[0].lower()
    actual = hashlib.sha256(fx_p.read_bytes()).hexdigest().lower()
    assert actual == expected
    rows = [json.loads(l) for l in fx_p.read_text(encoding="utf-8").splitlines() if l.strip()]
    return {r["scenario"]: r for r in rows}


def test_gui_orchestrator_e2e_journey_all_five_scenarios(tmp_path, monkeypatch):
    fx = _load_locked_journey_fixture()

    def forbid_scan(*args, **kwargs):
        raise AssertionError("hot path must not scan filesystem")

    monkeypatch.setattr(os, "walk", forbid_scan)
    monkeypatch.setattr(pathlib.Path, "glob", forbid_scan)
    monkeypatch.setattr(pathlib.Path, "rglob", forbid_scan)

    # 1) Hermes guard refuses any bundle id containing hermes
    c_hermes = _cfg(tmp_path / "hermes")
    with pytest.raises(gdp.GuiDeliveryRefused):
        OWF.deliver_order_idempotent_activity(
            c_hermes,
            {
                "order_id": "ORD-HERMES",
                "chief": "PLT",
                "attempt": 1,
                "chat_title": "PLT",
                "app_bundle_id": fx["hermes_refused"]["app_bundle_id"],
                "order_text": "blocked",
            },
            actor={"user": "orch-1", "role": "orchestrator"},
        )

    async def run():
        async with await WorkflowEnvironment.start_time_skipping() as env:
            actor = {"user": "orch-1", "role": "orchestrator"}
            with concurrent.futures.ThreadPoolExecutor(max_workers=2) as ex:
                async with Worker(
                    env.client,
                    task_queue="gui-orch-journey-q",
                    workflows=[OWF.GuiOrchestratorWorkflow],
                    activities=OWF.ACTIVITIES,
                    activity_executor=ex,
                ):
                    # 2) Happy path E2E
                    c_ok = _cfg(tmp_path / "happy")
                    res_ok = await env.client.execute_workflow(
                        OWF.GuiOrchestratorWorkflow.run,
                        args=[c_ok, fx["happy"], actor],
                        id="journey-happy",
                        task_queue="gui-orch-journey-q",
                    )
                    assert res_ok["status"] == "completed"
                    assert res_ok["rework_rounds_sent"] == 0
                    receipts_ok = [json.loads(l) for l in pathlib.Path(c_ok["gui_delivery"]["receipts_file"]).read_text().splitlines() if l.strip()]
                    assert len(receipts_ok) == 1

                    # 3) Failure path -> bounded rework -> escalated
                    c_fail = _cfg(tmp_path / "fail")
                    res_fail = await env.client.execute_workflow(
                        OWF.GuiOrchestratorWorkflow.run,
                        args=[c_fail, fx["failure_escalate"], actor],
                        id="journey-fail",
                        task_queue="gui-orch-journey-q",
                    )
                    assert res_fail["status"] == "escalated" and res_fail["rework_rounds_sent"] == 2

                    # 4) Deferred on first attempt -> backoff -> delivers once
                    c_def = _cfg(tmp_path / "def")
                    res_def = await env.client.execute_workflow(
                        OWF.GuiOrchestratorWorkflow.run,
                        args=[c_def, fx["deferred_then_ok"], actor],
                        id="journey-deferred",
                        task_queue="gui-orch-journey-q",
                    )
                    assert res_def["status"] == "completed" and res_def["attempts"] == 2
                    receipts_def = [json.loads(l) for l in pathlib.Path(c_def["gui_delivery"]["receipts_file"]).read_text().splitlines() if l.strip()]
                    assert len(receipts_def) == 1

                    # 5) Halt path mid-loop -> stops during backoff and reports halted
                    c_halt = _cfg(tmp_path / "halt")
                    c_halt["gui_orchestrator"]["retry"]["initial_s"] = 5
                    h_halt = await env.client.start_workflow(
                        OWF.GuiOrchestratorWorkflow.run,
                        args=[c_halt, {**fx["happy"], "deferred_first": True}, actor],
                        id="journey-halt",
                        task_queue="gui-orch-journey-q",
                    )
                    await asyncio.sleep(0.05)
                    await h_halt.signal(OWF.GuiOrchestratorWorkflow.halt, "Dur")
                    res_halt = await h_halt.result()
                    assert res_halt["status"] == "halted"

    asyncio.run(run())


def test_gui_orchestrator_simulator_volume_suite_meets_baseline(tmp_path):
    c = _cfg(tmp_path / "vol")
    vol = OWF.run_simulator_volume_suite(c, cards_count=100, actor={"user": "orch-1", "role": "orchestrator"})
    assert vol["cards_processed"] == 100
    assert vol["duplicate_deliveries"] == 0
    assert vol["error_rate"] == 0.0

    baseline = json.loads((ROOT / "regression" / "gui-orchestrator-volume-baseline.json").read_text(encoding="utf-8"))
    cmp_ok = OWF.compare_volume_baseline(vol, baseline, max_p95_regression_pct=10.0)
    assert cmp_ok["ok"] is True

    # Regression > 10% above baseline must fail
    cmp_bad = OWF.compare_volume_baseline({**vol, "p95_ms": baseline["p95_ms"] * 1.25}, baseline, max_p95_regression_pct=10.0)
    assert cmp_bad["ok"] is False


def test_gui_orchestrator_simulator_journey_feature_parses_scenarios():
    feature = ROOT / "tests" / "acceptance" / "features" / "plt" / "30_gui_orchestrator_simulator_journey.feature"
    text = feature.read_text(encoding="utf-8")
    assert "@PLT-299" in text and "@ORCH-33" in text
    scenarios = [line.strip() for line in text.splitlines() if line.strip().startswith("Scenario:")]
    assert len(scenarios) == 6
