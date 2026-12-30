"""RED-first TDD unit & restart tests for PLT-741 (UC-PLT-741 / PLT-FS-741 / PLT-F-741):
Telegram-to-Colab LLM bridge auto-wake, durable 0600 FIFO queue, Drive cache, L4 503 backoff,
intermediate progress notifications (wake/load/inference), daily 6-unit cap, leak scan, and idle stop.
100% offline fakes/mocks (0 Colab units, 0 live Telegram calls).
"""

from __future__ import annotations

import importlib.util
import json
import os
import pathlib
import stat
from typing import Any

import pytest

from orchestrator import telegram_colab_llm as TLLM

ROOT = pathlib.Path(__file__).resolve().parents[2]
FEATURE = ROOT / "features" / "telegram_colab_llm_autowake_and_progress.feature"
BRIDGE_DIR = ROOT / "deploy" / "vm" / "telegram_bridge"
BRIDGE_PY = BRIDGE_DIR / "telegram_bridge.py"


def _load_bridge():
    spec = importlib.util.spec_from_file_location("telegram_bridge_plt741", BRIDGE_PY)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class _FakeColab:
    def __init__(
        self,
        *,
        included_units: float = 40.0,
        new_503_count: int = 0,
        new_always_503: bool = False,
        health_503_count: int = 0,
        health_always_503: bool = False,
    ) -> None:
        self.included_units = included_units
        self.new_503_count = new_503_count
        self.new_always_503 = new_always_503
        self.health_503_count = health_503_count
        self.health_always_503 = health_always_503
        self.new_attempts = 0
        self.health_attempts = 0
        self.active_sessions: list[str] = []
        self.launched_scripts: list[str] = []
        self.calls: list[tuple[str, Any]] = []

    def usage(self) -> dict[str, float]:
        self.calls.append(("usage", None))
        return {"included_pro_plus": self.included_units, "payg": 0.0}

    def new(self, session_name: str, gpu: str = "L4") -> str:
        self.new_attempts += 1
        self.calls.append(("new", (session_name, gpu)))
        if self.new_always_503 or self.new_attempts <= self.new_503_count:
            raise RuntimeError("HTTP 503 Service Unavailable: no L4 capacity")
        self.active_sessions.append(session_name)
        return session_name

    def exec_launch(self, session_name: str, script: str) -> dict[str, Any]:
        self.calls.append(("exec_launch", session_name))
        self.launched_scripts.append(script)
        return {"ok": True}

    def check_health(self, session_name: str, auth_header: str) -> bool:
        self.health_attempts += 1
        self.calls.append(("health", session_name))
        if self.health_always_503 or self.health_attempts <= self.health_503_count:
            raise RuntimeError("HTTP 503 health unavailable")
        return True

    def sessions(self) -> list[str]:
        self.calls.append(("sessions", None))
        return list(self.active_sessions)

    def stop(self, session_name: str) -> None:
        self.calls.append(("stop", session_name))
        if session_name in self.active_sessions:
            self.active_sessions.remove(session_name)


def test_feature_plt_741_parses_all_three_scenarios_with_traceability():
    assert FEATURE.is_file()
    text = FEATURE.read_text(encoding="utf-8")
    for tag in ("@PLT-741", "@UC-PLT-741", "@PLT-FS-741", "@PLT-F-741"):
        assert tag in text
    scenarios = [ln.strip() for ln in text.splitlines() if ln.strip().startswith("Scenario:")]
    assert scenarios == [
        "Scenario: Auto-wake on owner message when runtime is off",
        "Scenario: Handle L4 503 exhaustion without losing queue",
        "Scenario: Enforce daily compute cap and pre-egress leak scan",
    ]


def test_durable_prompt_queue_is_0600_fifo_survives_restart_and_purges_delivered(tmp_path):
    qpath = tmp_path / "llm_queue.json"
    q1 = TLLM.DurablePromptQueue(qpath)
    q1.enqueue("first prompt", ts=100.0)
    q1.enqueue("second prompt", ts=101.0)
    assert len(q1) == 2
    assert qpath.is_file()
    assert stat.S_IMODE(qpath.stat().st_mode) == 0o600

    # Simulate bridge restart: reload from disk in exact FIFO order
    q2 = TLLM.DurablePromptQueue(qpath)
    assert [item["prompt"] for item in q2.peek_all()] == ["first prompt", "second prompt"]
    popped = q2.pop_head()
    assert popped is not None and popped["prompt"] == "first prompt"
    assert stat.S_IMODE(qpath.stat().st_mode) == 0o600
    assert "first prompt" not in qpath.read_text(encoding="utf-8")

    popped2 = q2.pop_head()
    assert popped2 is not None and popped2["prompt"] == "second prompt"
    assert len(q2) == 0
    assert "second prompt" not in qpath.read_text(encoding="utf-8")
    assert q2.pop_head() is None


