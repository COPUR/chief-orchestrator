#!/usr/bin/env python3
"""Telegram human-in-the-loop bridge for the Linux agent host.

Long polling only (getUpdates): the host opens outbound HTTPS to api.telegram.org,
so no inbound port is needed. Only TELEGRAM_ALLOWED_CHAT_ID is served.

What crosses Telegram: status lines and short summaries only. Every outgoing text is
passed through sanitize(), which redacts token-like strings and truncates.

Tool-level approvals: a request is a JSON file in $BRIDGE_STATE_DIR/approvals/pending/.
The bridge posts it with [Onayla] [Reddet]; the answer is written to
$BRIDGE_STATE_DIR/approvals/decided/<id>.json, which the Temporal worker polls.
AIDLC Gate A / Gate B are NOT handled here: they stay Ali's own words in the Grok chat.

Configuration (environment only, Twelve-Factor; nothing secret in this file):
  TELEGRAM_BOT_TOKEN          existing BotFather token (required unless dry run)
  TELEGRAM_ALLOWED_CHAT_ID    Ali's chat id (required)
  BRIDGE_STATE_DIR            default ~/.local/state/agent-bridge
  BRIDGE_APPROVAL_TTL_SEC     default 3600
  BRIDGE_POLL_TIMEOUT_SEC     default 50
  BRIDGE_DRY_RUN=1            print outgoing messages instead of calling Telegram

Usage:
  telegram_bridge.py run                     # daemon: poll + post pending approvals
  telegram_bridge.py notify "LEND done"      # queue a status line (hooks use this)
  telegram_bridge.py request --id ID --text "push branch x?"   # queue an approval
  telegram_bridge.py decision ID             # print decision json, exit 0 decided / 3 pending
"""
from __future__ import annotations

import argparse
import getpass
import json
import os
import re
import socket
import sys
import time
import traceback
import urllib.error
import urllib.parse
import urllib.request

from pathlib import Path


def _load_llm_module():
    """Load telegram_colab_llm from sibling file beside telegram_bridge.py or installed package; never crash."""
    sibling = Path(__file__).with_name("telegram_colab_llm.py")
    if sibling.is_file():
        import importlib.util

        spec = importlib.util.spec_from_file_location("telegram_colab_llm", sibling)
        if spec and spec.loader:
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)
            return mod
    try:
        from orchestrator import telegram_colab_llm as mod

        return mod
    except Exception:
        return None
from pathlib import Path

API = "https://api.telegram.org"
MAX_LEN = 600  # status lines and short summaries only

_REDACT = [
    re.compile(r"\b\d{6,12}:[A-Za-z0-9_-]{30,}\b"),          # Telegram bot tokens
    re.compile(r"\bgh[pousr]_[A-Za-z0-9]{20,}\b"),            # GitHub tokens
    re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,}\b"),
    re.compile(r"\bAIza[0-9A-Za-z_-]{30,}\b"),                # Google API keys
    re.compile(r"\bAKIA[0-9A-Z]{16}\b"),                      # AWS access keys
    re.compile(r"\btskey-[A-Za-z0-9-]{10,}\b"),               # Tailscale keys
    re.compile(r"\bcio_[A-Za-z0-9_-]{20,}\b"),                # Intake tokens
    re.compile(r"\bcgw_[A-Za-z0-9_-]{20,}\b"),                # Gateway tokens
    re.compile(r"\bATATT[A-Za-z0-9_=-]{20,}\b"),              # Atlassian tokens
    re.compile(r"\bfigd_[A-Za-z0-9_-]{20,}\b"),               # Figma tokens
    re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?-----END [A-Z ]*PRIVATE KEY-----", re.S),
    re.compile(r"(?i)\b(?:bearer|basic)\s+[A-Za-z0-9._+/=-]{12,}"),
    re.compile(r"(?i)\b(password|passwd|pwd|secret|token|api[_-]?key)\s*[:=]\s*\S+"),
]
_TRACEBACK_BLOCK_RE = re.compile(r"Traceback \(most recent call last\):\n(?:[ \t]+.*\n)+")
_TRACE_FILE_LINE_RE = re.compile(r'File\s+["\'][^"\']+["\'],\s*line\s+\d+(?:,\s*in\s+\S+)?')
_ABS_UNIX_PATH_RE = re.compile(
    r"(?<![A-Za-z0-9._:/-])/(?:home|Users|opt|var|etc|tmp|private|root|srv|mnt|media|usr/local|proc|sys)(?:/[^\s'\"`)\]},;]+)+"
)
_TILDE_PATH_RE = re.compile(r"(?<![A-Za-z0-9._-])~/[^\s'\"`)\]},;]+")
_WIN_PATH_RE = re.compile(r"\b[A-Za-z]:\\(?:[^\s'\"`)\]},;\\]+\\)*[^\s'\"`)\]},;\\]+")
_REL_PATH_RE = re.compile(r"(?<![A-Za-z0-9._-])\.\.?/[^\s'\"`)\]},;]+")
_USER_AT_HOST_RE = re.compile(r"\b[A-Za-z0-9._-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*\b")
_LOCAL_HOSTNAME_RE = re.compile(
    r"\b[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*\.(?:local|internal|lan|home\.arpa)\b", re.IGNORECASE
)
_CODEY = re.compile(r"```.*?```", re.S)


