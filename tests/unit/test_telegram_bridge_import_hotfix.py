"""TDD unit & import-smoke tests for PLT-261 (UC-PLT-136 / PLT-FS-87 / PLT-F186)."""

from __future__ import annotations

import importlib.util
import os
import pathlib
import subprocess
import sys

import pytest

from orchestrator import telegram_colab_llm as M

ROOT = pathlib.Path(__file__).resolve().parents[2]
BRIDGE_DIR = ROOT / "deploy" / "vm" / "telegram_bridge"
BRIDGE_PY = BRIDGE_DIR / "telegram_bridge.py"


def _load_bridge():
    spec = importlib.util.spec_from_file_location("telegram_bridge_hotfix_mod", BRIDGE_PY)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_import_smoke_send_llm_without_orchestrator_package(tmp_path):
    """Deployed bridge must resolve format_llm_reply_chunks from sibling file without orchestrator on sys.path."""
    code = (
        "import os, sys\n"
        f"sys.path = [p for p in sys.path if 'src' not in p]\n"
        f"sys.path.insert(0, {str(BRIDGE_DIR)!r})\n"
        "import telegram_bridge as tb\n"
        "tg = tb.Telegram()\n"
        "res = tg.send_llm('hello owner')\n"
        "assert res and res[0]['ok'] is True\n"
    )
    env = dict(
        os.environ,
        PYTHONPATH="",
        BRIDGE_DRY_RUN="1",
        TELEGRAM_BOT_TOKEN="000000:dry-run",
        TELEGRAM_ALLOWED_CHAT_ID="424242",
        BRIDGE_STATE_DIR=str(tmp_path / "state"),
    )
    proc = subprocess.run(
        [sys.executable, "-I", "-c", code],
        cwd=str(BRIDGE_DIR),
        env=env,
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert proc.returncode == 0, f"import smoke failed:\nstdout={proc.stdout}\nstderr={proc.stderr}"


def test_send_llm_fallback_when_module_unloadable_and_owner_error_handling(tmp_path, monkeypatch):
    tb = _load_bridge()
    monkeypatch.setenv("BRIDGE_DRY_RUN", "1")
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "000000:dry-run")
    monkeypatch.setenv("TELEGRAM_ALLOWED_CHAT_ID", "424242")
    monkeypatch.setenv("BRIDGE_STATE_DIR", str(tmp_path / "state"))

    sent: list[str] = []
    tg = tb.Telegram()
    monkeypatch.setattr(tg, "call", lambda method, params, **kw: (sent.append(params.get("text", "")) or {"ok": True}))

    # 1. When _load_llm_module returns None, send_llm falls back to sanitized chunks without crashing
    monkeypatch.setattr(tb, "_load_llm_module", lambda: None)
    out = tg.send_llm("fallback reply text")
    assert out and "fallback reply text" in sent[-1]

    # 2. Exception during owner update sends one short masked error (no path/trace/secret)
    sent.clear()

    class _BoomCtrl:
        def handle_command(self, chat_id, text):
            raise RuntimeError("boom at /home/secret/path")

    tb.handle_update(tg, {"message": {"chat": {"id": 424242}, "text": "/llm hi"}}, llm_controller=_BoomCtrl())
    assert len(sent) == 1
    assert "/home/secret" not in sent[0]
    assert "Traceback" not in sent[0]

    # 3. Non-owner update gets nothing
    sent.clear()
    tb.handle_update(tg, {"message": {"chat": {"id": 999999}, "text": "/llm hi"}}, llm_controller=_BoomCtrl())
    assert sent == []


def test_llm_on_and_llm_status_guard_colab_cli_runtime_error_and_copies_identical():
    sent: list[tuple[str, str]] = []

    class _FailColab:
        def usage(self):
            raise RuntimeError("colab usage failed: HTTP 503")

        def new(self, sid, gpu="L4"):
            raise RuntimeError("colab new failed: HTTP 503")

    ctrl = M.TelegramColabLLMController(
        owner_chat_id="424242",
        colab=_FailColab(),
        sender=lambda cid, txt: sent.append((cid, txt)),
        llm_querier=lambda p, a: "ok",
    )

    r_on = ctrl.handle_command("424242", "/llm_on")
    assert r_on["ok"] is False
    assert any("LLM startup failed" in msg for _, msg in sent)

    sent.clear()
    r_st = ctrl.handle_command("424242", "/llm_status")
    assert r_st["ok"] is False
    assert len(sent) == 1

    assert (ROOT / "src" / "orchestrator" / "telegram_colab_llm.py").read_bytes() == (
        BRIDGE_DIR / "telegram_colab_llm.py"
    ).read_bytes()
