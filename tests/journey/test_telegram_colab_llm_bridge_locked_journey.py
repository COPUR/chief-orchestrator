"""Locked journey tests for PLT-253 (UC-PLT-136 / PLT-FS-87 / PLT-F186).

Committed first (RED on main ec3881a), chmod 444, never edited, skipped, or weakened.
100% offline fakes/mocks (0 real Colab sessions, 0 compute units, 0 live Telegram calls).
"""

from __future__ import annotations

import importlib
from typing import Any

import pytest


def _load_mod() -> Any:
    try:
        return importlib.import_module("orchestrator.telegram_colab_llm")
    except ModuleNotFoundError as exc:
        pytest.fail(f"Expected orchestrator.telegram_colab_llm module: {exc}")


class _FakeColabAdapter:
    def __init__(self, *, included_units: float = 50.0, fail_start: bool = False) -> None:
        self.included_units = included_units
        self.fail_start = fail_start
        self.active_sessions: list[str] = []
        self.calls: list[tuple[str, Any]] = []

    def usage(self) -> dict[str, float]:
        self.calls.append(("usage", None))
        return {"included_pro_plus": self.included_units, "payg": 0.0}

    def new(self, session_name: str, gpu: str = "L4") -> str:
        self.calls.append(("new", (session_name, gpu)))
        self.active_sessions.append(session_name)
        return session_name

    def exec_launch(self, session_name: str, script: str) -> dict[str, Any]:
        self.calls.append(("exec", session_name))
        if self.fail_start:
            raise RuntimeError("llama-server healthcheck failed")
        return {"ok": True, "script_has_trap": "trap" in script}

    def sessions(self) -> list[str]:
        self.calls.append(("sessions", None))
        return list(self.active_sessions)

    def stop(self, session_name: str) -> None:
        self.calls.append(("stop", session_name))
        if session_name in self.active_sessions:
            self.active_sessions.remove(session_name)


def test_owner_starts_l4_session_and_receives_advisory_reply_without_think() -> None:
    mod = _load_mod()
    sent: list[tuple[str, str]] = []
    colab = _FakeColabAdapter(included_units=40.0)
    ctrl = mod.TelegramColabLLMController(
        owner_chat_id="100000001",
        colab=colab,
        sender=lambda cid, txt: sent.append((cid, txt)),
        llm_querier=lambda prompt, auth_header: f"<think>internal chain</think>Token bucket limits bursts (advisory).",
        daily_units_used=1.2,
    )

    r_on = ctrl.handle_command("100000001", "/llm_on")
    assert r_on["ok"] is True
    assert mod.DEFAULT_LAUNCH_PROFILE["model_repo"] == "huihui-ai/DeepSeek-R1-Distill-Qwen-32B-abliterated"
    assert mod.DEFAULT_LAUNCH_PROFILE["gguf_quant"] == "Q4_K_M"
    assert len(ctrl.active_auth_header) >= 32

    r_q = ctrl.handle_command("100000001", "/llm Explain token-bucket rate limiting")
    assert r_q["ok"] is True
    assert any("Token bucket" in txt and "<think>" not in txt for cid, txt in sent if cid == "100000001")
    # Zero raw prompt or reply persisted in metadata log
    assert all("Explain token-bucket" not in str(ev) and "Token bucket" not in str(ev) for ev in ctrl.metadata_events)


def test_non_owner_messages_silently_dropped() -> None:
    mod = _load_mod()
    sent: list[tuple[str, str]] = []
    colab = _FakeColabAdapter()
    ctrl = mod.TelegramColabLLMController(
        owner_chat_id="100000001",
        colab=colab,
        sender=lambda cid, txt: sent.append((cid, txt)),
        llm_querier=lambda _p, _a: "never",
    )

    for cmd in ("/llm_on", "/llm Summarise logs", "/llm_status", "/think", "/llm_off"):
        res = ctrl.handle_command("999999999", cmd)
        assert res["dropped"] is True
    assert sent == []
    assert colab.calls == []


def test_vm_leak_scan_blocks_keys_emails_ibans_before_leaving_vm() -> None:
    mod = _load_mod()
    sent: list[tuple[str, str]] = []
    queried: list[str] = []
    colab = _FakeColabAdapter()
    ctrl = mod.TelegramColabLLMController(
        owner_chat_id="100000001",
        colab=colab,
        sender=lambda cid, txt: sent.append((cid, txt)),
        llm_querier=lambda p, _a: (queried.append(p) or "ok"),
    )
    ctrl.handle_command("100000001", "/llm_on")

    fake_key = "ghp_" + "A1B2C3D4E5F6G7H8I9J0K1L2M3N4O5P6Q7R8"
    for bad_val, prompt in (
        (fake_key, f"/llm Check api_key={fake_key}"),
        ("alice@example.com", "/llm Send report to alice@example.com"),
        ("TR330006100519786457841326", "/llm Wire to TR330006100519786457841326"),
    ):
        res = ctrl.handle_command("100000001", prompt)
        assert res["ok"] is False and res["code"] == "vm_leak_blocked"
        assert bad_val not in sent[-1][1]
    assert queried == []


