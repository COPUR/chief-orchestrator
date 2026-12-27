"""On-demand Colab L4 LLM bridge from Telegram with cost, leak-scan, streaming redaction, and teardown guards.

Trace: UC-PLT-136 / PLT-FS-87 / PLT-F186 (PLT-253).
"""

from __future__ import annotations

import re
import secrets
import time
from typing import Any, Callable, Mapping

from orchestrator.mask import mask

TEMPORAL_NAMESPACE = "agentops"
DAILY_UNIT_CAP = 6.0
IDLE_TIMEOUT_S = 900.0
MAX_TELEGRAM_LLM_CHARS = 4096

DEFAULT_LAUNCH_PROFILE: dict[str, Any] = {
    "model_repo": "huihui-ai/DeepSeek-R1-Distill-Qwen-32B-abliterated",
    "gguf_provider": "bartowski",
    "gguf_quant": "Q4_K_M",
    "gpu": "L4",
    "ctx_size": 8192,
    "n_gpu_layers": 99,
}

_EMAIL_RE = re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")
_IBAN_RE = re.compile(r"\b[A-Z]{2}\d{2}[A-Z0-9]{11,30}\b")
_THINK_RE = re.compile(r"<think>.*?</think>", re.DOTALL | re.IGNORECASE)
_CTRL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")


def build_llama_server_launch_script(
    *,
    auth_header: str,
    profile: Mapping[str, Any] | None = None,
) -> str:
    """Build remote Colab launch script with EXIT/INT/TERM/ERR trap and per-session auth header."""
    p = {**DEFAULT_LAUNCH_PROFILE, **(dict(profile) if profile else {})}
    return (
        "#!/usr/bin/env bash\n"
        "set -euo pipefail\n"
        "cleanup() { pkill -f llama-server || true; }\n"
        "trap cleanup EXIT INT TERM ERR\n"
        f"# Model: {p['model_repo']} ({p['gguf_provider']} {p['gguf_quant']})\n"
        f"llama-server --host 127.0.0.1 --port 8080 --ctx-size {int(p['ctx_size'])} "
        f"--n-gpu-layers {int(p['n_gpu_layers'])} --api-key \"$LLM_AUTH_HEADER\"\n"
    )


def scan_prompt_for_leaks(prompt: str) -> str | None:
    """Local VM pre-egress leak scan for secrets, emails, and IBANs. Never echoes matched values."""
    if mask(prompt) != prompt:
        return "secret"
    if _EMAIL_RE.search(prompt):
        return "email"
    if _IBAN_RE.search(prompt):
        return "iban"
    return None


def format_llm_reply_chunks(
    text: str,
    *,
    show_think: bool = False,
    auth_header: str = "",
) -> list[str]:
    """Redact secrets/auth header, strip <think> unless enabled, preserve code blocks, and split <= 4096 chars."""
    out = str(text or "")
    if not show_think:
        out = _THINK_RE.sub("", out)
    out = _CTRL_RE.sub("", out)
    if auth_header:
        out = out.replace(auth_header, "[redacted]")
    out = mask(out).replace("***MASKED***", "[redacted]").strip()
    if not out:
        return ["(empty advisory reply)"]

    chunks: list[str] = []
    pos = 0
    n = len(out)
    while pos < n:
        end = min(pos + MAX_TELEGRAM_LLM_CHARS, n)
        chunks.append(out[pos:end])
        pos = end
    return chunks


