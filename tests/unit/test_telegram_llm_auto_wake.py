"""TDD unit tests for PLT-258 (UC-PLT-140 / PLT-FS-91 / PLT-F190): auto-wake, durable queue, L4 503, Drive cache."""

from __future__ import annotations

import pathlib
import stat
from typing import Any

import pytest

from orchestrator import telegram_colab_llm as M

ROOT = pathlib.Path(__file__).resolve().parents[2]
OWNER_ID = 424242


class _FakeColab:
    def __init__(self, *, units: float = 50.0, fail_new_503: int = 0):
        self.units = units
        self.fail_new_503 = fail_new_503
        self.new_calls = 0
        self.stop_calls: list[str] = []
        self.sessions_list: list[str] = []

    def usage(self) -> float:
        return self.units

    def new(self, session: str, gpu: str = "L4") -> str:
        self.new_calls += 1
        if self.fail_new_503 > 0:
            self.fail_new_503 -= 1
            raise RuntimeError("HTTP 503 Service Unavailable: L4 allocation failed")
        self.sessions_list.append(session)
        return session

    def upload(self, session: str, local_path: str, remote_path: str) -> str:
        return "ok"

    def exec_script(self, session: str, script: str, timeout: int = 120) -> str:
        return "ok"

    def stop(self, session: str) -> None:
        self.stop_calls.append(session)
        self.sessions_list = [s for s in self.sessions_list if s != session]

    def sessions(self) -> list[str]:
        return list(self.sessions_list)


def test_durable_queue_atomic_0600_reload_fifo_and_purge(tmp_path):
    q_path = tmp_path / "llm_queue.json"
    q1 = M.DurablePromptQueue(q_path)
    e1 = q1.enqueue("first prompt")
    e2 = q1.enqueue("second prompt")
    assert e1["seq"] < e2["seq"]
    assert stat.S_IMODE(q_path.stat().st_mode) == 0o600

    # Reload after simulated bridge restart
    q2 = M.DurablePromptQueue(q_path)
    pending = q2.pending()
    assert [p["prompt"] for p in pending] == ["first prompt", "second prompt"]

    # Purge after delivery removes prompt text
    q2.mark_delivered(e1["seq"])
    raw = q_path.read_text(encoding="utf-8")
    assert "first prompt" not in raw
    assert [p["prompt"] for p in q2.pending()] == ["second prompt"]


def test_plain_message_and_llm_auto_wake_reply_estimate_and_fifo_drain(tmp_path):
    sent: list[tuple[int, str]] = []
    served: list[str] = []
    colab = _FakeColab()
    q_path = tmp_path / "q.json"
    now_t = [1000.0]

    ctrl = M.TelegramColabLLMController(
        owner_chat_id=OWNER_ID,
        colab=colab,
        sender=lambda cid, txt: sent.append((cid, txt)),
        llm_querier=lambda prompt, auth: (served.append(prompt) or f"ans:{prompt}"),
        clock=lambda: now_t[0],
        prompt_queue=M.DurablePromptQueue(q_path),
    )

    # Plain owner text while off triggers auto-wake with default ~5 dk
    assert ctrl.handle_command(OWNER_ID, "hello plain")["ok"] is True
    assert any("Model uyanıyor, ~5 dk" in m for _, m in sent)
    assert served == ["hello plain"]
    assert any("ans:hello plain" in m for _, m in sent)
    assert colab.new_calls == 1
    assert M.DurablePromptQueue(q_path).pending() == []

    # After 15m idle shutdown, /llm <prompt> wakes again instead of failing
    now_t[0] += M.IDLE_TIMEOUT_S + 10.0
    assert ctrl.check_idle_timeout()["stopped"] is True
    sent.clear()
    served.clear()
    assert ctrl.handle_command(OWNER_ID, "/llm second question")["ok"] is True
    assert not any("No active LLM session" in m for _, m in sent)
    assert any("Model uyanıyor, ~1 dk" in m for _, m in sent)
    assert served == ["second question"]
    assert colab.new_calls == 2


