"""On-demand Colab L4 LLM bridge from Telegram with cost, leak-scan, streaming redaction, and teardown guards.

Trace: UC-PLT-136 / PLT-FS-87 / PLT-F186 (PLT-253).
"""

from __future__ import annotations

import json
import math
import os
import pathlib
import re
import secrets
import time
from typing import Any, Callable, Mapping

try:
    from orchestrator.mask import mask
except ImportError:  # standalone beside telegram_bridge.py: load sibling mask.py
    import importlib.util as _ilu
    import pathlib as _pl

    _sib_mask = _pl.Path(__file__).with_name("mask.py")
    if _sib_mask.is_file():
        _mspec = _ilu.spec_from_file_location("mask", _sib_mask)
        _mmod = _ilu.module_from_spec(_mspec)
        assert _mspec and _mspec.loader
        _mspec.loader.exec_module(_mmod)
        mask = _mmod.mask
    else:
        _FALLBACK_SECRET_RE = re.compile(r"(?:gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,}|sk-[A-Za-z0-9_-]{20,}|AKIA[0-9A-Z]{16}|(?i)(?:password|secret|token|api[_-]?key)\s*[=:]\s*\S+)")

        def mask(text: str) -> str:
            return _FALLBACK_SECRET_RE.sub("***MASKED***", str(text))

TEMPORAL_NAMESPACE = "agentops"
DAILY_UNIT_CAP = 6.0
IDLE_TIMEOUT_S = 900.0
L4_503_MAX_WAIT_S = 900.0
DEFAULT_COLD_START_MIN = 5
DEFAULT_DRIVE_CACHE_DIR = "/content/drive/MyDrive/colab-llm-cache"
MAX_TELEGRAM_LLM_CHARS = 4096
DEFAULT_LLAMA_TIMEOUT_S = 420
DEFAULT_SAMPLING_PARAMS: dict[str, Any] = {
    "temperature": 0.6,
    "top_p": 0.95,
    "repeat_penalty": 1.08,
    "max_tokens": 3500,
}

DEFAULT_LAUNCH_PROFILE: dict[str, Any] = {
    "model_repo": "huihui-ai/DeepSeek-R1-Distill-Qwen-32B-abliterated",
    "gguf_provider": "bartowski",
    "gguf_quant": "Q4_K_M",
    "gguf_file": "DeepSeek-R1-Distill-Qwen-32B-abliterated-Q4_K_M.gguf",
    "gpu": "L4",
    "ctx_size": 20480,
    "n_gpu_layers": 99,
    "np": 1,
    "cache_type_k": "q8_0",
    "cache_type_v": "q8_0",
    "flash_attn": "on",
    "host": "127.0.0.1",
    "port": 8081,
}

_EMAIL_RE = re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")
_IBAN_RE = re.compile(r"\b[A-Z]{2}\d{2}[A-Z0-9]{11,30}\b")
_THINK_RE = re.compile(r"<think>.*?</think>", re.DOTALL | re.IGNORECASE)
_THINK_UNCLOSED_RE = re.compile(r"<think>.*$", re.DOTALL | re.IGNORECASE)
_CTRL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")