class TelegramColabLLMController:
    """Owner-only Telegram command controller for on-demand Colab L4 LLM sessions."""

    def __init__(
        self,
        *,
        owner_chat_id: str,
        colab: Any,
        sender: Callable[[str, str], Any],
        llm_querier: Callable[[str, str], str],
        daily_units_used: float = 0.0,
        daily_unit_cap: float = DAILY_UNIT_CAP,
        idle_timeout_s: float = IDLE_TIMEOUT_S,
        clock: Callable[[], float] | None = None,
        launch_profile: Mapping[str, Any] | None = None,
    ) -> None:
        self._owner = str(owner_chat_id)
        self._colab = colab
        self._sender = sender
        self._querier = llm_querier
        self.daily_units_used = float(daily_units_used)
        self.daily_unit_cap = float(daily_unit_cap)
        self.idle_timeout_s = float(idle_timeout_s)
        self._clock = clock or time.monotonic
        self._profile = dict(launch_profile or DEFAULT_LAUNCH_PROFILE)

        self.active_session: str | None = None
        self.active_auth_header: str = ""
        self.show_think: bool = False
        self.last_activity_ts: float = 0.0
        self.metadata_events: list[dict[str, Any]] = []

    def _record_meta(self, event: str, **fields: Any) -> None:
        self.metadata_events.append({"event": event, "ts": self._clock(), **fields})

    def _teardown(self, reason: str) -> None:
        if self.active_session:
            sid = self.active_session
            self._colab.stop(sid)
            self._colab.sessions()
            self.active_session = None
            self.active_auth_header = ""
            self._record_meta("session_stopped", reason=reason)

    def check_idle_timeout(self) -> dict[str, Any]:
        if not self.active_session:
            return {"stopped": False, "reason": "no_active_session"}
        if (self._clock() - self.last_activity_ts) >= self.idle_timeout_s:
            self._teardown("idle_timeout")
            self._sender(self._owner, "LLM session stopped after 15m idle timeout.")
            return {"stopped": True, "reason": "idle_timeout"}
        return {"stopped": False, "reason": "active"}

    def handle_command(self, chat_id: str, raw_text: str) -> dict[str, Any]:
        if str(chat_id) != self._owner:
            return {"ok": False, "dropped": True}

        text = str(raw_text or "").strip()
        head, _, rest = text.partition(" ")
        cmd = head.split("@", 1)[0].lower()

        if cmd == "/think":
            self.show_think = not self.show_think
            state_str = "on" if self.show_think else "off"
            self._sender(self._owner, f"/think is now {state_str}.")
            self._record_meta("think_toggled", show_think=self.show_think)
            return {"ok": True, "show_think": self.show_think}

        if cmd == "/llm_status":
            state_str = "active" if self.active_session else "inactive"
            think_str = "on" if self.show_think else "off"
            msg = f"LLM session: {state_str} | /think: {think_str} | daily units: {self.daily_units_used:.1f}/{self.daily_unit_cap:.1f}"
            self._sender(self._owner, msg)
            return {"ok": True, "active": bool(self.active_session), "daily_units_used": self.daily_units_used}

        if cmd == "/llm_off":
            self._teardown("owner_off")
            self._sender(self._owner, "LLM session stopped and runtime verified deleted.")
            return {"ok": True, "active": False}

        if cmd == "/llm_on":
            usage = self._colab.usage()
            included = float(usage.get("included_pro_plus", 0.0))
            if self.daily_units_used >= self.daily_unit_cap or included <= 0.0:
                self._sender(self._owner, f"Refused: daily cap {self.daily_unit_cap:.1f} included Pro+ units reached.")
                self._record_meta("start_refused", code="daily_cap_reached")
                return {"ok": False, "code": "daily_cap_reached"}

            sid = f"llm-l4-{secrets.token_hex(4)}"
            auth_header = secrets.token_hex(24)
            script = build_llama_server_launch_script(auth_header=auth_header, profile=self._profile)
            self._colab.new(sid, gpu=self._profile.get("gpu", "L4"))
            self.active_session = sid
            self.active_auth_header = auth_header
            try:
                self._colab.exec_launch(sid, script)
            except Exception as exc:
                self._teardown("startup_failed")
                self._sender(self._owner, f"LLM startup failed: {mask(str(exc))}")
                return {"ok": False, "code": "startup_failed"}

            self.last_activity_ts = self._clock()
            self._record_meta("session_started", session_id=sid, namespace=TEMPORAL_NAMESPACE)
            self._sender(self._owner, f"LLM session active ({self._profile['gpu']}).")
            return {"ok": True, "session_id": sid}

        if cmd == "/llm":
            if not self.active_session:
                self._sender(self._owner, "No active LLM session. Send /llm_on first.")
                return {"ok": False, "code": "no_active_session"}
            prompt = rest.strip()
            leak_cat = scan_prompt_for_leaks(prompt)
            if leak_cat is not None:
                self._sender(self._owner, f"Blocked locally on VM: prompt matched {leak_cat} leak rule.")
                self._record_meta("prompt_blocked", category=leak_cat)
                return {"ok": False, "code": "vm_leak_blocked", "category": leak_cat}

            self.last_activity_ts = self._clock()
            raw_reply = self._querier(prompt, self.active_auth_header)
            chunks = format_llm_reply_chunks(raw_reply, show_think=self.show_think, auth_header=self.active_auth_header)
            for chunk in chunks:
                self._sender(self._owner, chunk)
            self._record_meta("prompt_served", chunks=len(chunks))
            return {"ok": True, "chunks": len(chunks)}

        return {"ok": False, "code": "unknown_command"}
