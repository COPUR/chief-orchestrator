"""Shared Telegram sender with a DNS fallback (stdlib only).

Used by the 15-minute status report, the Temporal VM health monitor and the
standalone systemd watchdog. When the system resolver cannot resolve
api.telegram.org (as on 30 Dec 2026, when the local resolvers stopped answering
for that name only), the sender resolves the name directly against public DNS
(1.1.1.1, then 8.8.8.8) over UDP, connects to the resolved IP and keeps TLS SNI
and certificate verification on the real host name, with the correct Host header.
Transient failures are retried with backoff.

Consecutive delivery failures are counted in a caller-provided state directory.
When the count reaches 2, one alert is sent through the fallback path, and every
failure is appended to telegram-send-failures.jsonl in that directory.

No secret (bot token, chat id) is ever returned or written.
"""
from __future__ import annotations

import datetime as dt
import http.client
import json
import os
import socket
import ssl
import struct
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Callable

TELEGRAM_HOST = "api.telegram.org"
PUBLIC_RESOLVERS = ("1.1.1.1", "8.8.8.8")
BACKOFF_SECONDS = (1.0, 3.0)
ALERT_AFTER = 2
FAILURE_LOG = "telegram-send-failures.jsonl"
FAILURE_STATE = "telegram-send-state.json"


class DeliveryError(RuntimeError):
    """Delivery failed; the message never contains the request URL or token."""


# ------------------------------------------------------------------ DNS fallback

def _dns_query_a(name: str, server: str, timeout: float = 3.0) -> list[str]:
    """Minimal stdlib DNS A lookup against one resolver (UDP/53)."""
    tid = os.urandom(2)
    header = tid + struct.pack(">HHHHH", 0x0100, 1, 0, 0, 0)
    qname = b"".join(bytes([len(p)]) + p.encode("ascii") for p in name.rstrip(".").split(".")) + b"\x00"
    packet = header + qname + struct.pack(">HH", 1, 1)
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        sock.settimeout(timeout)
        sock.sendto(packet, (server, 53))
        data, _ = sock.recvfrom(4096)
    finally:
        sock.close()
    if len(data) < 12 or data[:2] != tid:
        return []
    flags = struct.unpack(">H", data[2:4])[0]
    qd, an = struct.unpack(">HH", data[4:8])
    if flags & 0x000F:  # rcode != 0
        return []

    def skip_name(off: int) -> int:
        while True:
            ln = data[off]
            if ln == 0:
                return off + 1
            if ln & 0xC0 == 0xC0:
                return off + 2
            off += ln + 1

    off = 12
    for _ in range(qd):
        off = skip_name(off) + 4
    ips: list[str] = []
    for _ in range(an):
        off = skip_name(off)
        rtype, _rclass, _ttl, rdlen = struct.unpack(">HHIH", data[off:off + 10])
        off += 10
        if rtype == 1 and rdlen == 4:
            ips.append(socket.inet_ntoa(data[off:off + 4]))
        off += rdlen
    return ips


def resolve_public(name: str = TELEGRAM_HOST, resolvers: tuple[str, ...] = PUBLIC_RESOLVERS,
                   query: Callable[[str, str], list[str]] | None = None) -> list[str]:
    q = query or (lambda n, s: _dns_query_a(n, s))
    for server in resolvers:
        try:
            ips = q(name, server)
        except Exception:  # noqa: BLE001
            ips = []
        if ips:
            return ips
    return []


def system_resolves(name: str = TELEGRAM_HOST) -> bool:
    try:
        socket.getaddrinfo(name, 443, proto=socket.IPPROTO_TCP)
        return True
    except OSError:
        return False


class _SNIHTTPSConnection(http.client.HTTPSConnection):
    """Connect to a fixed IP while keeping SNI, certificate hostname check and Host header."""

    def __init__(self, host: str, ip: str, timeout: float, context: ssl.SSLContext):
        super().__init__(host, 443, timeout=timeout, context=context)
        self._ip = ip

    def connect(self) -> None:
        sock = socket.create_connection((self._ip, 443), self.timeout)
        self.sock = self._context.wrap_socket(sock, server_hostname=self.host)


