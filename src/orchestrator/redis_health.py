"""Health check for the VM Redis service (PLT-180 / UC-PLT-76).

Enforces explicit positive timeout (RULE-CONC-02) and never leaks passwords in
return payloads or logs (RULE-SEC-01).
"""
from __future__ import annotations

import pathlib
import socket
import urllib.parse
from typing import Any


def _sanitize(msg: str, password: str) -> str:
    out = str(msg or "")
    if password and password in out:
        out = out.replace(password, "[REDACTED]")
    return out


def check(*, url: str, password_file: str, timeout_s: float = 3.0) -> dict[str, Any]:
    """Check Redis health via AUTH + PING with explicit positive timeout."""
    eff_timeout = float(timeout_s)
    if eff_timeout <= 0 or eff_timeout > 60.0:
        return {"ok": False, "reason": "invalid_timeout"}

    pw_path = pathlib.Path(str(password_file or ""))
    if not pw_path.is_file():
        return {"ok": False, "reason": "missing_password_file"}
    password = pw_path.read_text(encoding="utf-8").strip()
    if not password:
        return {"ok": False, "reason": "empty_password"}

    parsed = urllib.parse.urlparse(str(url or ""))
    host = parsed.hostname or "127.0.0.1"
    port = int(parsed.port or 6379)

    try:
        with socket.create_connection((host, port), timeout=eff_timeout) as sock:
            sock.settimeout(eff_timeout)
            payload = f"AUTH {password}\r\nPING\r\n".encode("utf-8")
            sock.sendall(payload)
            reply = sock.recv(4096).decode("utf-8", errors="replace")
        if "+PONG" in reply:
            return {"ok": True, "reason": "ok"}
        return {"ok": False, "reason": _sanitize(f"unexpected_reply: {reply.strip()[:80]}", password)}
    except Exception as exc:
        return {"ok": False, "reason": _sanitize(f"{type(exc).__name__}: {exc}", password)}