def _redact_secrets_only(text: str) -> str:
    out = str(text or "")
    for rx in _REDACT:
        out = rx.sub("[redacted]", out)
    return out


def _scrub_host_identifiers(text: str, *, scrub_active_user: bool = False) -> str:
    out = _TRACEBACK_BLOCK_RE.sub("[trace-redacted] ", text)
    out = _TRACE_FILE_LINE_RE.sub("[trace-redacted]", out)
    out = _ABS_UNIX_PATH_RE.sub("[path-redacted]", out)
    out = _TILDE_PATH_RE.sub("[path-redacted]", out)
    out = _WIN_PATH_RE.sub("[path-redacted]", out)
    out = _REL_PATH_RE.sub("[path-redacted]", out)
    out = _USER_AT_HOST_RE.sub("[host-redacted]", out)
    out = _LOCAL_HOSTNAME_RE.sub("[host-redacted]", out)
    try:
        host = (socket.gethostname() or "").strip()
    except OSError:
        host = ""
    if len(host) >= 4 and host.lower() not in ("localhost",):
        out = re.sub(rf"\b{re.escape(host)}\b", "[host-redacted]", out, flags=re.IGNORECASE)
    if scrub_active_user:
        try:
            user = (os.environ.get("USER") or getpass.getuser() or "").strip()
        except Exception:
            user = ""
        if len(user) >= 4 and user.lower() not in ("root", "user", "owner", "admin", "runner"):
            out = re.sub(rf"\b{re.escape(user)}\b", "[user-redacted]", out, flags=re.IGNORECASE)
    return out


def sanitize(text: str) -> str:
    text = _CODEY.sub("[code omitted]", text or "")
    text = _redact_secrets_only(text)
    text = _scrub_host_identifiers(text, scrub_active_user=False)
    text = "".join(ch for ch in text if ch in "\n\t" or ord(ch) >= 32)
    if len(text) > MAX_LEN:
        text = text[: MAX_LEN - 3] + "..."
    return text


def sanitize_error_text(text: str) -> str:
    """Scrub secrets, host paths, usernames, hostnames, and tracebacks from error text."""
    out = _redact_secrets_only(str(text or ""))
    out = _scrub_host_identifiers(out, scrub_active_user=True)
    out = " ".join(out.split())
    if len(out) > 240:
        out = out[:237] + "..."
    return out


def format_error_reply(
    exc: BaseException,
    *,
    code: str = "bridge_error",
    log_path: Path | None = None,
) -> str:
    """Log secret-masked structured diagnostics locally and return a concise safe Telegram error reply."""
    safe_code = re.sub(r"[^a-z0-9_.-]+", "_", str(code or "bridge_error").strip().lower()) or "bridge_error"
    exc_type = type(exc).__name__
    diag_record = {
        "ts": time.time(),
        "code": safe_code,
        "exc_type": exc_type,
        "message": _redact_secrets_only(str(exc)),
        "traceback": _redact_secrets_only("".join(traceback.format_exception(type(exc), exc, exc.__traceback__))),
    }
    try:
        target_log = log_path if log_path is not None else (state_dir() / "bridge-errors.jsonl")
        target_log.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(str(target_log), os.O_CREAT | os.O_APPEND | os.O_WRONLY, 0o600)
        try:
            os.write(fd, (json.dumps(diag_record, ensure_ascii=False) + "\n").encode("utf-8"))
        finally:
            os.close(fd)
    except OSError:
        pass
    print(json.dumps({"event": "bridge_error", "code": safe_code, "exc_type": exc_type}), file=sys.stderr)
    safe_summary = sanitize_error_text(str(exc))
    if safe_summary:
        return sanitize(f"Bridge error [{safe_code}] ({exc_type}): {safe_summary}")
    return sanitize(f"Bridge error [{safe_code}] ({exc_type}); please retry.")


