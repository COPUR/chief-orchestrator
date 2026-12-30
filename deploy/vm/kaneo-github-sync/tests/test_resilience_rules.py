"""Golden principles for the HTTP clients.

RULE-CONC-02 [BLOCKER]: explicit timeout on every HTTP call, bounded idempotent retry with
exponential back-off plus jitter, circuit breaker with cool-down after repeated 429/5xx.
RULE-DIST-01: honour Retry-After on 429 (and GitHub secondary-rate-limit 403).
"""
import io, json, os, sys, urllib.error
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import sync


class FakeClock:
    def __init__(self):
        self.t = 0.0
        self.sleeps = []

    def clock(self):
        return self.t

    def sleep(self, s):
        self.sleeps.append(s)
        self.t += s


class FakeResponse(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def patch(monkeypatch, responses):
    calls = []

    def fake_urlopen(req, timeout=None):
        calls.append(timeout)
        r = responses.pop(0)
        if isinstance(r, Exception):
            raise r
        return FakeResponse(json.dumps(r).encode())

    monkeypatch.setattr(sync.urllib.request, "urlopen", fake_urlopen)
    return calls


def http_err(code, headers=None):
    return urllib.error.HTTPError("u", code, "err", headers or {}, None)


def kaneo(fc, **kw):
    return sync.Kaneo("http://kaneo.invalid/api", "k", clock=fc.clock, sleep=fc.sleep, jitter=lambda: 0.5, **kw)


def github(fc, **kw):
    return sync.GitHub("t", clock=fc.clock, sleep=fc.sleep, jitter=lambda: 0.5, **kw)


# ---- RULE-CONC-02: explicit timeout
def test_conc02_kaneo_every_call_has_explicit_timeout(monkeypatch):
    fc = FakeClock()
    calls = patch(monkeypatch, [{"a": 1}, http_err(429), {"b": 2}])
    k = kaneo(fc)
    k.get("/a"); k.get("/b")
    assert len(calls) == 3 and all(isinstance(t, (int, float)) and t > 0 for t in calls)


def test_conc02_github_every_call_has_explicit_timeout(monkeypatch):
    fc = FakeClock()
    calls = patch(monkeypatch, [{"data": {"x": 1}}, http_err(503), {"data": {"y": 2}}])
    g = github(fc)
    g.gql("query{a}"); g.gql("query{b}")
    assert len(calls) == 3 and all(isinstance(t, (int, float)) and t > 0 for t in calls)


# ---- RULE-CONC-02: bounded retry with exponential back-off plus jitter
def test_conc02_kaneo_backoff_is_exponential_with_jitter_and_bounded(monkeypatch):
    fc = FakeClock()
    calls = patch(monkeypatch, [http_err(503) for _ in range(10)])
    try:
        kaneo(fc).get("/a")
    except RuntimeError:
        pass
    else:
        raise AssertionError("expected failure after bounded retries")
    assert len(calls) == sync.Kaneo.MAX_ATTEMPTS  # bounded
    waits = fc.sleeps
    assert len(waits) == sync.Kaneo.MAX_ATTEMPTS - 1
    assert all(b > a for a, b in zip(waits, waits[1:]))  # exponential growth
    assert all(w > 2.0 * (2 ** i) for i, w in enumerate(waits))  # jitter added on top


def test_conc02_github_backoff_is_exponential_with_jitter_and_bounded(monkeypatch):
    fc = FakeClock()
    calls = patch(monkeypatch, [http_err(502) for _ in range(10)])
    try:
        github(fc).gql("query{a}")
    except RuntimeError:
        pass
    else:
        raise AssertionError("expected failure after bounded retries")
    assert len(calls) == sync.GitHub.MAX_ATTEMPTS
    waits = fc.sleeps
    assert all(b > a for a, b in zip(waits, waits[1:]))
    assert all(w > 5.0 * (2 ** i) for i, w in enumerate(waits))


def test_conc02_backoff_jitter_varies_with_random_source():
    assert sync.backoff_delay(1, jitter=lambda: 0.0) != sync.backoff_delay(1, jitter=lambda: 0.9)


# ---- RULE-CONC-02: circuit breaker
def test_conc02_kaneo_circuit_opens_after_repeated_429_and_cools_down(monkeypatch):
    fc = FakeClock()
    calls = patch(monkeypatch, [http_err(429) for _ in range(20)] + [{"ok": 1}])
    k = kaneo(fc, breaker=sync.CircuitBreaker(threshold=3, cooldown=60.0, clock=fc.clock))
    for i in range(3):
        try:
            k.get("/f%d" % i)
        except RuntimeError:
            pass
    assert k.breaker.opened_at is not None
    before = len(calls)
    try:
        k.get("/blocked")
    except sync.CircuitOpen:
        pass
    else:
        raise AssertionError("expected circuit open")
    assert len(calls) == before  # no HTTP call while open
    fc.t += 61  # cool-down elapsed -> half-open probe allowed
    patch(monkeypatch, [{"ok": 1}])
    assert k.get("/probe") == {"ok": 1}
    assert k.breaker.opened_at is None and k.breaker.failures == 0


def test_conc02_github_circuit_opens_after_repeated_403_and_cools_down(monkeypatch):
    fc = FakeClock()
    calls = patch(monkeypatch, [http_err(403, {"Retry-After": "1"}) for _ in range(20)])
    g = github(fc, breaker=sync.CircuitBreaker(threshold=3, cooldown=120.0, clock=fc.clock))
    for _ in range(3):
        try:
            g.gql("query{a}")
        except RuntimeError:
            pass
    assert g.breaker.opened_at is not None
    before = len(calls)
    try:
        g.gql("query{b}")
    except sync.CircuitOpen:
        pass
    else:
        raise AssertionError("expected circuit open")
    assert len(calls) == before
    fc.t += 121
    patch(monkeypatch, [{"data": {"ok": 1}}])
    assert g.gql("query{c}") == {"ok": 1}


def test_conc02_github_rate_limited_graphql_error_counts_toward_breaker(monkeypatch):
    fc = FakeClock()
    patch(monkeypatch, [{"errors": [{"type": "RATE_LIMITED"}]}] * 20)
    g = github(fc, breaker=sync.CircuitBreaker(threshold=5, cooldown=120.0, clock=fc.clock))
    try:
        g.gql("query{a}")
    except RuntimeError:
        pass
    assert g.breaker.opened_at is not None


# ---- RULE-DIST-01: Retry-After
def test_dist01_kaneo_429_waits_retry_after(monkeypatch):
    fc = FakeClock()
    patch(monkeypatch, [http_err(429, {"Retry-After": "42"}), {"ok": 1}])
    assert kaneo(fc).get("/a") == {"ok": 1}
    assert 42 in fc.sleeps


def test_dist01_github_403_secondary_limit_waits_retry_after(monkeypatch):
    fc = FakeClock()
    patch(monkeypatch, [http_err(403, {"Retry-After": "77"}), {"data": {"ok": 1}}])
    assert github(fc).gql("query{a}") == {"ok": 1}
    assert 77 in fc.sleeps


def test_dist01_github_429_waits_retry_after(monkeypatch):
    fc = FakeClock()
    patch(monkeypatch, [http_err(429, {"Retry-After": "9"}), {"data": {"ok": 1}}])
    assert github(fc).gql("query{a}") == {"ok": 1}
    assert 9 in fc.sleeps