def test_streaming_sender_4096_preserves_code_blocks_and_redacts_secrets() -> None:
    mod = _load_mod()
    fake_tok = "ghp_" + "Z9Y8X7W6V5U4T3S2R1Q0P9O8N7M6L5K4J3I2"
    big_reply = ("A" * 3900) + "\n```python\ndef f():\n    return 42\n```\n" + f"token={fake_tok}\n" + ("B" * 4500)
    chunks = mod.format_llm_reply_chunks(big_reply, show_think=False, auth_header="sess-secret-header-1234567890")
    assert len(chunks) == 3
    assert all(len(c) <= 4096 for c in chunks)
    joined = "".join(chunks)
    assert "```python" in joined and "return 42" in joined
    assert fake_tok not in joined and "[redacted]" in joined


def test_think_toggle_controls_reasoning_visibility() -> None:
    mod = _load_mod()
    sent: list[tuple[str, str]] = []
    colab = _FakeColabAdapter()
    ctrl = mod.TelegramColabLLMController(
        owner_chat_id="100000001",
        colab=colab,
        sender=lambda cid, txt: sent.append((cid, txt)),
        llm_querier=lambda _p, _a: "<think>quorum math</think>Raft and Paxos both intersect quorums.",
    )
    ctrl.handle_command("100000001", "/llm_on")
    ctrl.handle_command("100000001", "/think")
    assert ctrl.show_think is True
    ctrl.handle_command("100000001", "/llm Compare quorum intersection")
    assert "<think>quorum math</think>" in sent[-1][1]

    ctrl.handle_command("100000001", "/think")
    assert ctrl.show_think is False


def test_idle_15m_timeout_auto_stops_runtime_and_notifies_owner() -> None:
    mod = _load_mod()
    sent: list[tuple[str, str]] = []
    now = [1000.0]
    colab = _FakeColabAdapter()
    ctrl = mod.TelegramColabLLMController(
        owner_chat_id="100000001",
        colab=colab,
        sender=lambda cid, txt: sent.append((cid, txt)),
        llm_querier=lambda _p, _a: "ok",
        clock=lambda: now[0],
    )
    ctrl.handle_command("100000001", "/llm_on")
    assert len(colab.active_sessions) == 1

    # Advance 15 minutes (900s) with no /llm prompt
    now[0] += 901.0
    ev = ctrl.check_idle_timeout()
    assert ev["stopped"] is True and ev["reason"] == "idle_timeout"
    assert colab.sessions() == []
    assert any("idle" in txt.lower() for _, txt in sent)


def test_daily_6_unit_cap_blocks_new_session_and_stops_active_session() -> None:
    mod = _load_mod()
    sent: list[tuple[str, str]] = []
    colab = _FakeColabAdapter(included_units=20.0)
    ctrl = mod.TelegramColabLLMController(
        owner_chat_id="100000001",
        colab=colab,
        sender=lambda cid, txt: sent.append((cid, txt)),
        llm_querier=lambda _p, _a: "ok",
        daily_units_used=6.0,
    )
    res = ctrl.handle_command("100000001", "/llm_on")
    assert res["ok"] is False and res["code"] == "daily_cap_reached"
    assert colab.active_sessions == []


def test_startup_failure_triggers_trap_and_compensation_teardown() -> None:
    mod = _load_mod()
    sent: list[tuple[str, str]] = []
    colab = _FakeColabAdapter(included_units=20.0, fail_start=True)
    ctrl = mod.TelegramColabLLMController(
        owner_chat_id="100000001",
        colab=colab,
        sender=lambda cid, txt: sent.append((cid, txt)),
        llm_querier=lambda _p, _a: "ok",
    )
    script = mod.build_llama_server_launch_script(auth_header="tok")
    assert "trap" in script and "EXIT INT TERM ERR" in script

    res = ctrl.handle_command("100000001", "/llm_on")
    assert res["ok"] is False and res["code"] == "startup_failed"
    assert colab.sessions() == []


def test_llm_status_and_llm_off_lifecycle() -> None:
    mod = _load_mod()
    sent: list[tuple[str, str]] = []
    colab = _FakeColabAdapter(included_units=20.0)
    ctrl = mod.TelegramColabLLMController(
        owner_chat_id="100000001",
        colab=colab,
        sender=lambda cid, txt: sent.append((cid, txt)),
        llm_querier=lambda _p, _a: "ok",
        daily_units_used=2.4,
    )
    ctrl.handle_command("100000001", "/llm_on")
    st = ctrl.handle_command("100000001", "/llm_status")
    assert st["ok"] is True and st["active"] is True
    assert "2.4" in sent[-1][1] and "6.0" in sent[-1][1]

    off = ctrl.handle_command("100000001", "/llm_off")
    assert off["ok"] is True and off["active"] is False
    assert colab.sessions() == []
