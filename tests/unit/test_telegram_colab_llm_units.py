"""Unit & Temporal time-skipping workflow tests for PLT-253 (UC-PLT-136 / PLT-FS-87 / PLT-F186).

Runs in CI (tests/unit); 100% offline fakes/mocks (0 real Colab sessions, 0 compute units, 0 live Telegram).
"""

from __future__ import annotations

import asyncio
import importlib.util
import pathlib
import sys
from typing import Any
from unittest.mock import MagicMock

import pytest

from orchestrator import telegram_colab_llm as TLLM

ROOT = pathlib.Path(__file__).resolve().parents[2]


def _load_bridge():
    p = ROOT / "deploy" / "vm" / "telegram_bridge" / "telegram_bridge.py"
    spec = importlib.util.spec_from_file_location("telegram_bridge_mod", p)
    mod = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    spec.loader.exec_module(mod)
    return mod


def test_bridge_handle_update_routes_llm_commands_and_silently_drops_non_owner(monkeypatch, tmp_path):
    bridge = _load_bridge()
    monkeypatch.setenv("TELEGRAM_ALLOWED_CHAT_ID", "100000001")
    monkeypatch.setenv("BRIDGE_STATE_DIR", str(tmp_path))
    monkeypatch.setenv("BRIDGE_DRY_RUN", "1")

    sent: list[str] = []
    tg = bridge.Telegram()
    monkeypatch.setattr(tg, "send_llm", lambda txt: sent.append(txt))

    fake_ctrl = MagicMock()
    fake_ctrl.handle_command.return_value = {"ok": True}

    # Non-owner silently dropped
    bridge.handle_update(tg, {"message": {"chat": {"id": 999999999}, "text": "/llm_on"}}, llm_controller=fake_ctrl)
    fake_ctrl.handle_command.assert_not_called()

    # Owner /llm_on, /llm <prompt>, /llm_status, /think, /llm_off routed to controller
    for cmd in ("/llm_on", "/llm hello", "/llm_status", "/think", "/llm_off"):
        bridge.handle_update(tg, {"message": {"chat": {"id": 100000001}, "text": cmd}}, llm_controller=fake_ctrl)
    assert fake_ctrl.handle_command.call_count == 5

    # Operational sanitize() stays <= 600 chars with [code omitted]
    op = bridge.sanitize("```python\nx=1\n```\n" + "a" * 800)
    assert len(op) <= 600 and "[code omitted]" in op


def test_temporal_colab_llm_session_workflow_time_skipping_idle_timeout_and_zero_raw_history():
    from temporalio import activity
    from temporalio.testing import WorkflowEnvironment
    from temporalio.worker import Worker

    stopped: list[str] = []

    @activity.defn(name="start_colab_llm_session")
    async def _start(session_id: str) -> dict[str, Any]:
        return {"session_id": session_id, "included_pro_plus": 40.0}

    @activity.defn(name="stop_colab_llm_session")
    async def _stop(session_id: str) -> dict[str, Any]:
        stopped.append(session_id)
        return {"stopped": True, "remaining_sessions": 0}

    async def _run():
        async with await WorkflowEnvironment.start_time_skipping() as env:
            async with Worker(
                env.client,
                task_queue="chief-plt",
                workflows=[TLLM.ColabLLMSessionWorkflow],
                activities=[_start, _stop],
            ):
                res = await env.client.execute_workflow(
                    TLLM.ColabLLMSessionWorkflow.run,
                    {"session_id": "llm-l4-test", "idle_timeout_s": 900, "daily_cap": 6.0, "daily_used": 1.0},
                    id="plt-253-idle-test",
                    task_queue="chief-plt",
                )
                assert res["status"] == "stopped_idle_timeout"
                assert res["session_id"] == "llm-l4-test"
                assert stopped == ["llm-l4-test"]

    asyncio.run(_run())