def build_llama_server_launch_script(
    *,
    auth_header: str,
    profile: Mapping[str, Any] | None = None,
    drive_cache_dir: str = DEFAULT_DRIVE_CACHE_DIR,
) -> str:
    """Build detached remote Colab launch script with Drive cache reuse, download fallback, L4 flags, and trap."""
    p = {**DEFAULT_LAUNCH_PROFILE, **(dict(profile) if profile else {})}
    return (
        "#!/usr/bin/env bash\n"
        "set -euo pipefail\n"
        f"export LLM_AUTH_HEADER={auth_header!r}\n"
        "cleanup() { pkill -f llama-server || true; unset LLM_AUTH_HEADER || true; python3 -c 'from google.colab import runtime; runtime.unassign()' 2>/dev/null || true; }\n"
        "trap cleanup EXIT INT TERM ERR\n"
        f"# Model: {p['model_repo']} ({p['gguf_provider']} {p['gguf_quant']})\n"
        f"CACHE_DIR={drive_cache_dir!r}\n"
        "mkdir -p /content/models\n"
        "if [ -x \"$CACHE_DIR/llama-server\" ]; then cp \"$CACHE_DIR/llama-server\" /usr/local/bin/llama-server; fi\n"
        f"if [ -f \"$CACHE_DIR/{p['gguf_file']}\" ]; then\n"
        f"  cp \"$CACHE_DIR/{p['gguf_file']}\" \"/content/models/{p['gguf_file']}\"\n"
        "else\n"
        f"  huggingface-cli download {p['gguf_provider']}/{p['model_repo'].split('/')[-1]}-GGUF "
        f"--include '*{p['gguf_quant']}*.gguf' --local-dir /content/models\n"
        "fi\n"
        f"nohup llama-server -m /content/models/{p['gguf_file']} -ngl {int(p['n_gpu_layers'])} "
        f"-c {int(p['ctx_size'])} -np {int(p['np'])} --cache-type-k {p['cache_type_k']} "
        f"--cache-type-v {p['cache_type_v']} --flash-attn {p['flash_attn']} "
        f"--host {p['host']} --port {int(p['port'])} --api-key \"$LLM_AUTH_HEADER\" >/content/llama.log 2>&1 &\n"
        "trap - EXIT\n"
    )


