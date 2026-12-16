"""RED unit & Temporal tests for ORCH-31: Halt signal ('Dur'), shared resource gate, and ModelSlotLock dedup."""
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

from orchestrator import config as C, resource_slot as RS
from orchestrator.decision_llm import port as dlp
from orchestrator.gui_delivery import orchestrator_wf as OWF, port as gdp


def _cfg(tmp_path: pathlib.Path) -> dict:
    tmp_path.mkdir(parents=True, exist_ok=True)
    c = C.load(env={})
    c["gui_orchestrator"]["enabled"] = True
    c["gui_orchestrator"]["halt_state_file"] = str(tmp_path / "halt-state.json")
    c["decision_llm"]["store_file"] = str(tmp_path / "decisions.jsonl")
    gd = c["gui_delivery"]
    gd["adapter"] = "container"
    gd["action_log"] = str(tmp_path / "gui-actions.jsonl")
    gd["receipts_file"] = str(tmp_path / "gui-receipts.jsonl")
    gd["containers_snapshot_dir"] = str(tmp_path / "snapshots")
    gd["watch_state_file"] = str(tmp_path / "watch-state.json")
    pathlib.Path(gd["watch_state_file"]).write_text("{}")
    lock_p = str(tmp_path / "model-slot.lock")
    gd["resource_gate"]["slot_lock"] = lock_p
    c["decision_llm"]["resource_gate"]["slot_lock"] = lock_p
    c["release"]["file_dir"] = str(tmp_path / "events")
    return c


def test_shared_model_slot_lock_and_tightened_resource_gate_load1_cap(tmp_path):
    # 1) ModelSlotLock and SlotBusyError come from ONE shared module (not duplicated classes)
    assert dlp.ModelSlotLock is RS.ModelSlotLock
    assert gdp.ModelSlotLock is RS.ModelSlotLock
    assert dlp.SlotBusyError is RS.SlotBusyError
    assert gdp.SlotBusyError is RS.SlotBusyError

    # 2) Decision LLM and GUI Delivery share the same default <= 20.0 max_load1 threshold
    c = C.load(env={})
    assert c["gui_delivery"]["resource_gate"]["max_load1"] <= 20.0
    assert c["decision_llm"]["resource_gate"]["max_load1"] <= 20.0

    # 3) Config loader rejects max_load1 > 20.0
    bad_yaml = tmp_path / "bad.yaml"
    bad_yaml.write_text("decision_llm:\n  resource_gate:\n    max_load1: 25.0\n", encoding="utf-8")
    with pytest.raises(C.ConfigError):
        C.load(path=bad_yaml, env={})

    # 4) Concurrent model lock: decision model holding slot causes GUI text-helper to get SlotBusyError
    lock = RS.ModelSlotLock(tmp_path / "shared-slot.lock")
    lock2 = gdp.ModelSlotLock(tmp_path / "shared-slot.lock")
    with lock.acquire("decision-llm"):
        with pytest.raises(RS.SlotBusyError):
            with lock2.acquire("gui-text-helper"):
                pass

    # 5) Shared thresholds block load1 > 20, swap >= 10 GB, freeable < 10 GiB
    assert RS.check_shared_thresholds({"pressure_normal": True, "load1": 20.5, "swap_used_gb": 1.0, "freeable_gib": 12.0, "free_disk_gb": 20.0}, c["gui_delivery"]["resource_gate"]) == (False, "load1_above_limit")
    assert RS.check_shared_thresholds({"pressure_normal": True, "load1": 5.0, "swap_used_gb": 10.0, "freeable_gib": 12.0, "free_disk_gb": 20.0}, c["gui_delivery"]["resource_gate"]) == (False, "swap_above_limit")
    assert RS.check_shared_thresholds({"pressure_normal": True, "load1": 5.0, "swap_used_gb": 1.0, "freeable_gib": 9.5, "free_disk_gb": 20.0}, c["gui_delivery"]["resource_gate"]) == (False, "freeable_below_10gib")


def test_halt_dur_restores_docker_stops_llama_stays_halted_until_resume_and_io_budget(tmp_path, monkeypatch):
    c = _cfg(tmp_path)
    lead = {"user": "lead-1", "role": "lead"}
    viewer = {"user": "viewer-1", "role": "viewer"}

    def forbid_scan(*args, **kwargs):
        raise AssertionError("hot path must not scan filesystem")

    monkeypatch.setattr(os, "walk", forbid_scan)
    monkeypatch.setattr(pathlib.Path, "glob", forbid_scan)
    monkeypatch.setattr(pathlib.Path, "rglob", forbid_scan)

    class FakeRuntime:
        def __init__(self):
            self.docker_paused = True
            self.llama_running = True
            self.restored_containers = False
            self.stopped_llama = False

        def restore_docker_and_stop_llama(self, _cfg):
            self.docker_paused = False
            self.llama_running = False
            self.restored_containers = True
            self.stopped_llama = True
            return {"docker_restored": True, "llama_stopped": True}

    rt = FakeRuntime()
    with pytest.raises(PermissionError):
        OWF.halt_orchestrator_activity(c, reason="Dur", actor=viewer, runtime=rt)

    t0 = time.perf_counter()
    h = OWF.halt_orchestrator_activity(c, reason="Dur", actor=lead, runtime=rt)
    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    assert h["halted"] is True
    assert h["docker_restored"] is True and rt.docker_paused is False
    assert h["llama_stopped"] is True and rt.llama_running is False
    assert elapsed_ms <= c["gui_orchestrator"]["io_budget"]["max_latency_ms"]

    # Shared halt flag blocks new deliveries until explicit Lead/owner resume signal
    async def run():
        async with await WorkflowEnvironment.start_time_skipping() as env:
            card = {"key": "ORCH-31", "chief": "PLT", "title": "Must halt cleanly", "ready": True}
            orch_actor = {"user": "orch-1", "role": "orchestrator"}
            with concurrent.futures.ThreadPoolExecutor(max_workers=2) as ex:
                async with Worker(
                    env.client,
                    task_queue="gui-orch-halt-q",
                    workflows=[OWF.GuiOrchestratorWorkflow],
                    activities=OWF.ACTIVITIES,
                    activity_executor=ex,
                ):
                    # Workflow sees shared halt flag immediately -> zero deliveries
                    res_halted = await env.client.execute_workflow(
                        OWF.GuiOrchestratorWorkflow.run,
                        args=[c, card, orch_actor],
                        id="wf-halted-1",
                        task_queue="gui-orch-halt-q",
                    )
                    assert res_halted["status"] == "halted"
                    assert not pathlib.Path(c["gui_delivery"]["receipts_file"]).exists()

            # Orchestrator cannot resume; explicit Lead resume unblocks
            with pytest.raises(PermissionError):
                OWF.resume_orchestrator_activity(c, actor=orch_actor)
            resumed = OWF.resume_orchestrator_activity(c, actor=lead)
            assert resumed["halted"] is False

    asyncio.run(run())
