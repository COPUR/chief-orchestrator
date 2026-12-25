"""Unit tests for orchestrator.ops_platform.http_client (PLT-178)."""

from __future__ import annotations

import email.message
import io
import json
import urllib.error
import urllib.request
import pytest

from orchestrator.ops_platform import http_client as HC


class _Resp:
    def __init__(self, status: int, body: dict):
        self.status = status
        self.headers = {}
        self._raw = json.dumps(body).encode()

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def read(self):
        return self._raw


class _Clk:
    def __init__(self):
        self.t = 100.0

    def monotonic(self):
        return self.t

    def sleep(self, s):
        self.t += s

    def jitter(self):
        return 0.5


def test_parse_retry_after_variants():
    assert HC.parse_retry_after(None) is None
    assert HC.parse_retry_after({"Retry-After": ""}) is None
    assert HC.parse_retry_after({"Retry-After": "not-a-date"}) is None
    assert HC.parse_retry_after({"Retry-After": "Wed, 21 Oct 2015 07:28:00 GMT"}) == 0.0
    assert HC.parse_retry_after({"retry-after": "12"}) == 12.0


def test_default_kaneo_transport_ok_and_http_error(monkeypatch):
    monkeypatch.setattr(urllib.request, "urlopen", lambda req, timeout=10: _Resp(200, {"ok": True}))
    code, _hdrs, data = HC.default_kaneo_transport("GET", "http://kaneo.invalid/x", {}, 5.0)
    assert code == 200 and data == {"ok": True}

    def err_open(req, timeout=10):
        raise urllib.error.HTTPError(req.full_url, 429, "rate", email.message.Message(), io.BytesIO(b"{}"))

    monkeypatch.setattr(urllib.request, "urlopen", err_open)
    code2, _h2, _d2 = HC.default_kaneo_transport("GET", "http://kaneo.invalid/x", {}, 5.0)
    assert code2 == 429


def test_kaneo_get_resilient_cache_and_non_retryable_500():
    HC.reset_ops_http_state()
    clk = _Clk()
    cache = {"http://kaneo.invalid/cached": {"v": 1}}
    data, n = HC.kaneo_get_resilient(
        "http://kaneo.invalid/cached", {}, transport=lambda *a: (200, {}, {}), clock=clk, cache=cache
    )
    assert data == {"v": 1} and n == 0

    with pytest.raises(HC.UpstreamUnavailableError):
        HC.kaneo_get_resilient(
            "http://kaneo.invalid/boom",
            {},
            transport=lambda *a: (500, {}, {}),
            clock=clk,
            breaker_threshold=1,
        )