def _post_via_ip(ip: str, path: str, body: bytes, headers: dict[str, str], timeout: float) -> dict:
    ctx = ssl.create_default_context()
    conn = _SNIHTTPSConnection(TELEGRAM_HOST, ip, timeout, ctx)
    try:
        conn.request("POST", path, body=body, headers={**headers, "Host": TELEGRAM_HOST})
        resp = conn.getresponse()
        raw = resp.read().decode("utf-8", errors="replace")
        if resp.status >= 400:
            raise DeliveryError(f"telegram http {resp.status}")
        return json.loads(raw)
    finally:
        conn.close()


def _post_system(url: str, body: bytes, headers: dict[str, str], timeout: float) -> dict:
    req = urllib.request.Request(url, data=body, headers=headers, method="POST")
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _is_dns_error(exc: BaseException) -> bool:
    reason = getattr(exc, "reason", exc)
    return isinstance(reason, socket.gaierror) or isinstance(exc, socket.gaierror)


# ------------------------------------------------------------------ send

def send_message(
    token: str,
    chat_id: str,
    text: str,
    *,
    timeout: float = 20.0,
    backoff: tuple[float, ...] = BACKOFF_SECONDS,
    sleep: Callable[[float], None] = time.sleep,
    resolver: Callable[[], list[str]] | None = None,
    system_ok: Callable[[], bool] | None = None,
) -> dict[str, Any]:
    """Send one Telegram message. Returns {"ok": True, "message_id", "via"} or raises DeliveryError."""
    if not token or not chat_id:
        raise DeliveryError("telegram configuration missing")
    path = f"/bot{token}/sendMessage"
    url = f"https://{TELEGRAM_HOST}{path}"
    body = urllib.parse.urlencode({"chat_id": chat_id, "text": text,
                                   "disable_web_page_preview": "true"}).encode()
    headers = {"Content-Type": "application/x-www-form-urlencoded"}
    resolve = resolver or (lambda: resolve_public(TELEGRAM_HOST))
    sys_ok = system_ok or (lambda: system_resolves(TELEGRAM_HOST))
    errors: list[str] = []
    attempts = len(backoff) + 1
    for i in range(attempts):
        dns_failed = False
        if sys_ok():
            try:
                res = _post_system(url, body, headers, timeout)
                if res.get("ok"):
                    return {"ok": True, "message_id": (res.get("result") or {}).get("message_id"), "via": "system"}
                errors.append("rejected")
            except urllib.error.HTTPError as e:
                errors.append(f"http{e.code}")
                if 400 <= e.code < 500 and e.code != 429:
                    break
            except Exception as e:  # noqa: BLE001
                dns_failed = _is_dns_error(e)
                errors.append(type(e).__name__)
        else:
            dns_failed = True
            errors.append("system-dns")
        if dns_failed or i > 0:
            for ip in resolve():
                try:
                    res = _post_via_ip(ip, path, body, headers, timeout)
                    if res.get("ok"):
                        return {"ok": True, "message_id": (res.get("result") or {}).get("message_id"),
                                "via": "dns-fallback"}
                    errors.append("rejected-fallback")
                except Exception as e:  # noqa: BLE001
                    errors.append(f"fallback:{type(e).__name__}")
        if i < len(backoff):
            sleep(backoff[i])
    raise DeliveryError("telegram delivery failed (" + ",".join(errors[-4:]) + ")")