def state_dir() -> Path:
    d = Path(os.environ.get("BRIDGE_STATE_DIR", str(Path.home() / ".local/state/agent-bridge")))
    for sub in ("outbox", "approvals/pending", "approvals/sent", "approvals/decided"):
        (d / sub).mkdir(parents=True, exist_ok=True)
    return d


def allowed_chat_id() -> str:
    v = os.environ.get("TELEGRAM_ALLOWED_CHAT_ID", "").strip()
    if not v:
        raise SystemExit("TELEGRAM_ALLOWED_CHAT_ID is not set")
    return v


def is_allowed(chat_id) -> bool:
    return str(chat_id) == allowed_chat_id()


class Telegram:
    def __init__(self):
        self.dry_run = os.environ.get("BRIDGE_DRY_RUN") == "1"
        self.token = os.environ.get("TELEGRAM_BOT_TOKEN", "")
        if not self.token and not self.dry_run:
            raise SystemExit("TELEGRAM_BOT_TOKEN is not set")

    def call(self, method: str, params: dict, timeout: float = 60) -> dict:
        if self.dry_run:
            print(json.dumps({"dry_run": method, "params": params}, ensure_ascii=False))
            return {"ok": True, "result": []}
        data = urllib.parse.urlencode(
            {k: (json.dumps(v) if isinstance(v, (dict, list)) else v) for k, v in params.items()}
        ).encode()
        req = urllib.request.Request(f"{API}/bot{self.token}/{method}", data=data)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return json.loads(r.read().decode())
        except urllib.error.HTTPError as e:
            # never echo the URL (it contains the token)
            return {"ok": False, "error_code": e.code}
        except (urllib.error.URLError, TimeoutError, OSError) as e:
            return {"ok": False, "error": type(e).__name__}

    def send(self, text: str, buttons: list | None = None) -> dict:
        p = {"chat_id": allowed_chat_id(), "text": sanitize(text), "disable_web_page_preview": "true"}
        if buttons:
            p["reply_markup"] = {"inline_keyboard": [buttons]}
        return self.call("sendMessage", p)

    def send_llm(self, text: str, *, show_think: bool = False, auth_header: str = "") -> list[dict]:
        """Dedicated 4,096-char LLM reply sender: redacts secrets/auth header and sends all chunks."""
        mod = _load_llm_module()
        if mod is not None and hasattr(mod, "format_llm_reply_chunks"):
            chunks = mod.format_llm_reply_chunks(text, show_think=show_think, auth_header=auth_header)
        else:
            clean = sanitize(text)
            if auth_header:
                clean = clean.replace(auth_header, "[redacted]")
            chunks = [clean[i : i + 4096] for i in range(0, max(1, len(clean)), 4096)]
        return [
            self.call("sendMessage", {"chat_id": allowed_chat_id(), "text": ch, "disable_web_page_preview": "true"})
            for ch in chunks
        ]


def _atomic_write(path: Path, obj: dict) -> None:
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(obj, ensure_ascii=False))
    tmp.replace(path)


def notify(text: str) -> Path:
    """Queue a status line for the daemon to send. Safe to call from hooks."""
    d = state_dir() / "outbox"
    p = d / f"{time.time_ns()}.json"
    _atomic_write(p, {"text": sanitize(text), "ts": time.time()})
    return p


def request_approval(req_id: str, text: str, family: str = "") -> Path:
    if not re.fullmatch(r"[A-Za-z0-9_.-]{1,48}", req_id):
        raise SystemExit("id must match [A-Za-z0-9_.-]{1,48}")
    p = state_dir() / "approvals/pending" / f"{req_id}.json"
    _atomic_write(p, {"id": req_id, "text": sanitize(text), "family": family, "ts": time.time()})
    return p


def read_decision(req_id: str) -> dict | None:
    p = state_dir() / "approvals/decided" / f"{req_id}.json"
    return json.loads(p.read_text()) if p.exists() else None