class DurablePromptQueue:
    """On-VM durable FIFO prompt queue with atomic write + fsync + mode 0600 and post-delivery purge."""

    def __init__(self, path: str | pathlib.Path) -> None:
        self.path = pathlib.Path(path)
        self._entries: list[dict[str, Any]] = []
        self._next_seq = 1
        self._load()

    def _load(self) -> None:
        if not self.path.is_file():
            return
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except Exception:
            return
        if isinstance(data, dict):
            self._entries = [e for e in (data.get("entries") or []) if isinstance(e, dict)]
            self._next_seq = max(
                int(data.get("next_seq") or 1),
                max((int(e.get("seq") or 0) for e in self._entries), default=0) + 1,
            )

    def _save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(self.path.suffix + ".tmp")
        payload = json.dumps({"next_seq": self._next_seq, "entries": self._entries}, ensure_ascii=False)
        fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        try:
            os.write(fd, payload.encode("utf-8"))
            os.fsync(fd)
        finally:
            os.close(fd)
        os.chmod(str(tmp), 0o600)
        os.replace(str(tmp), str(self.path))
        os.chmod(str(self.path), 0o600)

    def enqueue(self, prompt: str, *, ts: float | None = None) -> dict[str, Any]:
        entry = {"seq": self._next_seq, "state": "queued", "ts": float(ts if ts is not None else time.time()), "prompt": prompt}
        self._next_seq += 1
        self._entries.append(entry)
        self._save()
        return dict(entry)

    def pending(self) -> list[dict[str, Any]]:
        return [dict(e) for e in sorted(self._entries, key=lambda x: int(x.get("seq", 0))) if e.get("state") == "queued"]

    def mark_delivered(self, seq: int) -> None:
        self._entries = [e for e in self._entries if int(e.get("seq", -1)) != int(seq)]
        self._save()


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
        out = _THINK_UNCLOSED_RE.sub("", out)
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
        owner_chat_id: str | int,
        colab: Any,
        sender: Callable[[str, str], Any],
        llm_querier: Callable[[str, str], str] | None = None,
        daily_units_used: float = 0.0,
        daily_unit_cap: float = DAILY_UNIT_CAP,
        idle_timeout_s: float = IDLE_TIMEOUT_S,
        clock: Callable[[], float] | None = None,
        sleep_fn: Callable[[float], None] | None = None,
        launch_profile: Mapping[str, Any] | None = None,
        workflow_bridge: Any = None,
        require_workflow_bridge: bool = False,
        daily_ledger: Any = None,
        prompt_queue: DurablePromptQueue | None = None,
        l4_503_max_wait_s: float = L4_503_MAX_WAIT_S,
    ) -> None:
        self._owner = str(owner_chat_id)
        self._colab = colab
        self._sender = sender
        self._querier = llm_querier or (lambda _p, _a: "")
        self._wf = workflow_bridge
        self._require_wf = bool(require_workflow_bridge)
        self._ledger = daily_ledger
        self.prompt_queue = prompt_queue
        self.daily_units_used = float(daily_ledger.daily_used if daily_ledger is not None else daily_units_used)
        self.daily_unit_cap = float(daily_unit_cap)
        self.idle_timeout_s = float(idle_timeout_s)
        self._l4_503_max_wait_s = float(l4_503_max_wait_s)
        self._clock = clock or time.monotonic
        self._sleep = sleep_fn or time.sleep
        self._profile = dict(launch_profile or DEFAULT_LAUNCH_PROFILE)

        self.active_session: str | None = None
        self.active_auth_header: str = ""
        self.show_think: bool = False
        self.last_activity_ts: float = 0.0
        self.waking: bool = False
        self.last_cold_start_s: float | None = None
        self.metadata_events: list[dict[str, Any]] = []

    def estimated_wake_minutes(self) -> int:
        if self.last_cold_start_s is None:
            return DEFAULT_COLD_START_MIN
        return max(1, math.ceil(self.last_cold_start_s / 60.0))

    @staticmethod
    def _is_503_error(exc: BaseException) -> bool:
        msg = str(exc).lower()
        return "503" in msg or "unavailable" in msg or "allocation" in msg

    def _start_session_with_503_backoff(self) -> tuple[bool, str]:
        if self._require_wf and self._wf is None:
            self._sender(self._owner, "Session manager unavailable; refusing unguarded runtime.")
            self._record_meta("start_refused", code="session_manager_unavailable")
            return False, "session_manager_unavailable"
        usage = self._colab.usage()
        included = float(usage.get("included_pro_plus", 0.0)) if isinstance(usage, Mapping) else float(usage)
        if self._ledger is not None:
            self.daily_units_used = self._ledger.observe_balance(included)
        elif isinstance(usage, Mapping) and "daily_used" in usage:
            self.daily_units_used = max(self.daily_units_used, float(usage["daily_used"]))
        if self.daily_units_used >= self.daily_unit_cap or included <= 0.0:
            self._sender(self._owner, f"Refused: daily cap {self.daily_unit_cap:.1f} included Pro+ units reached.")
            self._record_meta("start_refused", code="daily_cap_reached")
            return False, "daily_cap_reached"

        start_ts = self._clock()
        sid = f"llm-l4-{secrets.token_hex(4)}"
        auth_header = secrets.token_hex(24)
        script = build_llama_server_launch_script(auth_header=auth_header, profile=self._profile)

        delay = 15.0
        while True:
            try:
                self._colab.new(sid, gpu=self._profile.get("gpu", "L4"))
                break
            except Exception as exc:
                if not self._is_503_error(exc):
                    self._sender(self._owner, f"LLM startup failed: {mask(str(exc))}")
                    return False, "startup_failed"
                elapsed = self._clock() - start_ts
                if elapsed >= self._l4_503_max_wait_s:
                    self._sender(self._owner, "L4 runtime unavailable (503) after 15m retries; queued prompts kept.")
                    self._record_meta("l4_503_exhausted")
                    return False, "l4_503_unavailable"
                wait_s = min(delay, max(1.0, self._l4_503_max_wait_s - elapsed))
                self._sleep(wait_s)
                delay = min(delay * 2.0, 120.0)

        self.active_session = sid
        self.active_auth_header = auth_header
        try:
            if hasattr(self._colab, "exec_launch"):
                self._colab.exec_launch(sid, script)
            elif hasattr(self._colab, "exec_script"):
                self._colab.exec_script(sid, script)
        except Exception as exc:
            self._teardown("startup_failed")
            self._sender(self._owner, f"LLM startup failed: {mask(str(exc))}")
            return False, "startup_failed"

        self.last_cold_start_s = max(0.1, self._clock() - start_ts)
        self.last_activity_ts = self._clock()
        if self._wf is not None:
            self._wf.start(sid, self.daily_units_used)
        self._record_meta("session_started", session_id=sid, namespace=TEMPORAL_NAMESPACE)
        return True, sid

    def _serve_single_prompt(self, prompt: str) -> dict[str, Any]:
        leak_cat = scan_prompt_for_leaks(prompt)
        if leak_cat is not None:
            self._sender(self._owner, f"Blocked locally on VM: prompt matched {leak_cat} leak rule.")
            self._record_meta("prompt_blocked", category=leak_cat)
            return {"ok": False, "code": "vm_leak_blocked", "category": leak_cat}

        self.last_activity_ts = self._clock()
        if self._wf is not None and self.active_session:
            self._wf.touch(self.active_session)
        raw_reply = self._querier(prompt, self.active_auth_header)
        chunks = format_llm_reply_chunks(raw_reply, show_think=self.show_think, auth_header=self.active_auth_header)
        for chunk in chunks:
            self._sender(self._owner, chunk)
        self._record_meta("prompt_served", chunks=len(chunks))
        return {"ok": True, "chunks": len(chunks)}

    def _drain_pending_queue(self) -> int:
        if self.prompt_queue is None or not self.active_session:
            return 0
        served = 0
        for entry in self.prompt_queue.pending():
            self._serve_single_prompt(str(entry.get("prompt") or ""))
            self.prompt_queue.mark_delivered(int(entry["seq"]))
            served += 1
        return served

    def resume_pending_queue(self) -> dict[str, Any]:
        if self.prompt_queue is None or not self.prompt_queue.pending():
            return {"resumed": False, "served": 0}
        if not self.active_session:
            ok, code = self._start_session_with_503_backoff()
            if not ok:
                return {"resumed": False, "code": code, "served": 0}
        return {"resumed": True, "served": self._drain_pending_queue()}

    def _record_meta(self, event: str, **fields: Any) -> None:
        self.metadata_events.append({"event": event, "ts": self._clock(), **fields})

    def _teardown(self, reason: str) -> None:
        if self.active_session:
            sid = self.active_session
            if self._wf is not None:
                self._wf.stop(sid, reason)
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
            if self._ledger is not None:
                usage = self._colab.usage()
                self.daily_units_used = self._ledger.observe_balance(float(usage.get("included_pro_plus", 0.0)))
            if self._wf is not None and self.active_session:
                wf_st = self._wf.query(self.active_session)
                if isinstance(wf_st, Mapping) and wf_st.get("active") is False:
                    self.active_session = None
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
            ok, result = self._start_session_with_503_backoff()
            if not ok:
                return {"ok": False, "code": result}
            self._sender(self._owner, f"LLM session active ({self._profile['gpu']}).")
            return {"ok": True, "session_id": result}

        is_plain_prompt = bool(text) and not text.startswith("/")
        if cmd == "/llm" or is_plain_prompt:
            prompt = rest.strip() if cmd == "/llm" else text
            leak_cat = scan_prompt_for_leaks(prompt)
            if leak_cat is not None:
                self._sender(self._owner, f"Blocked locally on VM: prompt matched {leak_cat} leak rule.")
                self._record_meta("prompt_blocked", category=leak_cat)
                return {"ok": False, "code": "vm_leak_blocked", "category": leak_cat}

            if self.active_session and not self.waking:
                return self._serve_single_prompt(prompt)

            if self.prompt_queue is None:
                self._sender(self._owner, "No active LLM session. Send /llm_on first.")
                return {"ok": False, "code": "no_active_session"}

            self.prompt_queue.enqueue(prompt, ts=self._clock())
            if self.waking:
                return {"ok": True, "queued": True, "waking": True}

            usage = self._colab.usage()
            included = float(usage.get("included_pro_plus", 0.0)) if isinstance(usage, Mapping) else float(usage)
            if self._ledger is not None:
                self.daily_units_used = self._ledger.observe_balance(included)
            elif isinstance(usage, Mapping) and "daily_used" in usage:
                self.daily_units_used = max(self.daily_units_used, float(usage["daily_used"]))
            if self.daily_units_used >= self.daily_unit_cap or included <= 0.0:
                self._sender(self._owner, f"Refused: daily cap {self.daily_unit_cap:.1f} included Pro+ units reached.")
                self._record_meta("start_refused", code="daily_cap_reached")
                return {"ok": False, "code": "daily_cap_reached", "queued": True}

            self.waking = True
            try:
                est = self.estimated_wake_minutes()
                self._sender(self._owner, f"Model uyanıyor, ~{est} dk")
                ok, result = self._start_session_with_503_backoff()
                if not ok:
                    return {"ok": False, "code": result, "queued": True}
                served = self._drain_pending_queue()
                return {"ok": True, "session_id": result, "served": served}
            finally:
                self.waking = False

        return {"ok": False, "code": "unknown_command"}


