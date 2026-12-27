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


def test_telegram_bridge_send_llm_auth_redaction_outbox_approvals_status_and_callbacks(tmp_path, monkeypatch):
    tb = _load_bridge()
    monkeypatch.setenv("BRIDGE_DRY_RUN", "1")
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "000000:dry-run")
    monkeypatch.setenv("TELEGRAM_ALLOWED_CHAT_ID", "424242")
    monkeypatch.setenv("BRIDGE_STATE_DIR", str(tmp_path / "state"))
    status_dir = tmp_path / "status_dir"
    status_dir.mkdir()
    (status_dir / "plt.txt").write_text("plt: idle\n", encoding="utf-8")
    monkeypatch.setenv("AGENT_STATUS_DIR", str(status_dir))

    sent: list[dict] = []
    tg = tb.Telegram()
    monkeypatch.setattr(tg, "call", lambda method, params, **kw: (sent.append({"method": method, "params": params}) or {"ok": True}))

    # Fallback send_llm redacts auth_header when _load_llm_module returns None
    monkeypatch.setattr(tb, "_load_llm_module", lambda: None)
    auth_val = "hdr_" + "z" * 16
    tg.send_llm(f"reply with {auth_val} inside", auth_header=auth_val)
    assert auth_val not in sent[-1]["params"]["text"]
    assert "[redacted]" in sent[-1]["params"]["text"]

    # notify + flush_outbox
    tb.notify("hello outbox")
    tb.flush_outbox(tg)
    assert any("hello outbox" in s["params"].get("text", "") for s in sent)

    # request_approval + post_pending_approvals + callback_query (ok, not pending, invalid, non-owner) + read_decision
    tb.request_approval("req-1", "Approve deploy?", "PLT")
    tb.post_pending_approvals(tg)
    assert tb.read_decision("req-1") is None
    tb.handle_update(
        tg,
        {"callback_query": {"id": "cb1", "data": "ok:req-1", "from": {"id": 424242}, "message": {"chat": {"id": 424242}}}},
    )
    dec = tb.read_decision("req-1")
    assert dec is not None and dec["decision"] == "approved"
    # Second click -> no longer pending
    tb.handle_update(
        tg,
        {"callback_query": {"id": "cb2", "data": "no:req-1", "from": {"id": 424242}, "message": {"chat": {"id": 424242}}}},
    )
    # Invalid callback data & non-owner callback ignored
    tb.handle_update(
        tg,
        {"callback_query": {"id": "cb3", "data": "bad!!", "from": {"id": 424242}, "message": {"chat": {"id": 424242}}}},
    )
    tb.handle_update(
        tg,
        {"callback_query": {"id": "cb4", "data": "ok:req-1", "from": {"id": 999}, "message": {"chat": {"id": 999}}}},
    )

    # expire_approvals
    tb.request_approval("req-exp", "Expire me", "PLT")
    tb.post_pending_approvals(tg)
    tb.expire_approvals(now=9999999999.0)
    assert tb.read_decision("req-exp")["decision"] == "expired"

    # /status, /start, /help, and status_text
    st = tb.status_text()
    assert "Agent host status" in st
    tb.handle_update(tg, {"message": {"chat": {"id": 424242}, "text": "/status"}})
    tb.handle_update(tg, {"message": {"chat": {"id": 424242}, "text": "/help"}})
    assert any("Commands:" in s["params"].get("text", "") for s in sent)


def test_telegram_bridge_run_loop_and_cli_main_subcommands(tmp_path, monkeypatch):
    tb = _load_bridge()
    monkeypatch.setenv("BRIDGE_DRY_RUN", "1")
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "000000:dry-run")
    monkeypatch.setenv("TELEGRAM_ALLOWED_CHAT_ID", "424242")
    monkeypatch.setenv("BRIDGE_STATE_DIR", str(tmp_path / "state"))

    # CLI subcommands: notify, request, decision (pending=3, decided=0), status, run (dry-run)
    assert tb.main(["notify", "cli ping"]) == 0
    assert tb.main(["request", "--id", "cli-1", "--text", "ok?", "--family", "PLT"]) == 0
    assert tb.main(["decision", "cli-1"]) == 3
    assert tb.main(["status"]) == 0
    assert tb.main(["run"]) == 0

    # Non-dry-run Telegram.call error path (mocked urlopen)
    monkeypatch.setenv("BRIDGE_DRY_RUN", "0")
    tg_live = tb.Telegram()

    class _Resp:
        def read(self):
            return b'{"ok": true, "result": []}'

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    monkeypatch.setattr(tb.urllib.request, "urlopen", lambda req, timeout=60: _Resp())
    assert tg_live.call("getUpdates", {})["ok"] is True
    assert tg_live.send("hello live")["ok"] is True
