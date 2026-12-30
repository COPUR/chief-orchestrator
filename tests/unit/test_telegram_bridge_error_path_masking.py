"""TDD acceptance and unit tests for PLT-745 Telegram bridge egress path/trace/host masking.

Trace: PLT-745 / UC-PLT-745 / PLT-FS-745 / PLT-F-745.
Zero network calls, zero Redis, zero hardcoded real host paths or secrets.
"""

from __future__ import annotations

import importlib.util
import json
import pathlib
import socket
import sys

import pytest

REPO_ROOT = pathlib.Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO_ROOT / "src"))

from orchestrator import telegram_colab_llm as LLM  # noqa: E402

FEATURE_PATH = REPO_ROOT / "features" / "telegram_bridge_error_path_masking.feature"
BRIDGE_DIR = REPO_ROOT / "deploy" / "vm" / "telegram_bridge"
BRIDGE_PY = BRIDGE_DIR / "telegram_bridge.py"


def _load_bridge():
    spec = importlib.util.spec_from_file_location("telegram_bridge_plt745_mod", BRIDGE_PY)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_plt_745_gherkin_feature_declares_all_three_scenarios() -> None:
    """Gherkin source of truth defines all three PLT-745 scenarios."""
    assert FEATURE_PATH.is_file(), f"Missing Gherkin feature: {FEATURE_PATH}"
    text = FEATURE_PATH.read_text(encoding="utf-8")
    for token in (
        "@PLT-745",
        "@UC-PLT-745",
        "@PLT-FS-745",
        "@PLT-F-745",
        "Scenario: Absolute paths in exceptions are scrubbed",
        "Scenario: Secrets remain masked alongside paths",
        "Scenario: Normal non-error replies pass through intact",
    ):
        assert token in text, f"Missing expected Gherkin token: {token}"