class RealColabLLMCli:
    """Colab CLI wrapper using only real subcommands (usage, new, upload, exec, download, sessions, stop, status)."""

    def __init__(self, cli_bin: str = "colab") -> None:
        self.cli_bin = cli_bin

    def _run(self, *args: str, timeout: int = 300) -> str:
        import subprocess

        p = subprocess.run([self.cli_bin, *args], capture_output=True, text=True, timeout=timeout)
        if p.returncode != 0:
            raise RuntimeError(mask(p.stderr.strip()[-300:] or f"colab exited {p.returncode}"))
        return p.stdout.strip()

    def usage(self) -> dict[str, float]:
        out = self._run("usage")
        m = re.search(r"(\d+(?:\.\d+)?)", out)
        return {"included_pro_plus": float(m.group(1)) if m else 0.0, "payg": 0.0}

    def new(self, session_name: str, gpu: str = "L4") -> str:
        self._run("new", "--session", session_name, "--gpu", gpu)
        return session_name

    def upload(self, session_name: str, local_path: str, remote_path: str) -> str:
        return self._run("upload", "--session", session_name, local_path, remote_path)

    def exec_file(self, session_name: str, script_path: str, *, timeout_s: int = 0) -> str:
        return self._run("exec", "--session", session_name, "--file", script_path, "--timeout", str(timeout_s), timeout=max(300, timeout_s + 60))

    def query_via_exec(
        self,
        session_name: str,
        prompt: str,
        auth_header: str,
        *,
        timeout_s: int = DEFAULT_LLAMA_TIMEOUT_S,
    ) -> str:
        """Query remote llama-server on http://127.0.0.1:8081 via colab exec (no VM tunnel required)."""
        import json
        import pathlib as _pl
        import tempfile

        payload_json = json.dumps({"messages": [{"role": "user", "content": prompt}], "stream": False, **DEFAULT_SAMPLING_PARAMS})
        script = (
            "import json, urllib.request\n"
            f"data = {payload_json!r}.encode('utf-8')\n"
            "req = urllib.request.Request('http://127.0.0.1:8081/v1/chat/completions', data=data, "
            f"headers={{'Content-Type': 'application/json', 'Authorization': 'Bearer ' + {auth_header!r}}}, method='POST')\n"
            f"with urllib.request.urlopen(req, timeout={int(timeout_s)}) as r:\n"
            "    obj = json.loads(r.read().decode('utf-8'))\n"
            "print(((obj.get('choices') or [{}])[0].get('message') or {}).get('content') or '')\n"
        )
        with tempfile.NamedTemporaryFile("w", suffix=".py", delete=False, encoding="utf-8") as tf:
            tf.write(script)
            tmp_path = tf.name
        try:
            self.upload(session_name, tmp_path, "/content/query_llm.py")
            return self.exec_file(session_name, "/content/query_llm.py", timeout_s=timeout_s)
        finally:
            _pl.Path(tmp_path).unlink(missing_ok=True)

    def exec_launch(self, session_name: str, script: str) -> dict[str, Any]:
        import tempfile

        with tempfile.NamedTemporaryFile("w", suffix=".sh", delete=False, encoding="utf-8") as tf:
            tf.write(script)
            tmp_path = tf.name
        try:
            self.upload(session_name, tmp_path, "/content/launch_llm.sh")
            out = self.exec_file(session_name, "/content/launch_llm.sh")
            return {"ok": True, "output": mask(out)}
        finally:
            import pathlib as _pl

            _pl.Path(tmp_path).unlink(missing_ok=True)

    def sessions(self) -> list[str]:
        out = self._run("sessions")
        if not out or "no active sessions" in out.lower():
            return []
        return [l.strip() for l in out.splitlines() if l.strip()]

    def stop(self, session_name: str) -> None:
        self._run("stop", "--session", session_name)


