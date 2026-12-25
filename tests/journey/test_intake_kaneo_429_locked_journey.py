"""Locked journey (EL-143): Kaneo intake bridge resilience to HTTP 429.

Golden principles: RULE-CONC-02 [BLOCKER] (explicit timeout, bounded idempotent
retry with exponential backoff + jitter, circuit breaker) and RULE-DIST-01
[CRITICAL] (honor Retry-After on 429). One card failure or a 429 must not abort
the whole family tick; detail fetches are throttled and cached within a tick.

Locked: never edit, skip, xfail or weaken this file.
"""
import email.message
import io
import json
import random
import time
import urllib.error
from pathlib import Path

import pytest

from orchestrator import config as C
from orchestrator.intake import bridge as B

REPO = Path(__file__).resolve().parents[2]
BASE = "http://kaneo.invalid"


def _cfg(tmp_path):
    cfg = C.load(path=REPO / "config/orchestrator.yaml", env={})
    cfg["worker"]["queue"] = "chief-plt"
    cfg["intake"]["colocate_on"] = "chief-plt"
    secret = tmp_path / "k.env"
    secret.write_text("KANEO_API_KEY=locked-test-key\n")
    cfg.setdefault("vm_dispatch", {})["kaneo_secret_file"] = str(secret)
    cfg["vm_dispatch"]["kaneo_base_url"] = BASE
    return cfg


def _headers(d=None):
    m = email.message.Message()
    for k, v in (d or {}).items():
        m[k] = v
    return m


def _http_error(url, code, headers=None):
    return urllib.error.HTTPError(url, code, "err", _headers(headers), io.BytesIO(b"{}"))


class _Resp:
    def __init__(self, doc):
        self._doc = doc

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def read(self):
        return json.dumps(self._doc).encode()


def _page(tasks):
    return {"data": {"columns": [{"slug": "to-do", "tasks": tasks}]}}


class _Clock:
    def __init__(self):
        self.now = 1000.0
        self.sleeps = []

    def sleep(self, s):
        self.sleeps.append(float(s))
        self.now += float(s)

    def monotonic(self):
        return self.now

    def time(self):
        return self.now


class _Server:
    """Fake Kaneo. plan maps a url predicate to a list of outcomes consumed per call."""

    def __init__(self, handler):
        self.handler = handler
        self.calls = []
        self.timeouts = []

    def __call__(self, req, timeout=None, **kw):
        url = req.full_url
        self.calls.append(url)
        self.timeouts.append(timeout)
        return self.handler(url)


def _list(cfg, server, clock, **kw):
    return B.list_kaneo_todo_cards(cfg, "pid-locked", sleep_fn=clock.sleep, opener=server, **kw)


def _fresh():
    """Reset any module-level breaker/cache state if the implementation exposes a reset hook."""
    for name in ("reset_kaneo_client_state", "reset_intake_http_state"):
        fn = getattr(B, name, None)
        if callable(fn):
            fn()


# 1. RULE-CONC-02: explicit positive timeout on every HTTP call
def test_locked_every_kaneo_call_has_explicit_positive_timeout(tmp_path):
    _fresh()
    cfg = _cfg(tmp_path)
    clock = _Clock()

    def handler(url):
        if "/api/task/tasks/" in url:
            return _Resp(_page([{"id": "a1", "number": 1, "descriptionDeferred": True}]))
        return _Resp({"description": "x"})

    server = _Server(handler)
    _list(cfg, server, clock)
    assert len(server.calls) >= 2
    for t in server.timeouts:
        assert isinstance(t, (int, float)) and 0 < t <= 60, f"missing or unbounded timeout: {t!r}"


# 2. RULE-DIST-01: honor Retry-After on 429
def test_locked_429_honors_retry_after_header(tmp_path):
    _fresh()
    cfg = _cfg(tmp_path)
    clock = _Clock()
    state = {"n": 0}

    def handler(url):
        state["n"] += 1
        if state["n"] == 1:
            raise _http_error(url, 429, {"Retry-After": "7"})
        return _Resp(_page([{"id": "b1", "number": 1}]))

    tasks = _list(cfg, _Server(handler), clock)
    assert len(tasks) == 1
    assert clock.sleeps, "no wait after 429"
    assert clock.sleeps[0] >= 7.0, f"Retry-After 7 ignored, waited {clock.sleeps}"


# 3. RULE-CONC-02: bounded retry with exponential backoff + jitter (not the fixed 1/2/4 sequence)
def test_locked_429_retry_is_bounded_and_jittered(tmp_path, monkeypatch):
    _fresh()
    cfg = _cfg(tmp_path)
    sequences = []
    for seed in range(6):
        random.seed(seed)
        monkeypatch.setattr(random, "uniform", lambda a, b, s=seed: a + (b - a) * ((s + 1) / 7.0))
        monkeypatch.setattr(random, "random", lambda s=seed: (s + 1) / 7.0)
        clock = _Clock()
        calls = {"n": 0}

        def handler(url):
            calls["n"] += 1
            raise _http_error(url, 429)

        try:
            _list(cfg, _Server(handler), clock)
        except Exception:
            pass
        assert calls["n"] <= 6, f"retry not bounded: {calls['n']} attempts"
        sequences.append(tuple(round(s, 6) for s in clock.sleeps))
    assert len(set(sequences)) > 1, f"backoff has no jitter: {sequences}"
    assert all(seq != (1.0, 2.0, 4.0) for seq in sequences), f"fixed 1/2/4 backoff without jitter: {sequences}"