def status_text() -> str:
    d = state_dir()
    lines = ["Agent host status"]
    sd = Path(os.environ.get("AGENT_STATUS_DIR", str(d / "chiefs")))
    if sd.is_dir():
        for f in sorted(sd.glob("*.json")):
            try:
                s = json.loads(f.read_text())
                age = int(time.time() - float(s.get("ts", 0)))
                lines.append(f"{f.stem}: {s.get('state', '?')} ({age}s ago) {s.get('msg', '')}")
            except (ValueError, OSError):
                lines.append(f"{f.stem}: unreadable")
    pend = len(list((d / "approvals/pending").glob("*.json"))) + len(list((d / "approvals/sent").glob("*.json")))
    lines.append(f"pending approvals: {pend}")
    return "\n".join(lines)


def flush_outbox(tg: Telegram) -> int:
    n = 0
    for f in sorted((state_dir() / "outbox").glob("*.json")):
        try:
            text = json.loads(f.read_text()).get("text", "")
        except (ValueError, OSError):
            f.unlink(missing_ok=True)
            continue
        if tg.send(text).get("ok"):
            f.unlink(missing_ok=True)
            n += 1
        else:
            break  # retry next loop
    return n


def post_pending_approvals(tg: Telegram) -> None:
    d = state_dir()
    for f in sorted((d / "approvals/pending").glob("*.json")):
        req = json.loads(f.read_text())
        rid = req["id"]
        buttons = [
            {"text": "Onayla", "callback_data": f"ok:{rid}"},
            {"text": "Reddet", "callback_data": f"no:{rid}"},
        ]
        label = f"Approval request {rid}" + (f" [{req['family']}]" if req.get("family") else "")
        if tg.send(f"{label}\n{req.get('text', '')}", buttons).get("ok"):
            f.replace(d / "approvals/sent" / f.name)


def expire_approvals(now: float | None = None) -> None:
    ttl = int(os.environ.get("BRIDGE_APPROVAL_TTL_SEC", "3600"))
    now = now or time.time()
    d = state_dir()
    for f in (d / "approvals/sent").glob("*.json"):
        req = json.loads(f.read_text())
        if now - float(req.get("ts", now)) > ttl:
            _atomic_write(d / "approvals/decided" / f.name,
                          {"id": req["id"], "decision": "expired", "by": "ttl", "ts": now})
            f.unlink(missing_ok=True)


def handle_update(tg: Telegram, upd: dict, llm_controller=None) -> None:
    d = state_dir()
    if "callback_query" in upd:
        cq = upd["callback_query"]
        chat = (cq.get("message") or {}).get("chat", {}).get("id")
        frm = (cq.get("from") or {}).get("id")
        if not (is_allowed(chat) and is_allowed(frm)):
            return  # silently ignore anyone else
        m = re.fullmatch(r"(ok|no):([A-Za-z0-9_.-]{1,48})", cq.get("data") or "")
        if not m:
            return
        verdict = "approved" if m.group(1) == "ok" else "rejected"
        rid = m.group(2)
        sent = d / "approvals/sent" / f"{rid}.json"
        if sent.exists():
            _atomic_write(d / "approvals/decided" / f"{rid}.json",
                          {"id": rid, "decision": verdict, "by": "telegram", "ts": time.time()})
            sent.unlink(missing_ok=True)
            tg.call("answerCallbackQuery", {"callback_query_id": cq.get("id"), "text": verdict})
            tg.send(f"{rid}: {verdict}")
        else:
            tg.call("answerCallbackQuery", {"callback_query_id": cq.get("id"), "text": "no longer pending"})
        return
    msg = upd.get("message") or {}
    chat = (msg.get("chat") or {}).get("id")
    if not is_allowed(chat):
        return
    text = (msg.get("text") or "").strip()
    cmd = text.split(" ", 1)[0].split("@")[0].lower()
    if cmd in ("/llm_on", "/llm", "/llm_off", "/llm_status", "/think"):
        if llm_controller is None:
            tg.send("LLM unavailable")
        else:
            try:
                llm_controller.handle_command(str(chat), text)
            except Exception as exc:
                tg.send(format_error_reply(exc, code="llm_command_error"))
    elif text.split("@")[0] in ("/status", "/durum"):
        tg.send(status_text())
    elif text.split("@")[0] in ("/start", "/help"):
        tg.send("Commands: /status, /llm_on, /llm, /llm_off, /llm_status, /think. Approvals arrive with Onayla / Reddet buttons. Gates A/B stay in the Grok chat.")
    elif text and not text.startswith("/") and llm_controller is not None:
        try:
            llm_controller.handle_command(str(chat), text)
        except Exception as exc:
            print(f"update error: {type(exc).__name__}", file=sys.stderr)
            tg.send(f"LLM bridge error ({type(exc).__name__}); please retry.")