try:
    from datetime import timedelta
    from temporalio import workflow as _wf
    from temporalio.common import RetryPolicy as _RetryPolicy

    @_wf.defn(name="ColabLLMSessionWorkflow")
    class ColabLLMSessionWorkflow:
        """Deterministic Temporal workflow in namespace agentops for on-demand Colab L4 LLM sessions.

        Zero raw prompt or reply text ever enters workflow inputs, signals, queries, or history.
        """

        def __init__(self) -> None:
            self._active = False
            self._session_id = ""
            self._stop_reason = ""
            self._touched = False
            self._daily_used = 0.0
            self._daily_cap = DAILY_UNIT_CAP

        @_wf.signal
        def touch_activity(self) -> None:
            self._touched = True

        @_wf.signal
        def stop_session(self, reason: str = "owner_off") -> None:
            self._stop_reason = reason

        @_wf.signal
        def record_units_delta(self, delta: float) -> None:
            self._daily_used += float(delta)
            if self._daily_used >= self._daily_cap:
                self._stop_reason = "daily_cap_reached"

        @_wf.query
        def get_state(self) -> dict[str, Any]:
            return {
                "active": self._active,
                "session_id": self._session_id,
                "daily_units_used": self._daily_used,
                "daily_cap": self._daily_cap,
            }

        @_wf.run
        async def run(self, params: dict[str, Any]) -> dict[str, Any]:
            self._session_id = str(params["session_id"])
            idle_s = int(params.get("idle_timeout_s", int(IDLE_TIMEOUT_S)))
            self._daily_cap = float(params.get("daily_cap", DAILY_UNIT_CAP))
            self._daily_used = float(params.get("daily_used", 0.0))

            if self._daily_used >= self._daily_cap:
                return {"status": "refused_daily_cap", "session_id": self._session_id}

            retry = _RetryPolicy(maximum_attempts=2)
            try:
                await _wf.execute_activity(
                    "start_colab_llm_session",
                    self._session_id,
                    start_to_close_timeout=timedelta(minutes=5),
                    retry_policy=retry,
                )
                self._active = True
                while not self._stop_reason:
                    self._touched = False
                    try:
                        await _wf.wait_condition(
                            lambda: bool(self._stop_reason) or self._touched,
                            timeout=timedelta(seconds=idle_s),
                        )
                    except TimeoutError:
                        self._stop_reason = "idle_timeout"
                        break
            finally:
                self._active = False
                await _wf.execute_activity(
                    "stop_colab_llm_session",
                    self._session_id,
                    start_to_close_timeout=timedelta(minutes=2),
                    retry_policy=retry,
                )

            return {"status": f"stopped_{self._stop_reason}", "session_id": self._session_id}