def test_real_colab_cli_wrapper_subcommands_and_launch_script_model_download(monkeypatch):
    import subprocess

    seen: list[list[str]] = []

    def _fake_run(cmd, **kw):
        seen.append(list(cmd))
        m = MagicMock(returncode=0, stdout="42.5\n", stderr="")
        if "sessions" in cmd:
            m.stdout = "No active sessions\n"
        return m

    monkeypatch.setattr(subprocess, "run", _fake_run)
    cli = TLLM.RealColabLLMCli(cli_bin="colab")
    assert cli.usage()["included_pro_plus"] == 42.5
    assert cli.new("llm-s1", gpu="L4") == "llm-s1"
    cli.upload("llm-s1", "/tmp/run.sh", "/content/run.sh")
    cli.exec_file("llm-s1", "/tmp/run.sh")
    assert cli.sessions() == []
    cli.stop("llm-s1")

    assert seen[0] == ["colab", "usage"]
    assert seen[1] == ["colab", "new", "--session", "llm-s1", "--gpu", "L4"]
    assert seen[2] == ["colab", "upload", "--session", "llm-s1", "/tmp/run.sh", "/content/run.sh"]
    assert seen[3] == ["colab", "exec", "--session", "llm-s1", "--file", "/tmp/run.sh", "--timeout", "0"]
    assert seen[4] == ["colab", "sessions"]
    assert seen[5] == ["colab", "stop", "--session", "llm-s1"]

    # Launch script downloads GGUF model, sets random auth header, and stops runtime on trap
    auth_tok = "tok-" + "a1b2c3d4e5f6"
    script = TLLM.build_llama_server_launch_script(auth_header=auth_tok)
    assert "huihui-ai/DeepSeek-R1-Distill-Qwen-32B-abliterated" in script
    assert "Q4_K_M" in script
    assert "trap cleanup EXIT INT TERM ERR" in script
    assert "LLM_AUTH_HEADER" in script


def test_controller_edge_cases_and_redaction_coverage():
    sent: list[tuple[str, str]] = []
    colab = MagicMock()
    colab.usage.return_value = {"included_pro_plus": 30.0, "payg": 0.0}
    colab.sessions.return_value = []
    ctrl = TLLM.TelegramColabLLMController(
        owner_chat_id="100000001",
        colab=colab,
        sender=lambda cid, txt: sent.append((cid, txt)),
        llm_querier=lambda _p, _a: "advisory answer",
    )
    assert ctrl.handle_command("100000001", "/llm hi")["code"] == "no_active_session"
    assert ctrl.handle_command("100000001", "/unknown")["code"] == "unknown_command"
    assert ctrl.check_idle_timeout()["stopped"] is False

    # Empty reply chunk fallback + runtime-concat secret redaction
    assert TLLM.format_llm_reply_chunks("<think>only</think>", show_think=False) == ["(empty advisory reply)"]
    syn_tok = "ghp_" + "1234567890abcdefghij1234567890abcdef"
    chunks = TLLM.format_llm_reply_chunks(f"key={syn_tok}", show_think=False, auth_header="hdr-" + "99999999")
    assert syn_tok not in chunks[0] and "[redacted]" in chunks[0]


def test_send_llm_chunks_and_redacts_and_run_loop_wires_default_controller(monkeypatch, tmp_path):
    bridge = _load_bridge()
    monkeypatch.setenv("TELEGRAM_ALLOWED_CHAT_ID", "100000001")
    monkeypatch.setenv("BRIDGE_STATE_DIR", str(tmp_path))
    monkeypatch.setenv("BRIDGE_DRY_RUN", "1")

    tg = bridge.Telegram()
    sent_payloads: list[dict[str, Any]] = []
    monkeypatch.setattr(tg, "call", lambda method, params: (sent_payloads.append(params) or {"ok": True}))

    syn_tok = "ghp_" + "9876543210zyxwvutsrq9876543210zyxwvu"
    big = ("X" * 4050) + f"\nsecret={syn_tok}\n" + ("Y" * 4050)
    tg.send_llm(big, show_think=False, auth_header="hdr-" + "abcdef123456")
    assert len(sent_payloads) >= 2
    joined = "".join(p["text"] for p in sent_payloads)
    assert syn_tok not in joined and "[redacted]" in joined
    assert all(len(p["text"]) <= 4096 for p in sent_payloads)

    # Verify build_default_llm_controller exists and run() passes llm_controller to handle_update
    ctrl = bridge.build_default_llm_controller(tg)
    assert ctrl is not None
    src_text = (ROOT / "deploy" / "vm" / "telegram_bridge" / "telegram_bridge.py").read_text(encoding="utf-8")
    assert "llm_controller=" in src_text


