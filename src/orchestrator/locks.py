"""UC-PLT-77 / PLT-FS-28 / PLT-F122: Distributed lock with monotonic fencing tokens.

Backed by Redis via atomic Lua scripts (EVAL) over explicit-timeout TCP sockets
(RULE-CONC-02/04/05, RULE-REDIS-01..02, RULE-SEC-01).
"""
from __future__ import annotations

import contextlib
import dataclasses
import json
import os
import pathlib
import socket
import threading
import time
import urllib.parse
import uuid
from typing import Any, Iterator


class LockError(RuntimeError):
    """Base error for distributed lock failures."""


class LockBusy(LockError):
    """Raised when a lock is held by another owner and wait_s elapsed."""


class LockUnavailable(LockError):
    """Raised when the Redis backend is unreachable or authentication fails."""


class StaleToken(LockError):
    """Raised when a fencing token is older than the highest issued token for the resource."""


@dataclasses.dataclass(frozen=True)
class Lease:
    resource: str
    owner: str
    token: int
    nonce: str

    @property
    def holder_val(self) -> str:
        return f"{self.owner}:{self.nonce}:{self.token}"


class _Resources:
    def approvals(self) -> str:
        return "approvals"

    def order_file(self, card_key: str) -> str:
        return f"order:{card_key}"

    def kaneo_status(self, card_key: str) -> str:
        return f"kaneo-status:{card_key}"

    def worktree(self, card_key: str) -> str:
        return f"worktree:{card_key}"

    def family_slot(self, family: str) -> str:
        return f"family:{family}"


resources = _Resources()

_LUA_ACQUIRE = (
    "if redis.call('exists', KEYS[1]) == 0 then "
    "local tok = redis.call('incr', KEYS[2]); "
    "redis.call('set', KEYS[1], ARGV[1] .. ':' .. tok, 'PX', ARGV[2]); "
    "return tok "
    "else return 0 end"
)
_LUA_RELEASE = (
    "if redis.call('get', KEYS[1]) == ARGV[1] then "
    "return redis.call('del', KEYS[1]) "
    "else return 0 end"
)
_LUA_RENEW = (
    "if redis.call('get', KEYS[1]) == ARGV[1] then "
    "return redis.call('pexpire', KEYS[1], ARGV[2]) "
    "else return 0 end"
)
_LUA_CHECK_FENCE = (
    "local cur = tonumber(redis.call('get', KEYS[1]) or '0'); "
    "if tonumber(ARGV[1]) < cur then return 0 else return 1 end"
)


def _encode_resp(*args: Any) -> bytes:
    parts = [f"*{len(args)}\r\n".encode("utf-8")]
    for a in args:
        b = str(a).encode("utf-8")
        parts.append(f"${len(b)}\r\n".encode("utf-8") + b + b"\r\n")
    return b"".join(parts)


def _read_line(buf: bytearray, sock: socket.socket) -> bytes:
    while True:
        idx = buf.find(b"\r\n")
        if idx != -1:
            line = bytes(buf[:idx])
            del buf[: idx + 2]
            return line
        chunk = sock.recv(4096)
        if not chunk:
            raise LockUnavailable("redis connection closed")
        buf.extend(chunk)


def _read_resp(buf: bytearray, sock: socket.socket) -> Any:
    line = _read_line(buf, sock)
    prefix = line[:1]
    body = line[1:]
    if prefix == b"+":
        return body.decode("utf-8", errors="replace")
    if prefix == b":":
        return int(body)
    if prefix == b"-":
        raise LockUnavailable(f"redis error: {body.decode('utf-8', errors='replace')}")
    if prefix == b"$":
        n = int(body)
        if n == -1:
            return None
        while len(buf) < n + 2:
            chunk = sock.recv(4096)
            if not chunk:
                raise LockUnavailable("redis connection closed")
            buf.extend(chunk)
        val = bytes(buf[:n]).decode("utf-8", errors="replace")
        del buf[: n + 2]
        return val
    raise LockUnavailable(f"unexpected redis reply: {line[:32]!r}")