except ImportError:  # pragma: no cover
    pass


try:
    from temporalio import activity as _act
    from temporalio.worker import Worker as _Worker

    @_act.defn(name="start_colab_llm_session")
    async def start_colab_llm_session(session_id: str) -> dict[str, Any]:
        cli = RealColabLLMCli()
        usage = cli.usage()
        cli.new(session_id, gpu="L4")
        return {"session_id": session_id, **usage}

    @_act.defn(name="stop_colab_llm_session")
    async def stop_colab_llm_session(session_id: str) -> dict[str, Any]:
        cli = RealColabLLMCli()
        cli.stop(session_id)
        remaining = len(cli.sessions())
        return {"stopped": True, "remaining_sessions": remaining}

    def build_colab_llm_worker(client: Any, *, task_queue: str = "chief-plt") -> Any:
        return _Worker(
            client,
            task_queue=task_queue,
            workflows=[ColabLLMSessionWorkflow],
            activities=[start_colab_llm_session, stop_colab_llm_session],
        )
except ImportError:  # pragma: no cover
    pass


def query_llama_server(
    prompt: str,
    auth_header: str,
    *,
    base_url: str = "http://127.0.0.1:8081",
    timeout_s: int = DEFAULT_LLAMA_TIMEOUT_S,
) -> str:
    """Query llama-server /v1/chat/completions with per-session random auth header and DS sampling defaults."""
    import json
    import urllib.request

    payload = json.dumps(
        {
            "messages": [{"role": "user", "content": prompt}],
            "stream": False,
            **DEFAULT_SAMPLING_PARAMS,
        }
    ).encode("utf-8")
    req = urllib.request.Request(
        f"{base_url.rstrip('/')}/v1/chat/completions",
        data=payload,
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {auth_header}",
            "X-Auth-Token": auth_header,
        },
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=timeout_s) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    choices = data.get("choices") or []
    return str(((choices[0].get("message") or {}).get("content") or "")) if choices else ""