def send_via_fallback_only(token: str, chat_id: str, text: str, *, timeout: float = 20.0,
                           resolver: Callable[[], list[str]] | None = None) -> dict[str, Any]:
    resolve = resolver or (lambda: resolve_public(TELEGRAM_HOST))
    path = f"/bot{token}/sendMessage"
    body = urllib.parse.urlencode({"chat_id": chat_id, "text": text,
                                   "disable_web_page_preview": "true"}).encode()
    headers = {"Content-Type": "application/x-www-form-urlencoded"}
    errs = []
    for ip in resolve():
        try:
            res = _post_via_ip(ip, path, body, headers, timeout)
            if res.get("ok"):
                return {"ok": True, "message_id": (res.get("result") or {}).get("message_id"), "via": "dns-fallback"}
        except Exception as e:  # noqa: BLE001
            errs.append(type(e).__name__)
    raise DeliveryError("fallback delivery failed (" + ",".join(errs[-3:]) + ")")


# ------------------------------------------------------------------ failure accounting

def _now_iso() -> str:
    return dt.datetime.now().astimezone().isoformat(timespec="seconds")


def _load(path: Path) -> dict:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        return {}


def _save(path: Path, data: dict) -> None:
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data), encoding="utf-8")
    os.replace(tmp, path)


def record_result(state_dir: str | Path, source: str, ok: bool, error: str | None = None) -> dict:
    """Update the consecutive failure counter for one sender; append failures to the log."""
    d = Path(state_dir)
    d.mkdir(parents=True, exist_ok=True)
    sp = d / FAILURE_STATE
    st = _load(sp)
    src = st.setdefault(source, {"consecutive_failures": 0, "alerted": False})
    if ok:
        src["consecutive_failures"] = 0
        src["alerted"] = False
        src["last_ok_at"] = _now_iso()
    else:
        src["consecutive_failures"] = int(src.get("consecutive_failures") or 0) + 1
        src["last_failure_at"] = _now_iso()
        src["last_error"] = str(error or "")[:200]
        with (d / FAILURE_LOG).open("a", encoding="utf-8") as f:
            f.write(json.dumps({"at": _now_iso(), "source": source, "error": str(error or "")[:200],
                                "consecutive_failures": src["consecutive_failures"]}) + "\n")
    _save(sp, st)
    return dict(src)


def deliver(
    token: str,
    chat_id: str,
    text: str,
    *,
    state_dir: str | Path,
    source: str,
    sender: Callable[..., dict] | None = None,
    fallback_sender: Callable[..., dict] | None = None,
    alert_after: int = ALERT_AFTER,
    **send_kw: Any,
) -> dict[str, Any]:
    """Send, count consecutive failures, and alert through the fallback path after alert_after."""
    snd = sender or send_message
    fb = fallback_sender or send_via_fallback_only
    try:
        res = snd(token, chat_id, text, **send_kw)
    except Exception as exc:  # noqa: BLE001
        err = str(exc) if isinstance(exc, DeliveryError) else type(exc).__name__
        st = record_result(state_dir, source, False, err)
        alert = None
        if st["consecutive_failures"] >= alert_after and not st.get("alerted"):
            msg = (f"UYARI: Telegram gonderimi ust uste {st['consecutive_failures']} kez basarisiz "
                   f"(kaynak: {source}, hata: {err}). Bu uyari DNS yedek yolu uzerinden gonderildi.")
            try:
                a = fb(token, chat_id, msg)
                alert = {"ok": True, "message_id": a.get("message_id")}
                sp = Path(state_dir) / FAILURE_STATE
                full = _load(sp)
                full.setdefault(source, {})["alerted"] = True
                full[source]["alert_message_id"] = a.get("message_id")
                _save(sp, full)
            except Exception as aexc:  # noqa: BLE001
                alert = {"ok": False, "error": str(aexc) if isinstance(aexc, DeliveryError) else type(aexc).__name__}
                with (Path(state_dir) / FAILURE_LOG).open("a", encoding="utf-8") as f:
                    f.write(json.dumps({"at": _now_iso(), "source": source, "alert_failed": alert["error"]}) + "\n")
        return {"ok": False, "error": err, "consecutive_failures": st["consecutive_failures"], "alert": alert}
    record_result(state_dir, source, True)
    return {"ok": True, "message_id": res.get("message_id"), "via": res.get("via")}
