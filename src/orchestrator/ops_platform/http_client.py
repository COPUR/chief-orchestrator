"""Resilient HTTP client helpers for ops_platform (RULE-CONC-02, RULE-DIST-01)."""
from __future__ import annotations

import email.utils
import json
import random
import time
import urllib.error
import urllib.request
from typing import Any, Callable

_STATE: dict[str, Any] = {
    "failures": 0,
    "opened_at": None,
    "last_kaneo_at": None,
}


def reset_ops_http_state() -> None:
    """Clear module-level circuit-breaker and throttle state."""
    _STATE["failures"] = 0
    _STATE["opened_at"] = None
    _STATE["last_kaneo_at"] = None


class CircuitOpenError(RuntimeError):
    """Raised when the ops HTTP circuit breaker is open."""


class UpstreamUnavailableError(RuntimeError):
    """Raised when bounded retries exhaust."""


def parse_retry_after(headers: Any, *, cap_s: float = 900.0) -> float | None:
    if not isinstance(headers, dict):
        return None
    val = None
    for k, v in headers.items():
        if str(k).lower() == "retry-after":
            val = str(v).strip()
            break
    if not val:
        return None
    try:
        return max(0.0, min(cap_s, float(val)))
    except ValueError:
        pass
    try:
        dt_val = email.utils.parsedate_to_datetime(val)
        if dt_val is not None:
            return max(0.0, min(cap_s, dt_val.timestamp() - time.time()))
    except Exception:
        pass
    return None


def default_kaneo_transport(method: str, url: str, headers: dict[str, str], timeout: float) -> tuple[int, dict, Any]:
    req = urllib.request.Request(url, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            return resp.status, dict(resp.headers.items()), json.loads(raw) if raw.strip() else {}
    except urllib.error.HTTPError as exc:
        return exc.code, dict(exc.headers.items()) if exc.headers else {}, {}


def kaneo_get_resilient(
    url: str,
    headers: dict[str, str],
    *,
    transport: Callable[[str, str, dict[str, str], float], tuple[int, dict, Any]],
    clock: Any,
    timeout_s: float = 30.0,
    min_interval_s: float = 1.0,
    max_attempts: int = 5,
    retry_after_cap_s: float = 900.0,
    breaker_threshold: int = 5,
    breaker_cooldown_s: float = 60.0,
    cache: dict[str, Any] | None = None,
) -> tuple[Any, int]:
    """Perform a throttled, cached, retried, circuit-broken GET to Kaneo. Returns (data, http_calls)."""
    if cache is not None and url in cache:
        return cache[url], 0

    mono = getattr(clock, "monotonic", time.monotonic)
    sleep_fn = getattr(clock, "sleep", time.sleep)
    jitter_fn = getattr(clock, "jitter", random.random)

    eff_timeout = max(1.0, min(60.0, float(timeout_s)))
    eff_attempts = max(1, min(6, int(max_attempts)))
    eff_min_gap = max(0.0, float(min_interval_s))

    opened_at = _STATE["opened_at"]
    if opened_at is not None and (float(mono()) - opened_at) < float(breaker_cooldown_s):
        raise CircuitOpenError("kaneo circuit breaker open")

    calls = 0
    for attempt in range(eff_attempts):
        now = float(mono())
        if _STATE["last_kaneo_at"] is not None and eff_min_gap > 0:
            elapsed = now - _STATE["last_kaneo_at"]
            if elapsed < eff_min_gap:
                sleep_fn(eff_min_gap - elapsed)
        calls += 1
        code, hdrs, data = transport("GET", url, headers, eff_timeout)
        _STATE["last_kaneo_at"] = float(mono())

        if 200 <= int(code) < 300:
            _STATE["failures"] = 0
            _STATE["opened_at"] = None
            if cache is not None:
                cache[url] = data
            return data, calls

        if int(code) in (429, 503):
            _STATE["failures"] += 1
            if _STATE["failures"] >= int(breaker_threshold) or opened_at is not None:
                _STATE["opened_at"] = float(mono())
            if attempt + 1 < eff_attempts:
                ra = parse_retry_after(hdrs, cap_s=float(retry_after_cap_s))
                if ra is not None:
                    wait_s = ra
                else:
                    cap = min(60.0, (2.0 ** attempt))
                    wait_s = max(0.05, cap * float(jitter_fn()))
                sleep_fn(wait_s)
                continue
            raise UpstreamUnavailableError(f"kaneo HTTP {code} after {calls} attempts")

        _STATE["failures"] += 1
        if _STATE["failures"] >= int(breaker_threshold):
            _STATE["opened_at"] = float(mono())
        raise UpstreamUnavailableError(f"kaneo HTTP {code}")

    raise UpstreamUnavailableError("kaneo retries exhausted")