def _connect_temporal_client():
    """Connect to Temporal (namespace agentops) using TEMPORAL_ADDRESS env var."""
    import asyncio
    from temporalio.client import Client

    addr = os.environ.get("TEMPORAL_ADDRESS", "127.0.0.1:7233")
    ns = os.environ.get("TEMPORAL_NAMESPACE", "agentops")
    return asyncio.run(Client.connect(addr, namespace=ns))


def build_default_llm_controller(tg: Telegram, temporal_client=None):
    """Build default owner-only Colab LLM controller auto-connecting Temporal (agentops); fail-closed on /llm_on if down."""
    mod = _load_llm_module()
    if mod is None:
        return None

    client = temporal_client
    if client is None:
        try:
            client = _connect_temporal_client()
        except Exception as exc:
            print(f"temporal connect failed: {type(exc).__name__}", file=sys.stderr)
            client = None

    cli = mod.RealColabLLMCli()
    ledger = mod.DailyUnitLedger(state_dir() / "daily_units.json")
    wf_bridge = mod.TemporalColabLLMBridge(client) if client is not None else None
    holder: dict = {}

    def _query(prompt: str, auth: str) -> str:
        sid = holder["ctrl"].active_session or ""
        return cli.query_via_exec(sid, prompt, auth)

    ctrl = mod.TelegramColabLLMController(
        owner_chat_id=allowed_chat_id(),
        colab=cli,
        sender=lambda _cid, txt: tg.send_llm(txt),
        llm_querier=_query,
        workflow_bridge=wf_bridge,
        require_workflow_bridge=True,
        daily_ledger=ledger,
        prompt_queue=mod.DurablePromptQueue(state_dir() / "llm_queue.json"),
        health_checker=cli.check_health,
    )
    holder["ctrl"] = ctrl
    return ctrl


def run() -> None:
    tg = Telegram()
    llm_ctrl = build_default_llm_controller(tg)
    if llm_ctrl is not None and not tg.dry_run:
        llm_ctrl.resume_pending_queue()
    offset_file = state_dir() / "offset"
    offset = int(offset_file.read_text().strip() or 0) if offset_file.exists() else 0
    poll = int(os.environ.get("BRIDGE_POLL_TIMEOUT_SEC", "50"))
    while True:
        flush_outbox(tg)
        post_pending_approvals(tg)
        expire_approvals()
        if llm_ctrl is not None:
            llm_ctrl.check_idle_timeout()
        res = tg.call("getUpdates", {"offset": offset, "timeout": poll,
                                     "allowed_updates": ["message", "callback_query"]}, timeout=poll + 15)
        if not res.get("ok"):
            time.sleep(5)
            continue
        for upd in res.get("result", []):
            offset = max(offset, int(upd["update_id"]) + 1)
            try:
                handle_update(tg, upd, llm_controller=llm_ctrl)
            except Exception as e:  # keep the daemon alive; no payload in logs
                print(f"update error: {type(e).__name__}", file=sys.stderr)
        offset_file.write_text(str(offset))
        if tg.dry_run:
            return


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("run")
    n = sub.add_parser("notify"); n.add_argument("text")
    r = sub.add_parser("request"); r.add_argument("--id", required=True); r.add_argument("--text", required=True)
    r.add_argument("--family", default="")
    dd = sub.add_parser("decision"); dd.add_argument("id")
    sub.add_parser("status")
    a = ap.parse_args(argv)
    if a.cmd == "run":
        run()
    elif a.cmd == "notify":
        notify(a.text)
    elif a.cmd == "request":
        request_approval(a.id, a.text, a.family)
    elif a.cmd == "decision":
        d = read_decision(a.id)
        print(json.dumps(d) if d else json.dumps({"id": a.id, "decision": "pending"}))
        return 0 if d else 3
    elif a.cmd == "status":
        print(status_text())
    return 0


if __name__ == "__main__":
    sys.exit(main())