def test_scenario_1_autowake_plain_and_llm_progress_notifications_fifo_drain_and_drive_cache(tmp_path):
    qpath = tmp_path / "llm_queue.json"
    queue = TLLM.DurablePromptQueue(qpath)
    # Pre-queue one prompt before wake so FIFO order across multiple queued items is verified
    queue.enqueue("earlier queued question", ts=990.0)

    sent: list[tuple[str, str]] = []
    queried: list[str] = []
    now = [1000.0]

    def fake_sleep(secs: float) -> None:
        now[0] += secs

    colab = _FakeColab(included_units=30.0, new_503_count=1, health_503_count=1)
    ctrl = TLLM.TelegramColabLLMController(
        owner_chat_id="100000001",
        colab=colab,
        sender=lambda cid, txt: sent.append((cid, txt)),
        llm_querier=lambda p, _a: (queried.append(p) or f"reply:{p}"),
        daily_units_used=1.0,
        clock=lambda: now[0],
        prompt_queue=queue,
        health_checker=colab.check_health,
        sleep_fn=fake_sleep,
    )

    # Plain owner message when runtime is off triggers auto-wake, ETA, progress updates, and FIFO drain
    res = ctrl.handle_command("100000001", "second plain owner question")
    assert res["ok"] is True
    assert res["served"] == 2
    assert queried == ["earlier queued question", "second plain owner question"]
    assert len(queue) == 0, "delivered prompts must be purged from queue"
    assert stat.S_IMODE(qpath.stat().st_mode) == 0o600

    msgs = [txt for cid, txt in sent if cid == "100000001"]
    assert any("Model uyanıyor, ~5 dk" in m for m in msgs), msgs
    assert any("[wake]" in m.lower() for m in msgs), msgs
    assert any("[load]" in m.lower() for m in msgs), msgs
    assert any("[inference]" in m.lower() for m in msgs), msgs
    assert any("reply:earlier queued question" in m for m in msgs)
    assert any("reply:second plain owner question" in m for m in msgs)

    # Zero raw prompt or reply text in metadata_events
    meta_blob = json.dumps(ctrl.metadata_events)
    assert "earlier queued question" not in meta_blob
    assert "second plain owner question" not in meta_blob
    assert "reply:" not in meta_blob

    # Drive cache for llama.cpp + GGUF with huggingface-cli download fallback in launch script
    assert len(colab.launched_scripts) == 1
    script = colab.launched_scripts[0]
    assert "drive" in script.lower() and "llama-server" in script
    assert "huggingface-cli download" in script

    # After 15-minute idle timeout, next /llm command auto-wakes again with updated cold-start ETA
    now[0] += 905.0
    sent.clear()
    queried.clear()
    res2 = ctrl.handle_command("100000001", "/llm third after idle")
    assert res2["ok"] is True
    assert res2["served"] == 1
    assert queried == ["third after idle"]
    assert any("Model uyanıyor, ~" in txt for _, txt in sent)


def test_scenario_2_l4_503_exhaustion_15m_notifies_owner_and_retains_queue_across_restart(tmp_path):
    qpath = tmp_path / "llm_queue.json"
    queue = TLLM.DurablePromptQueue(qpath)
    sent: list[tuple[str, str]] = []
    now = [2000.0]
    sleeps: list[float] = []

    def fake_sleep(secs: float) -> None:
        sleeps.append(secs)
        now[0] += secs

    colab = _FakeColab(included_units=25.0, new_always_503=True)
    ctrl = TLLM.TelegramColabLLMController(
        owner_chat_id="100000001",
        colab=colab,
        sender=lambda cid, txt: sent.append((cid, txt)),
        llm_querier=lambda p, _a: f"reply:{p}",
        clock=lambda: now[0],
        prompt_queue=queue,
        health_checker=colab.check_health,
        sleep_fn=fake_sleep,
    )

    res = ctrl.handle_command("100000001", "keep this prompt safe during 503 outage")
    assert res["ok"] is False
    assert res["code"] == "l4_503_exhausted"
    assert res["queued"] is True
    assert sum(sleeps) >= 900.0 or (now[0] - 2000.0) >= 900.0
    assert any("503" in txt and ("kuyruk" in txt.lower() or "queue" in txt.lower()) for _, txt in sent)

    # Queue survives bridge restart intact and drains once L4 recovers
    reloaded = TLLM.DurablePromptQueue(qpath)
    assert [it["prompt"] for it in reloaded.peek_all()] == ["keep this prompt safe during 503 outage"]

    colab_ok = _FakeColab(included_units=25.0)
    served_prompts: list[str] = []
    ctrl2 = TLLM.TelegramColabLLMController(
        owner_chat_id="100000001",
        colab=colab_ok,
        sender=lambda cid, txt: sent.append((cid, txt)),
        llm_querier=lambda p, _a: (served_prompts.append(p) or f"recovered:{p}"),
        clock=lambda: now[0],
        prompt_queue=reloaded,
        health_checker=colab_ok.check_health,
        sleep_fn=fake_sleep,
    )
    resumed = ctrl2.resume_pending_queue()
    assert resumed["ok"] is True and resumed["served"] == 1
    assert served_prompts == ["keep this prompt safe during 503 outage"]
    assert len(reloaded) == 0