# 4. RULE-CONC-02: circuit breaker stops hammering a failing dependency, then probes after cooldown
def test_locked_circuit_breaker_opens_and_half_opens(tmp_path, monkeypatch):
    _fresh()
    cfg = _cfg(tmp_path)
    clock = _Clock()
    monkeypatch.setattr(time, "monotonic", clock.monotonic)
    monkeypatch.setattr(time, "time", clock.time)
    monkeypatch.setattr(time, "sleep", clock.sleep)

    def down(url):
        raise _http_error(url, 503)

    server = _Server(down)
    for _ in range(6):
        try:
            _list(cfg, server, clock)
        except Exception:
            pass
    before = len(server.calls)
    try:
        _list(cfg, server, clock)
    except Exception:
        pass
    assert len(server.calls) == before, "circuit breaker did not open: calls still reach a failing dependency"

    clock.now += 3600.0
    ok = _Server(lambda url: _Resp(_page([{"id": "c1", "number": 1}])))
    tasks = _list(cfg, ok, clock)
    assert ok.calls, "circuit breaker never half-opens after cooldown"
    assert len(tasks) == 1


# 5. One family's 429 must not abort the whole tick: other families still processed
def test_locked_family_429_does_not_abort_whole_tick(tmp_path, monkeypatch):
    _fresh()
    cfg = _cfg(tmp_path)
    seen = []

    def lister(proj):
        seen.append(proj)
        if len(seen) == 1:
            raise _http_error(BASE + "/api/task/tasks/x", 429)
        return []

    res = B.poll_once(
        cfg,
        kaneo_list_fn=lister,
        signaller=lambda *a: None,
        dedupe_file=tmp_path / "dedupe.json",
        failures_file=tmp_path / "fails.json",
        orders_dir=tmp_path / "orders",
        approvals_file=tmp_path / "approvals.json",
    )
    families = B.families_from_config(cfg)
    assert len(seen) == len(families), f"tick aborted after a family 429: visited {seen}"
    assert res.get("polled") is True


# 6. One card's detail failure must not abort the family listing; card retried next tick
def test_locked_card_detail_failure_skips_card_and_continues(tmp_path):
    _fresh()
    cfg = _cfg(tmp_path)
    clock = _Clock()
    bad_calls = {"n": 0}

    def handler(url):
        if "/api/task/tasks/" in url:
            return _Resp(_page([
                {"id": "bad", "number": 1, "descriptionDeferred": True},
                {"id": "good", "number": 2, "descriptionDeferred": True},
            ]))
        if url.endswith("/api/task/bad"):
            bad_calls["n"] += 1
            raise _http_error(url, 429)
        return _Resp({"description": "good description"})

    server = _Server(handler)
    tasks = _list(cfg, server, clock)
    ids = {str(t.get("id")) for t in tasks}
    assert "good" in ids, f"a failing card detail aborted the family listing: {ids}"
    good = next(t for t in tasks if str(t.get("id")) == "good")
    assert good.get("description") == "good description"


# 7. Detail fetches throttled within a tick
def test_locked_detail_fetches_are_throttled_within_tick(tmp_path, monkeypatch):
    _fresh()
    cfg = _cfg(tmp_path)
    clock = _Clock()
    monkeypatch.setattr(time, "sleep", clock.sleep)
    monkeypatch.setattr(time, "monotonic", clock.monotonic)
    stamps = []

    def handler(url):
        if "/api/task/tasks/" in url:
            return _Resp(_page([{"id": f"d{i}", "number": i, "descriptionDeferred": True} for i in range(6)]))
        stamps.append(clock.now)
        return _Resp({"description": "d"})

    _list(cfg, _Server(handler), clock)
    assert len(stamps) == 6
    gaps = [b - a for a, b in zip(stamps, stamps[1:])]
    assert all(g >= 0.2 for g in gaps), f"detail fetches not throttled within a tick: gaps {gaps}"


# 8. Detail fetches cached within a tick: the same deferred card seen for several families in one poll tick -> one detail GET
def test_locked_detail_fetches_are_cached_within_tick(tmp_path, monkeypatch):
    _fresh()
    cfg = _cfg(tmp_path)
    clock = _Clock()
    monkeypatch.setattr(time, "sleep", clock.sleep)
    monkeypatch.setattr(time, "monotonic", clock.monotonic)
    detail = {"n": 0}

    def handler(url):
        if "/api/task/tasks/" in url:
            return _Resp(_page([{"id": "shared-1", "number": 1, "descriptionDeferred": True}]))
        detail["n"] += 1
        return _Resp({"description": "No mapping section here."})

    server = _Server(handler)
    orig = B.list_kaneo_todo_cards

    def injected(c, pid, **kw):
        kw["opener"] = server
        kw["sleep_fn"] = clock.sleep
        return orig(c, pid, **kw)

    monkeypatch.setattr(B, "list_kaneo_todo_cards", injected)
    families = B.families_from_config(cfg)
    B.poll_once(
        cfg,
        signaller=lambda *a: None,
        dedupe_file=tmp_path / "dedupe.json",
        failures_file=tmp_path / "fails.json",
        orders_dir=tmp_path / "orders",
        approvals_file=tmp_path / "approvals.json",
    )
    assert len(families) >= 2
    assert detail["n"] >= 1, "detail was never fetched"
    assert detail["n"] == 1, f"same card detail fetched {detail['n']} times within one tick instead of using a cache"