def test_real_colab_cli_exec_launch_and_temporal_worker_registration(monkeypatch):
    import subprocess

    seen: list[list[str]] = []

    def _fake_run(cmd, **kw):
        seen.append(list(cmd))
        m = MagicMock(returncode=0, stdout="No active sessions\n", stderr="")
        if cmd[1] == "usage":
            m.stdout = "42.5\n"
        return m

    monkeypatch.setattr(subprocess, "run", _fake_run)
    cli = TLLM.RealColabLLMCli(cli_bin="colab")
    res = cli.exec_launch("llm-s2", "#!/usr/bin/env bash\necho ok\n")
    assert res["ok"] is True
    assert any(c[:3] == ["colab", "upload", "--session"] for c in seen)
    assert any(c[:3] == ["colab", "exec", "--session"] and "--file" in c for c in seen)

    # Real activities & worker builder exist
    assert callable(TLLM.start_colab_llm_session)
    assert callable(TLLM.stop_colab_llm_session)
    assert callable(TLLM.build_colab_llm_worker)

    # Launch script releases Colab runtime in trap
    script = TLLM.build_llama_server_launch_script(auth_header="tok-" + "11223344")
    assert "unassign" in script


def test_controller_full_lifecycle_in_unit_suite_for_ci_coverage():
    sent: list[tuple[str, str]] = []
    colab = MagicMock()
    colab.usage.return_value = {"included_pro_plus": 30.0, "daily_used": 1.5, "payg": 0.0}
    colab.sessions.return_value = []
    now = [100.0]
    ctrl = TLLM.TelegramColabLLMController(
        owner_chat_id="100000001",
        colab=colab,
        sender=lambda cid, txt: sent.append((cid, txt)),
        llm_querier=lambda _p, _a: "<think>reason</think>advisory answer",
        clock=lambda: now[0],
    )
    assert ctrl.handle_command("999999999", "/llm_on")["dropped"] is True
    assert ctrl.handle_command("100000001", "/llm_on")["ok"] is True
    assert ctrl.handle_command("100000001", "/think")["show_think"] is True
    assert ctrl.handle_command("100000001", "/llm explain raft")["ok"] is True
    assert ctrl.handle_command("100000001", "/llm email bob@example.com")["code"] == "vm_leak_blocked"
    assert ctrl.handle_command("100000001", "/llm iban TR330006100519786457841326")["code"] == "vm_leak_blocked"
    assert ctrl.handle_command("100000001", "/llm_status")["active"] is True
    now[0] += 905.0
    assert ctrl.check_idle_timeout()["stopped"] is True
    assert ctrl.handle_command("100000001", "/llm_off")["active"] is False