class LockManager:
    """Redis-backed distributed lock manager with monotonic fencing tokens and ttl/3 renewal."""

    def __init__(self, cfg: dict[str, Any]) -> None:
        self.cfg = dict(cfg or {})
        self.enabled = bool(self.cfg.get("enabled", False))
        self.url = str(self.cfg.get("url") or "redis://127.0.0.1:6379/0")
        self.password_file = str(self.cfg.get("password_file") or "")
        self.ttl_s = max(0.5, float(self.cfg.get("ttl_s") or 30.0))
        self.wait_s = max(0.0, float(self.cfg.get("wait_s") or 0.0))
        self.namespace = str(self.cfg.get("namespace") or "orch")
        self.timeout_s = max(0.5, min(10.0, float(self.cfg.get("timeout_s") or 3.0)))

    def _password(self) -> str:
        p = pathlib.Path(self.password_file)
        if not self.password_file or not p.is_file():
            raise LockUnavailable("missing redis password file")
        pw = p.read_text(encoding="utf-8").strip()
        if not pw:
            raise LockUnavailable("empty redis password")
        return pw

    def _exec(self, *cmd: Any) -> Any:
        pw = self._password()
        parsed = urllib.parse.urlparse(self.url)
        host = parsed.hostname or "127.0.0.1"
        port = int(parsed.port or 6379)
        try:
            with socket.create_connection((host, port), timeout=self.timeout_s) as sock:
                sock.settimeout(self.timeout_s)
                buf = bytearray()
                sock.sendall(_encode_resp("AUTH", pw))
                _read_resp(buf, sock)
                sock.sendall(_encode_resp(*cmd))
                return _read_resp(buf, sock)
        except LockUnavailable:
            raise
        except Exception as exc:
            raise LockUnavailable(f"redis unavailable: {type(exc).__name__}") from exc

    def _lock_key(self, resource: str) -> str:
        return f"{self.namespace}:lock:{resource}"

    def _fence_key(self, resource: str) -> str:
        return f"{self.namespace}:fence:{resource}"

    def acquire(self, resource: str, owner: str, wait_s: float | None = None) -> Lease:
        eff_wait = self.wait_s if wait_s is None else max(0.0, float(wait_s))
        deadline = time.monotonic() + eff_wait
        nonce = uuid.uuid4().hex[:12]
        prefix = f"{owner}:{nonce}"
        ttl_ms = max(200, int(self.ttl_s * 1000))
        lkey = self._lock_key(resource)
        fkey = self._fence_key(resource)

        while True:
            tok = int(self._exec("EVAL", _LUA_ACQUIRE, 2, lkey, fkey, prefix, ttl_ms))
            if tok > 0:
                return Lease(resource=resource, owner=owner, token=tok, nonce=nonce)
            if time.monotonic() >= deadline:
                raise LockBusy(f"lock busy: {resource}")
            time.sleep(min(0.1, max(0.01, deadline - time.monotonic())))

    def release(self, lease: Lease) -> bool:
        res = int(self._exec("EVAL", _LUA_RELEASE, 1, self._lock_key(lease.resource), lease.holder_val))
        return res == 1

    def renew(self, lease: Lease) -> bool:
        ttl_ms = max(200, int(self.ttl_s * 1000))
        res = int(self._exec("EVAL", _LUA_RENEW, 1, self._lock_key(lease.resource), lease.holder_val, ttl_ms))
        return res == 1

    def verify_fence(self, lease: Lease) -> bool:
        res = int(self._exec("EVAL", _LUA_CHECK_FENCE, 1, self._fence_key(lease.resource), lease.token))
        return res == 1

    @contextlib.contextmanager
    def hold(self, resource: str, owner: str, wait_s: float | None = None) -> Iterator[Lease]:
        lease = self.acquire(resource, owner, wait_s=wait_s)
        stop_ev = threading.Event()
        interval = max(0.1, self.ttl_s / 3.0)

        def _renew_loop() -> None:
            while not stop_ev.wait(interval):
                try:
                    if not self.renew(lease):
                        break
                except Exception:
                    break

        t = threading.Thread(target=_renew_loop, daemon=True)
        t.start()
        try:
            yield lease
        finally:
            stop_ev.set()
            t.join(timeout=1.0)
            try:
                self.release(lease)
            except Exception:
                pass


def fenced_write_json(manager: LockManager, lease: Lease, path: str | pathlib.Path, data: Any) -> None:
    """Atomically write JSON only if lease.token is still the highest fencing token."""
    if not manager.verify_fence(lease):
        raise StaleToken(f"stale fencing token {lease.token} for {lease.resource}")
    p = pathlib.Path(str(path))
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(p.suffix + f".{lease.token}.tmp")
    tmp.write_text(json.dumps(data, indent=2, sort_keys=True), encoding="utf-8")
    os.replace(tmp, p)


def update_approvals(
    manager: LockManager,
    path: str | pathlib.Path,
    card_key: str,
    record: dict[str, Any],
    owner: str,
) -> dict[str, Any]:
    """Locked read-modify-write of the approvals JSON file."""
    p = pathlib.Path(str(path))
    with manager.hold(resources.approvals(), owner) as lease:
        cur = json.loads(p.read_text(encoding="utf-8")) if p.exists() else {}
        cur[card_key] = record
        fenced_write_json(manager, lease, p, cur)
        return cur
