"""RED unit & pilot tests for ORCH-34: 1-chief live pilot behind a feature flag (off until Lead release)."""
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
from orchestrator.gui_delivery import orchestrator_wf as OWF


def _pilot_cfg(tmp_path: pathlib.Path, *, enabled: bool = False, released: bool = False) -> dict:
    tmp_path.mkdir(parents=True, exist_ok=True)
    c = C.load(env={})
    c["gui_orchestrator"]["enabled"] = True
    lp = c["gui_orchestrator"]["live_pilot"]
    lp["enabled"] = enabled
    lp["lead_released"] = released
    lp["pilot_chief"] = "PLT"
    lp["evidence_file"] = str(tmp_path / "pilot-evidence.jsonl")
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
    m1 = tmp_path / "m.gguf"
    m2 = tmp_path / "mm.gguf"
    m1.write_bytes(b"w")
    m2.write_bytes(b"p")
    gd["darwin"]["model_path"] = str(m1)
    gd["darwin"]["model_sha256"] = hashlib.sha256(b"w").hexdigest()
    gd["darwin"]["mmproj_path"] = str(m2)
    gd["darwin"]["mmproj_sha256"] = hashlib.sha256(b"p").hexdigest()
    c["release"]["file_dir"] = str(tmp_path / "events")
    return c


def test_live_pilot_off_by_default_and_uses_simulator(tmp_path, monkeypatch):
    c = C.load(env={})
    lp = c["gui_orchestrator"]["live_pilot"]
    assert lp["enabled"] is False
    assert lp["lead_released"] is False
    assert lp["pilot_chief"] == "PLT"

    c_off = _pilot_cfg(tmp_path, enabled=False, released=False)
    actor = {"user": "orch-1", "role": "orchestrator"}
    viewer = {"user": "viewer-1", "role": "viewer"}

    with pytest.raises(PermissionError):
        OWF.run_live_pilot_delivery(c_off, {"key": "ORCH-34", "chief": "PLT", "title": "Flag off check"}, actor=viewer)

    def forbid_scan(*args, **kwargs):
        raise AssertionError("hot path must not scan filesystem")

    monkeypatch.setattr(os, "walk", forbid_scan)
    monkeypatch.setattr(pathlib.Path, "glob", forbid_scan)
    monkeypatch.setattr(pathlib.Path, "rglob", forbid_scan)

    res = OWF.run_live_pilot_delivery(c_off, {"key": "ORCH-34", "chief": "PLT", "title": "Flag off check"}, actor=actor)
    assert res["mode"] == "container_simulator"
    assert res["touched_live_gui"] is False
    assert res["applied_shadow_advice"] == 0
    assert res["receipt"]["model_id"] == "simulator"


def test_live_pilot_released_resource_gate_and_halt_handling(tmp_path):
    c_live = _pilot_cfg(tmp_path / "live", enabled=True, released=True)
    actor = {"user": "orch-1", "role": "orchestrator"}
    lead = {"user": "lead-1", "role": "lead"}

    class FakeDarwinRuntime:
        def __init__(self, *, load1: float):
            self.load1 = load1
            self.docker_paused_calls = 0
            self.docker_restored_calls = 0
            self.containers = [{"name": "agent-squads-kaneo-1", "status": "healthy"}]

        def probe(self):
            return {"pressure_normal": True, "freeable_gib": 14.0, "swap_used_gb": 2.0, "load1": self.load1, "free_disk_gb": 25.0}

        def list_running_containers(self):
            return list(self.containers)

        def ax(self, args):
            if args[0] == "state":
                return 0, "app=com.google.antigravity\ninput=true\n"
            return 0, "matched=true\n"

        def quit_docker(self):
            self.docker_paused_calls += 1
            return 0, "stopped"

        def open_docker_and_wait(self):
            self.docker_restored_calls += 1
            return 0, "ready"

        def start_llama(self, _cfg):
            return 0, "started"

        def stop_llama(self):
            return 0, "stopped"

        def restore_docker_and_stop_llama(self, _cfg):
            self.docker_restored_calls += 1
            return {"docker_restored": True, "llama_stopped": True}

    # 1) High load1 > 20 -> defers WITHOUT pausing Docker or loading model
    rt_busy = FakeDarwinRuntime(load1=22.0)
    res_def = OWF.run_live_pilot_delivery(
        c_live,
        {"key": "ORCH-34", "chief": "PLT", "title": "Blocked on load1"},
        actor=actor,
        runtime=rt_busy,
    )
    assert res_def["status"] == "deferred_resources"
    assert rt_busy.docker_paused_calls == 0

    # 2) Other non-pilot chief blocked when live pilot targets 1 chief (PLT)
    res_other = OWF.run_live_pilot_delivery(
        c_live,
        {"key": "DEN-1", "chief": "DEN", "title": "Not pilot chief"},
        actor=actor,
        runtime=rt_busy,
    )
    assert res_other["mode"] == "container_simulator" and res_other["touched_live_gui"] is False

    # 3) Resource gate passes -> 1 live PLT delivery in shadow mode, evidence logged
    rt_ok = FakeDarwinRuntime(load1=4.0)
    t0 = time.perf_counter()
    # Provide container simulator fallback hook or FakeDarwin adapter deliver via runtime
    res_ok = OWF.run_live_pilot_delivery(
        c_live,
        {"key": "ORCH-34", "chief": "PLT", "title": "1-chief live pilot order"},
        actor=actor,
        runtime=rt_ok,
        pilot_deliver_override=lambda req, **_kw: {
            "status": "acknowledged",
            "reply_text": "PLT Ack",
            "receipt": {"order_id": req.order_id, "chief": "PLT", "status": "acknowledged", "hash": "sha-pilot-1", "model_id": "darwin-ax"},
            "docker_pause_s": 1.2,
            "containers_restored": rt_ok.list_running_containers(),
            "io_metrics": {"reads": 1, "writes": 1, "network_calls": 0},
        },
    )
    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    assert res_ok["status"] == "acknowledged"
    assert res_ok["mode"] == "live_darwin_pilot"
    assert res_ok["touched_live_gui"] is True
    assert res_ok["applied_shadow_advice"] == 0
    assert res_ok["docker_restore_success"] is True
    assert elapsed_ms <= c_live["gui_orchestrator"]["io_budget"]["max_latency_ms"]
    ev_lines = [json.loads(l) for l in pathlib.Path(c_live["gui_orchestrator"]["live_pilot"]["evidence_file"]).read_text().splitlines() if l.strip()]
    assert len(ev_lines) == 1 and ev_lines[0]["docker_pause_s"] == 1.2

    # 4) Halt 'Dur' stops pilot immediately and restores Docker
    OWF.halt_orchestrator_activity(c_live, reason="Dur", actor=lead, runtime=rt_ok)
    res_halt = OWF.run_live_pilot_delivery(c_live, {"key": "ORCH-34", "chief": "PLT", "title": "After halt"}, actor=actor, runtime=rt_ok)
    assert res_halt["status"] == "halted" and res_halt["touched_live_gui"] is False


def test_live_pilot_feature_parses_scenarios():
    feature = pathlib.Path(__file__).resolve().parents[2] / "tests" / "acceptance" / "features" / "plt" / "31_gui_orchestrator_live_pilot_flag.feature"
    text = feature.read_text(encoding="utf-8")
    assert "@PLT-305" in text and "@ORCH-34" in text
    scenarios = [line.strip() for line in text.splitlines() if line.strip().startswith("Scenario:")]
    assert len(scenarios) == 5
