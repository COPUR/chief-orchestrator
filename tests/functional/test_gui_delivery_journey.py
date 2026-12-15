"""RED journey tests for ORCH-18: local GUI delivery agent (1-chief pilot, addendum 0907)."""
import http.server
import json
import os
import pathlib
import sys
import threading
import time

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[2] / "src"))

import pytest

from orchestrator import auth as A, config as C
from orchestrator.gui_delivery import activities, port


def _start_fake_llama_text_server(reply_json: dict):
    class Handler(http.server.BaseHTTPRequestHandler):
        def do_POST(self):
            length = int(self.headers.get("Content-Length", "0"))
            _ = self.rfile.read(length)
            payload = {
                "choices": [{"message": {"content": json.dumps(reply_json)}}]
            }
            body = json.dumps(payload).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            return None

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv


def test_gui_delivery_config_and_rbac():
    c = C.load(env={})
    gd = c["gui_delivery"]
    assert gd["adapter"] == "container"
    assert gd["pilot_stage"] == 1
    assert gd["darwin"]["host"] == "127.0.0.1"
    assert gd["darwin"]["hard_cap_s"] == 600
    assert gd["resource_gate"]["min_reclaimable_gib"] >= 10.0
    assert gd["resource_gate"]["abort_freeable_gib"] == 3.0
    assert gd["resource_gate"]["max_swap_gb"] <= 10.0
    assert gd["resource_gate"]["max_load1"] <= 20.0
    assert "com.google.antigravity" in gd["allowed_apps"]
    assert "hermes" not in " ".join(gd["allowed_apps"]).lower()

    assert A.can("orchestrator", "gui.deliver") is True
    assert A.can("orchestrator", "gui.read") is True
    assert A.can("viewer", "gui.deliver") is False


def test_journey_gui_delivery_darwin_ax_tree_docker_pause_and_rollback(tmp_path):
    c = C.load(env={})
    gd = c["gui_delivery"]
    gd["adapter"] = "darwin"
    gd["action_log"] = str(tmp_path / "gui-actions.jsonl")
    gd["receipts_file"] = str(tmp_path / "gui-receipts.jsonl")
    gd["containers_snapshot_dir"] = str(tmp_path / "snapshots")
    gd["watch_state_file"] = str(tmp_path / "watch-state.json")
    pathlib.Path(gd["watch_state_file"]).write_text("{}")
    gd["resource_gate"]["slot_lock"] = str(tmp_path / "model-slot.lock")
    c["release"]["file_dir"] = str(tmp_path / "events")

    srv = _start_fake_llama_text_server(
        {
            "classification": "acknowledged",
            "order_id": "ORD-20261215-01",
            "excerpt": "DEN picked ORD-20261215-01; RED test ETA 15m",
        }
    )
    try:
        gd["darwin"]["port"] = srv.server_address[1]
        events = []

        class FakeRuntime:
            def __init__(self):
                self.llama_running = False
                self.docker_running = True
                self.containers = [
                    {"name": "agent-squads-kaneo-1", "status": "healthy"},
                    {"name": "chief-orch-temporal", "status": "healthy"},
                ]

            def ax(self, args):
                events.append(("ax", tuple(args)))
                if args[0] == "state":
                    return 0, "SEARCH_BUTTON=present\nHEADER=DEN Chief\nMSG_INPUT=present\nMSG_LEN=0\nDIALOGS=0\n"
                if args[0] in ("open-search", "set-search", "pick"):
                    return 0, "HEADER=DEN Chief\nMSG_INPUT=present\n"
                return 0, ""

            def send_and_read_reply(self, app_bundle_id, chat_title, text):
                events.append(("deliver", app_bundle_id, chat_title))
                return "Ack ORD-20261215-01: DEN picked; RED test ETA 15m"

            def list_running_containers(self):
                return list(self.containers)

            def quit_docker(self):
                events.append(("docker_quit",))
                self.docker_running = False

            def reopen_docker(self):
                events.append(("docker_reopen",))
                self.docker_running = True

            def start_container(self, name):
                events.append(("start_container", name))

            def check_endpoints(self):
                events.append(("check_endpoints",))
                return self.docker_running

            def memory_probe(self):
                return {"pressure_normal": True, "freeable_gib": 13.5, "swap_used_gb": 2.0, "load1": 5.0, "free_disk_gb": 20.0}

            def start_llama_server(self):
                events.append(("llama_start",))
                self.llama_running = True

            def stop_llama_server(self):
                events.append(("llama_stop",))
                self.llama_running = False

            def is_port_free(self, port_num):
                return not self.llama_running

        rt = FakeRuntime()
        res = activities.run_gui_delivery_activity(
            c,
            actor={"user": "orch-1", "role": "orchestrator"},
            order_id="ORD-20261215-01",
            chief="DEN",
            chat_title="DEN Chief",
            app_bundle_id="com.google.antigravity",
            order_text="Order ORD-20261215-01: proceed",
            runtime=rt,
        )
        assert res["status"] == "acknowledged"
        assert res["receipt"]["order_id"] == "ORD-20261215-01"
        assert res["receipt"]["status"] == "acknowledged"
        assert rt.llama_running is False
        assert rt.docker_running is True
        assert json.loads(pathlib.Path(gd["watch_state_file"]).read_text()).get("gui_pilot_docker_paused") is False
        assert ("docker_quit",) in events and ("docker_reopen",) in events
        assert ("llama_start",) in events and ("llama_stop",) in events
        assert len(list((tmp_path / "snapshots").glob("*.json"))) == 1
        assert len(list((tmp_path / "events").glob("*.jsonl"))) == 1
        assert port.build_adapter("darwin", gd).read_reply("ORD-20261215-01", "DEN")["status"] == "acknowledged"
    finally:
        srv.shutdown()