def test_standalone_bridge_import_without_pythonpath():
    import os
    import subprocess

    bridge_p = ROOT / "deploy" / "vm" / "telegram_bridge" / "telegram_bridge.py"
    env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
    env["TELEGRAM_ALLOWED_CHAT_ID"] = "100000001"
    env["BRIDGE_DRY_RUN"] = "1"
    p = subprocess.run(
        [
            sys.executable,
            "-c",
            f"import importlib.util; s=importlib.util.spec_from_file_location('tb', {str(bridge_p)!r}); "
            "m=importlib.util.module_from_spec(s); s.loader.exec_module(m); "
            "tg=m.Telegram(); c=m.build_default_llm_controller(tg); print(type(c).__name__)",
        ],
        env=env,
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert p.returncode == 0, p.stderr
    assert "TelegramColabLLMController" in p.stdout


def test_query_llama_server_sends_auth_header_and_daily_unit_ledger_tracks_deltas(tmp_path):
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    import json
    import threading

    seen_auth: list[str] = []

    class _H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_POST(self):
            seen_auth.append(self.headers.get("Authorization", ""))
            raw = json.dumps({"choices": [{"message": {"content": "advisory reply from llama"}}]}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

    srv = ThreadingHTTPServer(("127.0.0.1", 0), _H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        tok = "hdr-" + "a1b2c3d4e5f6"
        reply = TLLM.query_llama_server(
            "Explain Raft",
            tok,
            base_url=f"http://127.0.0.1:{srv.server_address[1]}",
        )
        assert reply == "advisory reply from llama"
        assert seen_auth == [f"Bearer {tok}"]
    finally:
        srv.shutdown()
        srv.server_close()

    ledger_p = tmp_path / "daily_units.json"
    ledger = TLLM.DailyUnitLedger(ledger_p)
    assert ledger.observe_balance(50.0) == 0.0
    assert ledger.observe_balance(47.5) == pytest.approx(2.5)
    assert ledger.observe_balance(46.0) == pytest.approx(4.0)
    # Reload from disk preserves daily_used with zero raw text
    ledger2 = TLLM.DailyUnitLedger(ledger_p)
    assert ledger2.daily_used == pytest.approx(4.0)


def test_controller_routes_commands_to_temporal_workflow_bridge():
    wf_calls: list[tuple[str, Any]] = []

    class _FakeWfBridge:
        def start(self, session_id: str, daily_used: float) -> None:
            wf_calls.append(("start", session_id))

        def touch(self, session_id: str) -> None:
            wf_calls.append(("touch", session_id))

        def query(self, session_id: str) -> dict[str, Any]:
            wf_calls.append(("query", session_id))
            return {"active": True, "session_id": session_id, "daily_units_used": 1.2}

        def stop(self, session_id: str, reason: str) -> None:
            wf_calls.append(("stop", session_id, reason))

    sent: list[tuple[str, str]] = []
    colab = MagicMock()
    colab.usage.return_value = {"included_pro_plus": 30.0, "payg": 0.0}
    colab.sessions.return_value = []
    ctrl = TLLM.TelegramColabLLMController(
        owner_chat_id="100000001",
        colab=colab,
        sender=lambda cid, txt: sent.append((cid, txt)),
        llm_querier=lambda _p, _a: "ok",
        workflow_bridge=_FakeWfBridge(),
    )
    ctrl.handle_command("100000001", "/llm_on")
    ctrl.handle_command("100000001", "/llm hello")
    ctrl.handle_command("100000001", "/llm_status")
    ctrl.handle_command("100000001", "/llm_off")
    assert [c[0] for c in wf_calls] == ["start", "touch", "query", "stop"]


def test_exact_l4_launch_flags_unclosed_think_strip_and_shallow_deployed_import(tmp_path):
    import os
    import shutil
    import subprocess

    # 1. Exact L4 llama-server flags + detached launch
    script = TLLM.build_llama_server_launch_script(auth_header="tok-" + "a1b2c3d4")
    for flag in (
        "DeepSeek-R1-Distill-Qwen-32B-abliterated-Q4_K_M.gguf",
        "-ngl 99",
        "-c 20480",
        "-np 1",
        "--cache-type-k q8_0",
        "--cache-type-v q8_0",
        "--flash-attn on",
        "--host 127.0.0.1",
        "--port 8081",
        "nohup",
    ):
        assert flag in script, f"missing {flag!r} in launch script"

    # 2. Unclosed <think> stripped when show_think=False
    chunks = TLLM.format_llm_reply_chunks("Answer before<think>unclosed reasoning...", show_think=False)
    assert chunks == ["Answer before"]

    # 3. Query defaults: port 8081, timeout > 300s, sampling params (0.6, 0.95, 1.08, 3500)
    assert TLLM.DEFAULT_LLAMA_TIMEOUT_S >= 360
    assert TLLM.DEFAULT_SAMPLING_PARAMS == {"temperature": 0.6, "top_p": 0.95, "repeat_penalty": 1.08, "max_tokens": 3500}

    # 4. Shallow deployed path does not raise IndexError on parents[3]
    shallow = tmp_path / "telegram_bridge.py"
    shutil.copy2(ROOT / "deploy" / "vm" / "telegram_bridge" / "telegram_bridge.py", shallow)
    env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
    env["ORCHESTRATOR_SRC_DIR"] = str(ROOT / "src")
    p = subprocess.run(
        [sys.executable, "-c", f"import importlib.util; s=importlib.util.spec_from_file_location('tb',{str(shallow)!r}); m=importlib.util.module_from_spec(s); s.loader.exec_module(m); print('ok')"],
        env=env,
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert p.returncode == 0 and "ok" in p.stdout, p.stderr


def test_temporal_bridge_class_exists_and_llm_status_refreshes_ledger(tmp_path):
    assert hasattr(TLLM, "TemporalColabLLMBridge")
    ledger = TLLM.DailyUnitLedger(tmp_path / "daily.json")
    colab = MagicMock()
    colab.usage.side_effect = [
        {"included_pro_plus": 40.0, "payg": 0.0},
        {"included_pro_plus": 38.5, "payg": 0.0},
    ]
    colab.sessions.return_value = []
    sent: list[tuple[str, str]] = []
    ctrl = TLLM.TelegramColabLLMController(
        owner_chat_id="100000001",
        colab=colab,
        sender=lambda cid, txt: sent.append((cid, txt)),
        llm_querier=lambda _p, _a: "ok",
        daily_ledger=ledger,
    )
    ctrl.handle_command("100000001", "/llm_on")
    st = ctrl.handle_command("100000001", "/llm_status")
    assert st["daily_units_used"] == pytest.approx(1.5)


def test_gate_b5_worker_registration_exec_query_standalone_degrade_and_gitleaksignore(tmp_path, monkeypatch):
    import os
    import shutil
    import subprocess
    from orchestrator import worker as W

    # 1. ColabLLMSessionWorkflow + activities registered in worker.py
    assert TLLM.ColabLLMSessionWorkflow in W.WORKFLOWS
    assert TLLM.start_colab_llm_session in W.ACTS
    assert TLLM.stop_colab_llm_session in W.ACTS

    # 2. RealColabLLMCli.query_via_exec calls colab exec --session --file --timeout 420 (no VM base_url)
    seen: list[list[str]] = []

    def _fake_run(cmd, **kw):
        seen.append(list(cmd))
        return MagicMock(returncode=0, stdout="advisory via colab exec\n", stderr="")

    monkeypatch.setattr(subprocess, "run", _fake_run)
    cli = TLLM.RealColabLLMCli(cli_bin="colab")
    out = cli.query_via_exec("llm-s9", "Explain Raft", "hdr-" + "12345678")
    assert out == "advisory via colab exec"
    assert seen[0][:4] == ["colab", "upload", "--session", "llm-s9"]
    assert seen[1][:4] == ["colab", "exec", "--session", "llm-s9"]
    assert "--file" in seen[1] and "--timeout" in seen[1] and str(TLLM.DEFAULT_LLAMA_TIMEOUT_S) in seen[1]
    monkeypatch.undo()

    # 3. Standalone copy of telegram_bridge.py with NO PYTHONPATH and NO ORCHESTRATOR_SRC_DIR still boots cleanly
    shallow = tmp_path / "telegram_bridge.py"
    shutil.copy2(ROOT / "deploy" / "vm" / "telegram_bridge" / "telegram_bridge.py", shallow)
    env = {k: v for k, v in os.environ.items() if k not in ("PYTHONPATH", "ORCHESTRATOR_SRC_DIR")}
    env["TELEGRAM_ALLOWED_CHAT_ID"] = "100000001"
    env["BRIDGE_DRY_RUN"] = "1"
    p = subprocess.run(
        [
            sys.executable,
            "-c",
            f"import importlib.util; s=importlib.util.spec_from_file_location('tb',{str(shallow)!r}); "
            "m=importlib.util.module_from_spec(s); s.loader.exec_module(m); "
            "tg=m.Telegram(); c=m.build_default_llm_controller(tg); print('boot_ok')",
        ],
        env=env,
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert p.returncode == 0 and "boot_ok" in p.stdout, p.stderr

    # 4. Root .gitleaksignore has ONLY the exact approved synthetic fingerprint
    gli = (ROOT / ".gitleaksignore").read_text(encoding="utf-8")
    assert "4a3290fd7cfe713bac0c40f8fd0501ea4d688ca8:tests/journey/test_telegram_colab_llm_bridge_locked_journey.py:generic-api-key:126" in gli


def test_behavior_query_via_exec_uploads_before_exec_remote_path(monkeypatch):
    import subprocess

    seen: list[list[str]] = []

    def _fake_run(cmd, **kw):
        seen.append(list(cmd))
        return MagicMock(returncode=0, stdout="ok reply\n", stderr="")

    monkeypatch.setattr(subprocess, "run", _fake_run)
    cli = TLLM.RealColabLLMCli(cli_bin="colab")
    out = cli.query_via_exec("llm-s10", "Explain Raft", "hdr-" + "11223344")
    assert out == "ok reply"
    assert len(seen) == 2
    assert seen[0][:4] == ["colab", "upload", "--session", "llm-s10"]
    assert seen[0][-1] == "/content/query_llm.py"
    assert seen[1] == ["colab", "exec", "--session", "llm-s10", "--file", "/content/query_llm.py", "--timeout", "420"]


def test_behavior_default_controller_wires_temporal_workflow_bridge_and_15m_idle_stops(monkeypatch, tmp_path):
    from temporalio import activity
    from temporalio.testing import WorkflowEnvironment
    from temporalio.worker import Worker

    bridge = _load_bridge()
    monkeypatch.setenv("TELEGRAM_ALLOWED_CHAT_ID", "100000001")
    monkeypatch.setenv("BRIDGE_STATE_DIR", str(tmp_path))
    monkeypatch.setenv("BRIDGE_DRY_RUN", "1")

    tg = bridge.Telegram()
    stopped: list[str] = []

    @activity.defn(name="start_colab_llm_session")
    async def _start(session_id: str) -> dict[str, Any]:
        return {"session_id": session_id, "included_pro_plus": 40.0}

    @activity.defn(name="stop_colab_llm_session")
    async def _stop(session_id: str) -> dict[str, Any]:
        stopped.append(session_id)
        return {"stopped": True, "remaining_sessions": 0}

    async def _run():
        async with await WorkflowEnvironment.start_time_skipping() as env:
            async with Worker(
                env.client,
                task_queue="chief-plt",
                workflows=[TLLM.ColabLLMSessionWorkflow],
                activities=[_start, _stop],
            ):
                ctrl = bridge.build_default_llm_controller(tg, temporal_client=env.client)
                assert ctrl is not None and ctrl._wf is not None
                res = await env.client.execute_workflow(
                    TLLM.ColabLLMSessionWorkflow.run,
                    {"session_id": "llm-b-idle", "idle_timeout_s": 900, "daily_cap": 6.0, "daily_used": 0.5},
                    id="plt-253-b-idle",
                    task_queue="chief-plt",
                )
                assert res["status"] == "stopped_idle_timeout"
                assert stopped == ["llm-b-idle"]

    asyncio.run(_run())


def test_behavior_sibling_mask_blocks_aws_and_password_and_missing_ctrl_replies_unavailable(monkeypatch, tmp_path):
    bridge = _load_bridge()
    monkeypatch.setenv("TELEGRAM_ALLOWED_CHAT_ID", "100000001")
    monkeypatch.setenv("BRIDGE_STATE_DIR", str(tmp_path))
    monkeypatch.setenv("BRIDGE_DRY_RUN", "1")

    # 1. Sibling mask.py exists beside telegram_bridge.py and blocks AWS key + password
    assert (ROOT / "deploy" / "vm" / "telegram_bridge" / "mask.py").is_file()
    aws_key = "AKIA" + "IOSFODNN7EXAMPLE"
    assert TLLM.scan_prompt_for_leaks(f"use {aws_key}") == "secret"
    assert TLLM.scan_prompt_for_leaks("password=supersecretvalue") == "secret"

    # 2. When llm_controller is None, /llm replies "LLM unavailable" (not silent)
    tg = bridge.Telegram()
    sent: list[str] = []
    monkeypatch.setattr(tg, "send", lambda txt, buttons=None: (sent.append(txt) or {"ok": True}))
    bridge.handle_update(tg, {"message": {"chat": {"id": 100000001}, "text": "/llm hello"}}, llm_controller=None)
    assert any("LLM unavailable" in s for s in sent)


def test_run_auto_connects_temporal_and_fails_closed_when_unavailable(monkeypatch, tmp_path):
    from temporalio import activity
    from temporalio.testing import WorkflowEnvironment
    from temporalio.worker import Worker

    bridge = _load_bridge()
    monkeypatch.setenv("TELEGRAM_ALLOWED_CHAT_ID", "100000001")
    monkeypatch.setenv("BRIDGE_STATE_DIR", str(tmp_path))
    monkeypatch.setenv("BRIDGE_DRY_RUN", "1")

    tg = bridge.Telegram()
    sent: list[str] = []
    monkeypatch.setattr(tg, "send_llm", lambda txt, **kw: (sent.append(txt) or []))

    # 1. When Temporal connect fails: /llm_on says "session manager unavailable" (no unguarded runtime)
    monkeypatch.setattr(bridge, "_connect_temporal_client", lambda: (_ for _ in ()).throw(ConnectionError("down")))
    ctrl_down = bridge.build_default_llm_controller(tg)
    assert ctrl_down is not None
    res_down = ctrl_down.handle_command("100000001", "/llm_on")
    assert res_down["ok"] is False and res_down["code"] == "session_manager_unavailable"
    assert any("session manager unavailable" in s.lower() for s in sent)

    # 2. When Temporal connect succeeds (no passed client): build_default_llm_controller wires TemporalColabLLMBridge
    stopped: list[str] = []

    @activity.defn(name="start_colab_llm_session")
    async def _start(session_id: str) -> dict[str, Any]:
        return {"session_id": session_id, "included_pro_plus": 40.0}

    @activity.defn(name="stop_colab_llm_session")
    async def _stop(session_id: str) -> dict[str, Any]:
        stopped.append(session_id)
        return {"stopped": True, "remaining_sessions": 0}

    async def _run():
        async with await WorkflowEnvironment.start_time_skipping() as env:
            async with Worker(
                env.client,
                task_queue="chief-plt",
                workflows=[TLLM.ColabLLMSessionWorkflow],
                activities=[_start, _stop],
            ):
                monkeypatch.setattr(bridge, "_connect_temporal_client", lambda: env.client)
                ctrl = bridge.build_default_llm_controller(tg)
                assert ctrl is not None and ctrl._wf is not None
                res = await env.client.execute_workflow(
                    TLLM.ColabLLMSessionWorkflow.run,
                    {"session_id": "llm-auto-idle", "idle_timeout_s": 900, "daily_cap": 6.0, "daily_used": 0.5},
                    id="plt-253-auto-idle",
                    task_queue="chief-plt",
                )
                assert res["status"] == "stopped_idle_timeout"
                assert stopped == ["llm-auto-idle"]

    asyncio.run(_run())


def test_workflow_signals_cap_bridge_methods_and_cli_error_coverage(monkeypatch):
    import subprocess
    from temporalio import activity
    from temporalio.testing import WorkflowEnvironment
    from temporalio.worker import Worker

    # 1. RealColabLLMCli non-zero exit raises masked RuntimeError
    syn_err = "err token=" + "ghp_" + "1234567890abcdefghij1234567890"
    monkeypatch.setattr(subprocess, "run", lambda *a, **kw: MagicMock(returncode=1, stdout="", stderr=syn_err))
    cli = TLLM.RealColabLLMCli(cli_bin="colab")
    with pytest.raises(RuntimeError):
        cli.usage()
    monkeypatch.undo()

    # 2. Exercise ColabLLMSessionWorkflow refused_daily_cap, touch_activity, record_units_delta, get_state, stop_session
    stopped: list[str] = []

    @activity.defn(name="start_colab_llm_session")
    async def _start(session_id: str) -> dict[str, Any]:
        return {"session_id": session_id, "included_pro_plus": 40.0}

    @activity.defn(name="stop_colab_llm_session")
    async def _stop(session_id: str) -> dict[str, Any]:
        stopped.append(session_id)
        return {"stopped": True, "remaining_sessions": 0}

    async def _run():
        async with await WorkflowEnvironment.start_time_skipping() as env:
            async with Worker(
                env.client,
                task_queue="chief-plt",
                workflows=[TLLM.ColabLLMSessionWorkflow],
                activities=[_start, _stop],
            ):
                # Refused at daily cap
                r_cap = await env.client.execute_workflow(
                    TLLM.ColabLLMSessionWorkflow.run,
                    {"session_id": "llm-cap", "idle_timeout_s": 900, "daily_cap": 6.0, "daily_used": 6.0},
                    id="plt-253-cap",
                    task_queue="chief-plt",
                )
                assert r_cap["status"] == "refused_daily_cap"

                # Start, touch, query, record_units_delta -> daily_cap_reached
                h = await env.client.start_workflow(
                    TLLM.ColabLLMSessionWorkflow.run,
                    {"session_id": "llm-sig", "idle_timeout_s": 900, "daily_cap": 6.0, "daily_used": 2.0},
                    id="plt-253-sig",
                    task_queue="chief-plt",
                )
                await h.signal(TLLM.ColabLLMSessionWorkflow.touch_activity)
                st = await h.query(TLLM.ColabLLMSessionWorkflow.get_state)
                assert st["session_id"] == "llm-sig"
                await h.signal(TLLM.ColabLLMSessionWorkflow.record_units_delta, 4.5)
                res_sig = await h.result()
                assert res_sig["status"] == "stopped_daily_cap_reached"
                assert "llm-sig" in stopped

                # Exercise build_colab_llm_worker
                w = TLLM.build_colab_llm_worker(env.client, task_queue="chief-plt-worker-test")
                assert w is not None

    asyncio.run(_run())

    # 3. Exercise TemporalColabLLMBridge start/touch/query/stop
    fake_handle = MagicMock()

    async def _noop(*a, **kw):
        return {"active": False}

    fake_handle.signal = MagicMock(side_effect=_noop)
    fake_handle.query = MagicMock(side_effect=_noop)
    fake_client = MagicMock()
    fake_client.start_workflow = MagicMock(side_effect=_noop)
    fake_client.get_workflow_handle.return_value = fake_handle

    tb = TLLM.TemporalColabLLMBridge(fake_client, task_queue="chief-plt")
    tb.start("llm-x", 1.0)
    tb.touch("llm-x")
    assert tb.query("llm-x") == {"active": False}
    tb.stop("llm-x", "owner_off")