def test_l4_503_backoff_15m_notifies_and_keeps_queue_for_auto_wake_and_llm_on(tmp_path):
    sent: list[tuple[int, str]] = []
    colab = _FakeColab(fail_new_503=100)
    q_path = tmp_path / "q.json"
    now_t = [0.0]
    sleeps: list[float] = []

    def _fake_sleep(sec: float) -> None:
        sleeps.append(sec)
        now_t[0] += sec

    ctrl = M.TelegramColabLLMController(
        owner_chat_id=OWNER_ID,
        colab=colab,
        sender=lambda cid, txt: sent.append((cid, txt)),
        clock=lambda: now_t[0],
        sleep_fn=_fake_sleep,
        prompt_queue=M.DurablePromptQueue(q_path),
    )

    # Auto-wake hits 503 for 15m -> notifies owner once and keeps queue intact
    ctrl.handle_command(OWNER_ID, "queued during 503")
    assert sum(sleeps) >= M.L4_503_MAX_WAIT_S
    assert any("503" in m or "uygun değil" in m.lower() or "unavailable" in m.lower() for _, m in sent)
    assert [p["prompt"] for p in M.DurablePromptQueue(q_path).pending()] == ["queued during 503"]

    # /llm_on also handles 503 with backoff and replies (never silent)
    sent.clear()
    sleeps.clear()
    ctrl.handle_command(OWNER_ID, "/llm_on")
    assert sum(sleeps) >= M.L4_503_MAX_WAIT_S
    assert len(sent) >= 1


def test_daily_cap_non_owner_and_pre_queue_leak_scan_guards(tmp_path):
    sent: list[tuple[int, str]] = []
    colab = _FakeColab()
    q_path = tmp_path / "q.json"

    # Non-owner silently ignored
    ctrl = M.TelegramColabLLMController(
        owner_chat_id=OWNER_ID,
        colab=colab,
        sender=lambda cid, txt: sent.append((cid, txt)),
        prompt_queue=M.DurablePromptQueue(q_path),
    )
    assert ctrl.handle_command(999999, "plain from stranger")["dropped"] is True
    assert sent == [] and colab.new_calls == 0 and M.DurablePromptQueue(q_path).pending() == []

    # Leak scan blocks email before queueing and never echoes it
    ctrl.handle_command(OWNER_ID, "contact secret@example.com now")
    assert any("email" in m.lower() for _, m in sent)
    assert all("secret@example.com" not in m for _, m in sent)
    assert M.DurablePromptQueue(q_path).pending() == [] and colab.new_calls == 0

    # Daily cap of 6 units refuses wake and keeps queue
    sent.clear()
    ctrl_cap = M.TelegramColabLLMController(
        owner_chat_id=OWNER_ID,
        colab=colab,
        sender=lambda cid, txt: sent.append((cid, txt)),
        daily_units_used=6.0,
        prompt_queue=M.DurablePromptQueue(q_path),
    )
    ctrl_cap.handle_command(OWNER_ID, "prompt under cap")
    assert any("cap" in m.lower() for _, m in sent)
    assert colab.new_calls == 0
    assert [p["prompt"] for p in M.DurablePromptQueue(q_path).pending()] == ["prompt under cap"]


def test_drive_cache_in_launch_script_and_identical_copies():
    script = M.build_llama_server_launch_script(auth_header="tok-123")
    assert "/content/drive/MyDrive" in script
    assert "huggingface-cli download" in script

    src_copy = (ROOT / "src" / "orchestrator" / "telegram_colab_llm.py").read_bytes()
    vm_copy = (ROOT / "deploy" / "vm" / "telegram_bridge" / "telegram_colab_llm.py").read_bytes()
    assert src_copy == vm_copy, "src and deploy/vm copies of telegram_colab_llm.py must be byte-identical"