def test_negative_resource_gate_timeout_rollback_rbac_and_io_budget(tmp_path, monkeypatch):
    c = C.load(env={})
    gd = c["gui_delivery"]
    gd["adapter"] = "darwin"
    gd["action_log"] = str(tmp_path / "gui-actions.jsonl")
    gd["receipts_file"] = str(tmp_path / "gui-receipts.jsonl")
    gd["containers_snapshot_dir"] = str(tmp_path / "snapshots")
    gd["watch_state_file"] = str(tmp_path / "watch-state.json")
    pathlib.Path(gd["watch_state_file"]).write_text("{}")
    gd["resource_gate"]["slot_lock"] = str(tmp_path / "model-slot.lock")
    c["release"]["file_dir"] = str(tmp_path / "events")

    # 1. Unauthorized role refused
    with pytest.raises(PermissionError):
        activities.run_gui_delivery_activity(
            c,
            actor={"user": "viewer-1", "role": "viewer"},
            order_id="ORD-X",
            chief="DEN",
            chat_title="DEN Chief",
            app_bundle_id="com.google.antigravity",
            order_text="hi",
        )

    # 2. App outside manifest refused
    with pytest.raises(port.GuiDeliveryRefused):
        activities.run_gui_delivery_activity(
            c,
            actor={"user": "orch-1", "role": "orchestrator"},
            order_id="ORD-X",
            chief="DEN",
            chat_title="DEN Chief",
            app_bundle_id="com.unknown.hermes",
            order_text="hi",
        )

    # 3. Low freeable memory -> deferred_resources, never starts llama-server, restores Docker
    class LowMemRuntime:
        llama_started = False
        docker_reopened = False

        def list_running_containers(self):
            return [{"name": "agent-squads-kaneo-1", "status": "healthy"}]

        def quit_docker(self):
            return None

        def reopen_docker(self):
            self.docker_reopened = True

        def check_endpoints(self):
            return True

        def memory_probe(self):
            return {"pressure_normal": True, "freeable_gib": 6.5, "swap_used_gb": 4.0, "load1": 6.0, "free_disk_gb": 20.0}

        def start_llama_server(self):
            self.llama_started = True

        def stop_llama_server(self):
            return None

        def is_port_free(self, port_num):
            return True

    rt_low = LowMemRuntime()
    res_def = activities.run_gui_delivery_activity(
        c,
        actor={"user": "orch-1", "role": "orchestrator"},
        order_id="ORD-LOW",
        chief="DEN",
        chat_title="DEN Chief",
        app_bundle_id="com.google.antigravity",
        order_text="Order ORD-LOW",
        runtime=rt_low,
    )
    assert res_def["status"] == "deferred_resources"
    assert rt_low.llama_started is False
    assert rt_low.docker_reopened is True

    # 4. Timeout / error during text step triggers compensation rollback (llama stopped, Docker reopened)
    class FailingRuntime(LowMemRuntime):
        llama_stopped = False

        def memory_probe(self):
            return {"pressure_normal": True, "freeable_gib": 14.0, "swap_used_gb": 1.0, "load1": 3.0, "free_disk_gb": 20.0}

        def stop_llama_server(self):
            self.llama_stopped = True

        def ax(self, args):
            raise TimeoutError("AX timeout")

    rt_fail = FailingRuntime()
    with pytest.raises(TimeoutError):
        activities.run_gui_delivery_activity(
            c,
            actor={"user": "orch-1", "role": "orchestrator"},
            order_id="ORD-FAIL",
            chief="DEN",
            chat_title="DEN Chief",
            app_bundle_id="com.google.antigravity",
            order_text="Order ORD-FAIL",
            runtime=rt_fail,
        )
    assert rt_fail.llama_stopped is True
    assert rt_fail.docker_reopened is True

    # 5. Container simulator + I/O budget gate (zero directory scans on hot path, full budget assertions)
    def forbid_scan(*args, **kwargs):
        raise AssertionError("hot path must not scan filesystem")

    monkeypatch.setattr(os, "walk", forbid_scan)
    monkeypatch.setattr(pathlib.Path, "glob", forbid_scan)
    monkeypatch.setattr(pathlib.Path, "rglob", forbid_scan)
    c["gui_delivery"]["adapter"] = "container"
    c["release"]["file_dir"] = str(tmp_path / "events_sim")
    t0 = time.perf_counter()
    res_sim = activities.run_gui_delivery_activity(
        c,
        actor={"user": "orch-1", "role": "orchestrator"},
        order_id="ORD-SIM-1",
        chief="DEN",
        chat_title="DEN Chief",
        app_bundle_id="com.google.antigravity",
        order_text="Order ORD-SIM-1",
    )
    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    budget = c["gui_delivery"]["io_budget"]
    assert res_sim["status"] == "acknowledged"
    assert res_sim["io_metrics"]["reads"] <= budget["max_reads"]
    assert res_sim["io_metrics"]["writes"] <= budget["max_writes"]
    assert res_sim["io_metrics"]["network_calls"] <= budget["max_network_calls"]
    assert elapsed_ms <= budget["max_latency_ms"]