def test_scenario_3_daily_cap_pre_egress_leak_scan_and_owner_allowlist(tmp_path):
    qpath = tmp_path / "llm_queue.json"
    queue = TLLM.DurablePromptQueue(qpath)
    sent: list[tuple[str, str]] = []
    queried: list[str] = []

    colab = _FakeColab(included_units=20.0)
    ctrl = TLLM.TelegramColabLLMController(
        owner_chat_id="100000001",
        colab=colab,
        sender=lambda cid, txt: sent.append((cid, txt)),
        llm_querier=lambda p, _a: (queried.append(p) or "never"),
        daily_units_used=6.0,
        prompt_queue=queue,
        health_checker=colab.check_health,
        sleep_fn=lambda _s: None,
    )

    # 1. Non-owner silently dropped (no reply, no queue mutation, no Colab call)
    drop = ctrl.handle_command("999999999", "unauthorized plain prompt")
    assert drop["dropped"] is True
    assert len(queue) == 0 and sent == [] and colab.calls == []

    # 2. Pre-egress leak scan blocks secret/email/IBAN before queuing and never echoes sensitive data
    syn_secret = "ghp_" + ("x" * 28)
    syn_email = "role.owner" + "@example.invalid"
    for bad_val, bad_prompt in (
        (syn_secret, f"check token={syn_secret}"),
        (syn_email, f"mail to {syn_email}"),
        ("TR330006100519786457841326", "transfer TR330006100519786457841326"),
    ):
        r_blk = ctrl.handle_command("100000001", bad_prompt)
        assert r_blk["ok"] is False and r_blk["code"] == "vm_leak_blocked"
        assert bad_val not in sent[-1][1]
    assert len(queue) == 0

    # 3. Valid prompt when daily cap (6.0 units) reached: refuses execution, starts 0 sessions, retains queued item
    r_cap = ctrl.handle_command("100000001", "valid prompt held at daily cap")
    assert r_cap["ok"] is False and r_cap["code"] == "daily_cap_reached"
    assert r_cap["queued"] is True
    assert colab.active_sessions == []
    assert queried == []
    assert [it["prompt"] for it in queue.peek_all()] == ["valid prompt held at daily cap"]


def test_bridge_routes_plain_owner_text_wires_queue_and_copies_stay_identical(tmp_path, monkeypatch):
    bridge = _load_bridge()
    monkeypatch.setenv("TELEGRAM_ALLOWED_CHAT_ID", "100000001")
    monkeypatch.setenv("BRIDGE_STATE_DIR", str(tmp_path))
    monkeypatch.setenv("BRIDGE_DRY_RUN", "1")

    seen: list[tuple[str, str]] = []

    class _FakeCtrl:
        def handle_command(self, cid: str, text: str) -> dict[str, Any]:
            seen.append((cid, text))
            return {"ok": True}

    tg = bridge.Telegram()
    bridge.handle_update(tg, {"message": {"chat": {"id": 999999}, "text": "intruder text"}}, llm_controller=_FakeCtrl())
    assert seen == []
    bridge.handle_update(tg, {"message": {"chat": {"id": 100000001}, "text": "plain owner question"}}, llm_controller=_FakeCtrl())
    assert seen == [("100000001", "plain owner question")]

    ctrl = bridge.build_default_llm_controller(tg)
    assert ctrl is not None and ctrl.prompt_queue is not None
    assert (ROOT / "src" / "orchestrator" / "telegram_colab_llm.py").read_bytes() == (
        BRIDGE_DIR / "telegram_colab_llm.py"
    ).read_bytes()