def test_absolute_relative_paths_hostnames_and_tracebacks_are_scrubbed(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Scenario 1: Absolute/relative host paths, usernames, hostnames, and raw tracebacks are scrubbed from replies."""
    tb = _load_bridge()
    monkeypatch.setenv("BRIDGE_DRY_RUN", "1")
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "000000:dry-run")
    monkeypatch.setenv("TELEGRAM_ALLOWED_CHAT_ID", "424242")
    monkeypatch.setenv("BRIDGE_STATE_DIR", str(tmp_path / "state"))

    unix_home = "/" + "home" + "/sampleuser/work/repo/worker.py"
    mac_home = "/" + "Users" + "/sampleuser/project/service.py"
    win_home = "C:\\" + "Users" + "\\sampleuser\\app\\main.py"
    opt_path = "/opt/agent-host/bin/helper.sh"
    rel_path = "../private-state/runtime.json"
    tilde_path = "~/agent-state/session.json"
    host_str = "svcuser@edge-node-01.internal"
    local_host = socket.gethostname()

    raw_trace = (
        "Traceback (most recent call last):\n"
        f'  File "{unix_home}", line 88, in dispatch\n'
        f"    raise RuntimeError('open {mac_home} or {win_home} or {opt_path} or {rel_path} or {tilde_path} on {host_str} ({local_host})')\n"
        f"RuntimeError: failed reading {unix_home} on {host_str}"
    )

    clean = tb.sanitize(raw_trace)
    for leaked in (
        "sampleuser",
        unix_home,
        mac_home,
        win_home,
        opt_path,
        rel_path,
        tilde_path,
        "svcuser",
        "edge-node-01.internal",
        "Traceback (most recent call last)",
        "line 88",
    ):
        assert leaked not in clean, f"Leaked sensitive token {leaked!r} in sanitized output: {clean!r}"
    if len(local_host) >= 4:
        assert local_host not in clean
    assert "[path-redacted]" in clean or "[trace-redacted]" in clean

    # format_error_reply returns concise logical code + safe summary while writing full diagnostics locally
    err_log = tmp_path / "state" / "bridge-errors.jsonl"
    exc = RuntimeError(f"cannot open {unix_home} via {host_str}")
    reply = tb.format_error_reply(exc, code="llm_command_error", log_path=err_log)
    assert "llm_command_error" in reply
    assert "sampleuser" not in reply
    assert unix_home not in reply
    assert "edge-node-01.internal" not in reply
    assert "[path-redacted]" in reply
    assert err_log.is_file()
    entries = [json.loads(ln) for ln in err_log.read_text(encoding="utf-8").splitlines() if ln.strip()]
    assert len(entries) == 1
    assert entries[0]["code"] == "llm_command_error"
    assert entries[0]["exc_type"] == "RuntimeError"


def test_secrets_remain_masked_alongside_paths_and_handle_update_uses_safe_reply(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Scenario 2: Both bearer tokens/secrets and paths are redacted; handle_update sends concise logical error."""
    tb = _load_bridge()
    monkeypatch.setenv("BRIDGE_DRY_RUN", "1")
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "000000:dry-run")
    monkeypatch.setenv("TELEGRAM_ALLOWED_CHAT_ID", "424242")
    monkeypatch.setenv("BRIDGE_STATE_DIR", str(tmp_path / "state"))

    fake_bearer = "Bearer " + "synthetic_tok_" + "z" * 20
    unix_path = "/" + "home" + "/demoacct/secrets/creds.env"
    combined = f"HTTP 401 with {fake_bearer} while loading {unix_path} on box-01.local"

    out = tb.sanitize(combined)
    assert "synthetic_tok_" not in out
    assert "demoacct" not in out
    assert unix_path not in out
    assert "box-01.local" not in out
    assert "[redacted]" in out
    assert "[path-redacted]" in out

    # Also verify local structured error log masks secrets even in local diagnostics
    err_log = tmp_path / "state" / "bridge-errors.jsonl"
    reply = tb.format_error_reply(RuntimeError(combined), code="auth_sync_error", log_path=err_log)
    assert "auth_sync_error" in reply
    assert "synthetic_tok_" not in reply
    assert "demoacct" not in reply
    raw_log = err_log.read_text(encoding="utf-8")
    assert "synthetic_tok_" not in raw_log

    # End-to-end handle_update path and TelegramColabLLMController error path
    sent: list[str] = []
    tg = tb.Telegram()
    monkeypatch.setattr(tg, "call", lambda method, params, **kw: (sent.append(params.get("text", "")) or {"ok": True}))

    class _LeakyCtrl:
        def handle_command(self, chat_id, text):
            raise RuntimeError(combined)

    tb.handle_update(tg, {"message": {"chat": {"id": 424242}, "text": "/llm ping"}}, llm_controller=_LeakyCtrl())
    assert len(sent) == 1
    assert "llm_command_error" in sent[0]
    assert "synthetic_tok_" not in sent[0]
    assert "demoacct" not in sent[0]
    assert unix_path not in sent[0]

    # TelegramColabLLMController error replies also scrub both bearer tokens and paths
    llm_sent: list[str] = []

    class _LeakyColab:
        def usage(self):
            raise RuntimeError(combined)

        def new(self, sid, gpu="L4"):
            raise RuntimeError(combined)

    ctrl = LLM.TelegramColabLLMController(
        owner_chat_id="424242",
        colab=_LeakyColab(),
        sender=lambda _cid, txt: llm_sent.append(txt),
        llm_querier=lambda p, a: "ok",
    )
    ctrl.handle_command("424242", "/llm_status")
    assert llm_sent
    assert "synthetic_tok_" not in llm_sent[0]
    assert "demoacct" not in llm_sent[0]
    assert unix_path not in llm_sent[0]


def test_normal_non_error_replies_pass_through_intact_and_llm_copies_match() -> None:
    """Scenario 3: Clean assistant replies, commands, and formatting pass through unchanged."""
    tb = _load_bridge()

    clean_messages = [
        "LEND working",
        "Commands: /status, /llm_on, /llm, /llm_off, /llm_status, /think. Approvals arrive with Onayla / Reddet buttons.",
        "Coverage is 92.4% (18/19 modules green).\n\n- Check A: PASS\n- Check B: PASS",
        "PR #205 passed all checks and is ready for review.",
    ]
    for msg in clean_messages:
        assert tb.sanitize(msg) == msg
        assert LLM.format_llm_reply_chunks(msg) == [msg]

    # Synced copies remain byte-for-byte identical
    assert (REPO_ROOT / "src" / "orchestrator" / "telegram_colab_llm.py").read_bytes() == (
        BRIDGE_DIR / "telegram_colab_llm.py"
    ).read_bytes()
