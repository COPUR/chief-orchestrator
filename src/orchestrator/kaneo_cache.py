"""UC-PLT-78 / PLT-FS-29 / PLT-F123: Shared Redis read-through cache & rate limiter for Kaneo.

Provides:
  - build_transport(cfg, service, send, sleep_fn=time.sleep)
  - stats(cfg) -> {"hits": int, "misses": int}
  - CacheUnavailable

API keys are loaded per service from local files and NEVER stored in Redis.
"""
from __future__ import annotations

import hashlib
import json
import pathlib
import socket
import time
import urllib.parse
from typing import Any, Callable


class CacheUnavailable(RuntimeError):
    """Raised when the Redis cache/rate-limiter backend is unreachable or unauthenticated."""


_LUA_BUCKET = (
    "local t = redis.call('time') "
    "local now = tonumber(t[1]) + tonumber(t[2]) / 1000000.0 "
    "local rate = tonumber(ARGV[1]) "
    "local burst = tonumber(ARGV[2]) "
    "local cur = redis.call('hmget', KEYS[1], 'tokens', 'ts') "
    "local tokens = tonumber(cur[1]) "
    "local ts = tonumber(cur[2]) "
    "if not tokens or not ts then tokens = burst; ts = now end "
    "local elapsed = math.max(0.0, now - ts) "
    "tokens = math.min(burst, tokens + elapsed * rate) "
    "if tokens >= 1.0 then "
    "  tokens = tokens - 1.0 "
    "  redis.call('hset', KEYS[1], 'tokens', tostring(tokens), 'ts', tostring(now)) "
    "  redis.call('pexpire', KEYS[1], 60000) "
    "  return 0 "
    "else "
    "  local wait_ms = math.ceil(((1.0 - tokens) / rate) * 1000.0) "
    "  redis.call('hset', KEYS[1], 'tokens', tostring(tokens), 'ts', tostring(now)) "
    "  redis.call('pexpire', KEYS[1], 60000) "
    "  return math.max(1, wait_ms) "
    "end"
)

_LUA_SET_IF_EPOCH = (
    "local cur = tonumber(redis.call('get', KEYS[2]) or '0') "
    "if cur == tonumber(ARGV[2]) then "
    "  redis.call('set', KEYS[1], ARGV[1], 'PX', tonumber(ARGV[3])) "
    "  return 1 "
    "end "
    "return 0"
)

_LUA_INVALIDATE = (
    "redis.call('incr', KEYS[1]) "
    "local ks = redis.call('keys', ARGV[1]) "
    "if #ks > 0 then redis.call('del', unpack(ks)) end "
    "return #ks"
)

_LUA_CHECK_RA = (
    "local t = redis.call('time') "
    "local now_ms = tonumber(t[1]) * 1000 + math.floor(tonumber(t[2]) / 1000) "
    "local until_ms = tonumber(redis.call('get', KEYS[1]) or '0') "
    "if until_ms > now_ms then return until_ms - now_ms else return 0 end"
)