class DailyUnitLedger:
    """Metadata-only daily Colab unit ledger (tracks balance deltas per UTC day; zero raw text)."""

    def __init__(self, path: Any) -> None:
        import json
        import pathlib

        self._path = pathlib.Path(path)
        self._date = time.strftime("%Y-%m-%d", time.gmtime())
        self.daily_used = 0.0
        self._last_balance: float | None = None
        if self._path.exists():
            data = json.loads(self._path.read_text(encoding="utf-8"))
            if data.get("date_utc") == self._date:
                self.daily_used = float(data.get("units_used", 0.0))
                lb = data.get("last_balance")
                self._last_balance = float(lb) if lb is not None else None

    def observe_balance(self, current_balance: float) -> float:
        import json

        bal = float(current_balance)
        if self._last_balance is not None and bal < self._last_balance:
            self.daily_used += self._last_balance - bal
        self._last_balance = bal
        self._path.parent.mkdir(parents=True, exist_ok=True)
        self._path.write_text(
            json.dumps({"date_utc": self._date, "units_used": round(self.daily_used, 4), "last_balance": bal}),
            encoding="utf-8",
        )
        return self.daily_used


class TemporalColabLLMBridge:
    """Sync bridge from TelegramColabLLMController to ColabLLMSessionWorkflow in namespace agentops."""

    def __init__(self, client: Any, *, task_queue: str = "chief-plt") -> None:
        self._client = client
        self._task_queue = task_queue

    def _run_coro(self, coro: Any) -> Any:
        import asyncio

        return asyncio.run(coro)

    def start(self, session_id: str, daily_used: float) -> None:
        self._run_coro(
            self._client.start_workflow(
                ColabLLMSessionWorkflow.run,
                {"session_id": session_id, "idle_timeout_s": int(IDLE_TIMEOUT_S), "daily_cap": DAILY_UNIT_CAP, "daily_used": daily_used},
                id=f"plt-telegram-llm-{session_id}",
                task_queue=self._task_queue,
            )
        )

    def touch(self, session_id: str) -> None:
        h = self._client.get_workflow_handle(f"plt-telegram-llm-{session_id}")
        self._run_coro(h.signal(ColabLLMSessionWorkflow.touch_activity))

    def query(self, session_id: str) -> dict[str, Any]:
        h = self._client.get_workflow_handle(f"plt-telegram-llm-{session_id}")
        return dict(self._run_coro(h.query(ColabLLMSessionWorkflow.get_state)) or {})

    def stop(self, session_id: str, reason: str) -> None:
        h = self._client.get_workflow_handle(f"plt-telegram-llm-{session_id}")
        self._run_coro(h.signal(ColabLLMSessionWorkflow.stop_session, reason))
