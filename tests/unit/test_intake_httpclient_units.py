"""JSON client: GET/POST/PUT only, Retry-After and capped exponential backoff, masked errors, download cap."""
import io, json, urllib.error
import pytest
from orchestrator.intake import httpclient as H
from orchestrator.intake.contract_kit import FakeHttp, FakeResponse

OPTS = {"max_retries": 3, "backoff_base_s": 1.0, "backoff_max_s": 5.0, "timeout_s": 5, "max_download_bytes": 10}


def client(opener):
    slept = []
    return H.JsonClient("https://api.example.invalid/", {"Authorization": "Bearer SECRETTOKEN123456"}, OPTS, opener=opener, sleep=slept.append), slept


def test_methods_allowlist():
    cl, _ = client(FakeHttp({}))
    for m in ("DELETE", "PATCH", "delete"):
        with pytest.raises(H.MethodRefused):
            cl.request(m, "/x")


def test_retry_after_and_backoff_then_success():
    seq = iter([429, 500, {"ok": 1}])

    def opener(req, timeout=None):
        v = next(seq)
        if isinstance(v, int):
            raise urllib.error.HTTPError(req.full_url, v, "x", {"Retry-After": "2"} if v == 429 else {}, io.BytesIO(b""))
        return FakeResponse(json.dumps(v).encode())
    cl, slept = client(opener)
    assert cl.request("GET", "/x", query={"a": "b"}) == {"ok": 1}
    assert slept == [2.0, 2.0] and cl.waits == [2.0, 2.0]


def test_backoff_caps_and_gives_up():
    cl, slept = client(FakeHttp({("GET", "/"): 503}))
    with pytest.raises(H.RetriesExhausted, match="HTTP 503"):
        cl.request("GET", "/x")
    assert slept == [1.0, 2.0, 4.0]
    cl, slept = client(FakeHttp({("GET", "/"): 429}))
    cl.o = {**OPTS, "max_retries": 4}
    with pytest.raises(H.RetriesExhausted):
        cl.request("GET", "/x")
    assert slept[-1] == 5.0


def test_network_errors_retry_and_bad_retry_after_falls_back():
    calls = []

    def opener(req, timeout=None):
        calls.append(1)
        if len(calls) == 1:
            raise urllib.error.HTTPError(req.full_url, 429, "x", {"Retry-After": "Wed, 21 Oct"}, io.BytesIO(b""))
        raise urllib.error.URLError(ConnectionRefusedError())
    cl, slept = client(opener)
    with pytest.raises(H.RetriesExhausted, match="network"):
        cl.request("POST", "/x", body={"a": 1})
    assert slept == [1.0, 2.0, 4.0]


def test_client_errors_are_masked_and_not_retried():
    def opener(req, timeout=None):
        raise urllib.error.HTTPError(req.full_url, 401, "x", {}, io.BytesIO(b'{"msg": "bad token=SECRETTOKEN123456"}'))
    cl, slept = client(opener)
    with pytest.raises(H.HttpError) as e:
        cl.request("GET", "/x")
    assert e.value.status == 401 and "SECRETTOKEN123456" not in str(e.value) and slept == []

    class Unreadable(urllib.error.HTTPError):
        def read(self, *a):
            raise OSError("gone")
    cl, _ = client(lambda req, timeout=None: (_ for _ in ()).throw(Unreadable(req.full_url, 400, "x", {}, None)))
    with pytest.raises(H.HttpError, match="400"):
        cl.request("GET", "/x")


def test_raw_download_cap_and_empty_body():
    cl, _ = client(FakeHttp({("GET", "/big"): b"x" * 50, ("GET", "/small"): b"abc", ("GET", "/empty"): b"  "}))
    with pytest.raises(H.HttpError, match="413"):
        cl.request("GET", "/big", raw=True)
    assert cl.request("GET", "/small", raw=True) == b"abc" and cl.request("GET", "/empty") == {}