_LUA_SET_RA = (
    "local t = redis.call('time') "
    "local now_ms = tonumber(t[1]) * 1000 + math.floor(tonumber(t[2]) / 1000) "
    "local wait_ms = tonumber(ARGV[1]) "
    "local until_ms = now_ms + wait_ms "
    "local cur = tonumber(redis.call('get', KEYS[1]) or '0') "
    "if until_ms > cur then "
    "  redis.call('set', KEYS[1], tostring(until_ms), 'PX', math.max(1000, wait_ms + 1000)) "
    "end "
    "return until_ms"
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
            raise CacheUnavailable("redis connection closed")
        buf.extend(chunk)


def _read_resp(buf: bytearray, sock: socket.socket) -> Any:
    line = _read_line(buf, sock)
    prefix, body = line[:1], line[1:]
    if prefix == b"+":
        return body.decode("utf-8", errors="replace")
    if prefix == b":":
        return int(body)
    if prefix == b"-":
        raise CacheUnavailable(f"redis error: {body.decode('utf-8', errors='replace')}")
    if prefix == b"$":
        n = int(body)
        if n == -1:
            return None
        while len(buf) < n + 2:
            chunk = sock.recv(4096)
            if not chunk:
                raise CacheUnavailable("redis connection closed")
            buf.extend(chunk)
        val = bytes(buf[:n]).decode("utf-8", errors="replace")
        del buf[: n + 2]
        return val
    raise CacheUnavailable(f"unexpected redis reply: {line[:32]!r}")


class _RedisClient:
    def __init__(self, cfg: dict[str, Any]) -> None:
        self.url = str(cfg.get("url") or "redis://127.0.0.1:6379/0")
        self.password_file = str(cfg.get("password_file") or "")
        self.timeout_s = max(0.5, min(10.0, float(cfg.get("timeout_s") or 3.0)))

    def _password(self) -> str:
        p = pathlib.Path(self.password_file)
        if not self.password_file or not p.is_file():
            raise CacheUnavailable("missing redis password file")
        pw = p.read_text(encoding="utf-8").strip()
        if not pw:
            raise CacheUnavailable("empty redis password")
        return pw

    def exec(self, *cmd: Any) -> Any:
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
        except CacheUnavailable:
            raise
        except Exception as exc:
            raise CacheUnavailable(f"redis unavailable: {type(exc).__name__}") from exc


def _load_service_key(cfg: dict[str, Any], service: str) -> str:
    keys = cfg.get("service_keys") or {}
    if service not in keys:
        raise ValueError(f"unknown kaneo_cache service: {service}")
    p = pathlib.Path(str(keys[service]))
    if not p.is_file():
        raise ValueError(f"missing api key file for service: {service}")
    key = p.read_text(encoding="utf-8").strip()
    if not key:
        raise ValueError(f"empty api key for service: {service}")
    return key


def _parse_ra(headers: Any, cap_s: float) -> float | None:
    if not isinstance(headers, dict):
        return None
    for k, v in headers.items():
        if str(k).lower() == "retry-after":
            try:
                return max(0.0, min(cap_s, float(str(v).strip())))
            except ValueError:
                return None
    return None


def stats(cfg: dict[str, Any]) -> dict[str, int]:
    """Return {"hits": int, "misses": int} for the configured namespace."""
    rc = _RedisClient(cfg)
    ns = str(cfg.get("namespace") or "kaneo")
    hits = int(rc.exec("GET", f"{ns}:stats:hits") or 0)
    misses = int(rc.exec("GET", f"{ns}:stats:misses") or 0)
    return {"hits": hits, "misses": misses}


def build_transport(
    cfg: dict[str, Any],
    service: str,
    send: Callable[[str, str, Any, str], tuple[int, Any, dict]],
    sleep_fn: Callable[[float], None] = time.sleep,
) -> Callable[[str, str, Any], tuple[int, Any]]:
    """Build a cached, single-flight, rate-limited Kaneo transport for a service."""
    rc = _RedisClient(cfg)
    ns = str(cfg.get("namespace") or "kaneo")
    ttl_ms = max(100, int(float(cfg.get("ttl_s") or 30.0) * 1000))
    rate_per_s = max(0.1, float(cfg.get("rate_per_s") or 10.0))
    burst = max(1, int(cfg.get("burst") or 10))
    max_ra = max(0.0, float(cfg.get("max_retry_after_s") or 60.0))

    bucket_key = f"{ns}:bucket"
    epoch_key = f"{ns}:epoch"
    ra_key = f"{ns}:ra:{service}"
    hits_key = f"{ns}:stats:hits"
    misses_key = f"{ns}:stats:misses"

    def _wait_rate_and_ra() -> None:
        while True:
            ra_ms = int(rc.exec("EVAL", _LUA_CHECK_RA, 1, ra_key))
            if ra_ms > 0:
                sleep_fn(ra_ms / 1000.0)
                continue
            wait_ms = int(rc.exec("EVAL", _LUA_BUCKET, 1, bucket_key, rate_per_s, burst))
            if wait_ms <= 0:
                return
            sleep_fn(wait_ms / 1000.0)

    def _call(method: str, path: str, body: Any = None) -> tuple[int, Any]:
        api_key = _load_service_key(cfg, service)
        m = str(method).upper()

        if m != "GET":
            _wait_rate_and_ra()
            status, parsed, hdrs = send(m, path, body, api_key)
            if status == 429:
                ra = _parse_ra(hdrs, max_ra)
                if ra is not None and ra > 0:
                    rc.exec("EVAL", _LUA_SET_RA, 1, ra_key, int(ra * 1000))
            elif 200 <= int(status) < 300:
                rc.exec("EVAL", _LUA_INVALIDATE, 1, epoch_key, f"{ns}:get:*")
            return int(status), parsed

        # GET: read-through cache + single-flight
        phash = hashlib.sha256(path.encode("utf-8")).hexdigest()[:24]
        ckey = f"{ns}:get:{phash}"
        ikey = f"{ns}:inflight:{phash}"

        cached = rc.exec("GET", ckey)
        if cached is not None:
            rc.exec("INCR", hits_key)
            return 200, json.loads(cached)

        # Single-flight coordination
        won = rc.exec("SET", ikey, "1", "NX", "PX", 15000)
        if won is None:
            deadline = time.monotonic() + 15.0
            while time.monotonic() < deadline:
                sleep_fn(0.05)
                cached = rc.exec("GET", ckey)
                if cached is not None:
                    rc.exec("INCR", hits_key)
                    return 200, json.loads(cached)
                if rc.exec("SET", ikey, "1", "NX", "PX", 15000) is not None:
                    break

        try:
            cached = rc.exec("GET", ckey)
            if cached is not None:
                rc.exec("INCR", hits_key)
                return 200, json.loads(cached)

            rc.exec("INCR", misses_key)
            for attempt in range(6):
                epoch_before = int(rc.exec("GET", epoch_key) or 0)
                _wait_rate_and_ra()
                status, parsed, hdrs = send("GET", path, body, api_key)
                if int(status) == 429:
                    ra = _parse_ra(hdrs, max_ra)
                    if ra is not None and ra > 0:
                        rc.exec("EVAL", _LUA_SET_RA, 1, ra_key, int(ra * 1000))
                    if attempt < 5:
                        if ra is not None and ra > 0:
                            sleep_fn(ra)
                        continue
                    return 429, parsed
                if int(status) == 200:
                    rc.exec("EVAL", _LUA_SET_IF_EPOCH, 2, ckey, epoch_key, json.dumps(parsed), epoch_before, ttl_ms)
                return int(status), parsed
            return 429, {}
        finally:
            try:
                rc.exec("DEL", ikey)
            except Exception:
                pass

    return _call
