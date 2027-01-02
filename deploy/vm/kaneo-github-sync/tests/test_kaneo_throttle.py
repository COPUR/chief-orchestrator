"""Kaneo API client: <= 2 requests/second, Retry-After on 429, per-run cache."""
import io, json, os, sys, urllib.error
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import sync


class FakeClock:
    def __init__(self):
        self.t = 1000.0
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


def make_client(monkeypatch, responses, fc, jitter=lambda: 0.0):
    calls = []

    def fake_urlopen(req, timeout=None):
        calls.append((fc.t, req.full_url))
        timeouts.append(timeout)
        fc.t += 0.05  # request itself takes a little time
        r = responses.pop(0)
        if isinstance(r, Exception):
            raise r
        return FakeResponse(json.dumps(r).encode())

    monkeypatch.setattr(sync.urllib.request, "urlopen", fake_urlopen)
    k = sync.Kaneo("http://kaneo.invalid/api", "k", clock=fc.clock, sleep=fc.sleep, jitter=jitter)
    return k, calls


timeouts = []


def test_requests_are_spaced_to_at_most_two_per_second(monkeypatch):
    fc = FakeClock()
    k, calls = make_client(monkeypatch, [{"i": i} for i in range(6)], fc)
    for i in range(6):
        k.get("/p%d" % i)
    times = [t for t, _ in calls]
    gaps = [b - a for a, b in zip(times, times[1:])]
    assert all(g >= 0.5 - 1e-9 for g in gaps), gaps
    assert sync.Kaneo.MIN_INTERVAL >= 0.5


def test_429_honours_retry_after_then_succeeds(monkeypatch):
    fc = FakeClock()
    err = urllib.error.HTTPError("http://kaneo.invalid/api/x", 429, "Too Many Requests", {"Retry-After": "7"}, None)
    k, calls = make_client(monkeypatch, [err, {"ok": True}], fc)
    assert k.get("/x") == {"ok": True}
    assert 7 in fc.sleeps
    assert len(calls) == 2


def test_429_without_retry_after_backs_off(monkeypatch):
    fc = FakeClock()
    err1 = urllib.error.HTTPError("u", 429, "Too Many Requests", {}, None)
    err2 = urllib.error.HTTPError("u", 429, "Too Many Requests", {}, None)
    k, calls = make_client(monkeypatch, [err1, err2, {"ok": 1}], fc)
    assert k.get("/y") == {"ok": 1}
    waits = [s for s in fc.sleeps if s >= 2]
    assert waits == [2, 4]  # exponential back-off (jitter fixed to 0)
    assert waits[1] > waits[0]


def test_same_path_is_cached_within_a_run(monkeypatch):
    fc = FakeClock()
    k, calls = make_client(monkeypatch, [{"v": 1}], fc)
    assert k.get("/task/tasks/abc?page=1&limit=100") == {"v": 1}
    assert k.get("/task/tasks/abc?page=1&limit=100") == {"v": 1}
    assert len(calls) == 1 and k.requests_made == 1


def test_other_http_errors_still_raise(monkeypatch):
    fc = FakeClock()
    err = urllib.error.HTTPError("u", 404, "err", {}, None)
    k, calls = make_client(monkeypatch, [err], fc)
    try:
        k.get("/z")
    except RuntimeError as e:
        assert "404" in str(e)
    else:
        raise AssertionError("expected RuntimeError")
    assert len(calls) == 1  # non-retryable client errors are not retried
