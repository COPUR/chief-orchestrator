"""Locked journey: Kaneo read-through cache and shared rate limiter. EL-authored; never edit, skip, xfail or weaken.

Public interface (orchestrator.kaneo_cache):
  cache cfg (also the "kaneo_cache" config section) = {"enabled": True, "url": str, "password_file": str,
      "namespace": str, "ttl_s": float, "rate_per_s": float, "burst": int, "max_retry_after_s": float,
      "service_keys": {service_name: api_key_file}}
  build_transport(cfg, service, send, sleep_fn=time.sleep) -> call(method, path, body=None) -> (status, parsed)
      send(method, path, body, api_key) -> (status, parsed, headers) is the only upstream path.
      GET 200 is cached for ttl_s and shared by all workers and services; one upstream call for concurrent
      misses; any successful write (PUT/POST/PATCH/DELETE) invalidates cached reads of that task and of lists;
      a read that began before a write never repopulates the cache with old data.
      Every upstream call takes a token from one bucket shared in Redis. On 429, Retry-After is honoured by
      every worker of that service; GETs are retried (bounded), writes are not retried.
      Backend down: raises CacheUnavailable and calls nothing. Unknown service or empty key: raises, calls nothing.
  stats(cfg) -> {"hits": int, "misses": int} for the namespace
Wiring: intake.bridge.list_kaneo_todo_cards(cfg, project_id, opener=...) uses the cache when
  cfg["kaneo_cache"]["enabled"], with service "intake" and that service's key.
"""
import json, os, pathlib, socket, subprocess, sys, textwrap, threading, time, uuid

import pytest

ROOT = next(p for p in pathlib.Path(__file__).resolve().parents if (p / "src" / "orchestrator").is_dir())
SRC = str(ROOT / "src")
if SRC not in sys.path:
    sys.path.insert(0, SRC)
IMAGE = "redis:8.12.2-alpine@sha256:7c001f908c1ff6b7cb87fabf75dce17abea4de0f4a4a1e26d94a43a7c2a4ddb2"


def _docker(*args, check=True):
    return subprocess.run(["docker", *args], capture_output=True, text=True, check=check, timeout=300)


def _free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _resp(port, *commands):
    """Send inline Redis commands over a raw socket and return the raw reply text."""
    with socket.create_connection(("127.0.0.1", port), timeout=5) as s:
        s.sendall("".join(c + "\r\n" for c in commands).encode())
        time.sleep(0.3)
        return s.recv(65536).decode(errors="replace")


@pytest.fixture(scope="module")
def redis_server(tmp_path_factory):
    """A real, password-protected, throwaway Redis. Missing Docker is a failure, never a skip."""
    name, port, password = "t-redis-" + uuid.uuid4().hex[:8], _free_port(), uuid.uuid4().hex
    pw = tmp_path_factory.mktemp("redis") / "redis-password"
    pw.write_text(password)
    pw.chmod(0o600)
    _docker("run", "-d", "--rm", "--name", name, "-p", f"127.0.0.1:{port}:6379", IMAGE,
            "redis-server", "--requirepass", password)
    try:
        for _ in range(100):
            try:
                if "+PONG" in _resp(port, "AUTH " + password, "PING"):
                    break
            except OSError:
                pass
            time.sleep(0.2)
        else:
            pytest.fail("throwaway redis did not start")
        yield {"url": f"redis://127.0.0.1:{port}/0", "password_file": str(pw), "port": port, "password": password}
    finally:
        _docker("rm", "-f", name, check=False)


def _dead(tmp_path):
    pw = tmp_path / "dead-password"
    pw.write_text("unused")
    return {"url": f"redis://127.0.0.1:{_free_port()}/0", "password_file": str(pw)}


def _child(code, *argv):
    env = dict(os.environ, PYTHONPATH=SRC)
    return subprocess.Popen([sys.executable, "-c", textwrap.dedent(code), *argv], env=env,
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)


def _out(proc):
    out, err = proc.communicate(timeout=60)
    assert proc.returncode == 0, err[-1500:]
    return out.strip()


def _cfg(server, tmp_path, ns, **over):
    keys = {}
    for service in ("alpha", "beta", "intake"):
        f = tmp_path / (service + ".key")
        f.write_text("key-of-" + service)
        keys[service] = str(f)
    cfg = {"enabled": True, "url": server["url"], "password_file": server["password_file"], "namespace": ns,
           "ttl_s": 30.0, "rate_per_s": 50.0, "burst": 50, "max_retry_after_s": 10.0, "service_keys": keys}
    return dict(cfg, **over)


class Upstream:
    def __init__(self):
        self.calls, self.value, self.script = [], 1, []

    def __call__(self, method, path, body, api_key):
        self.calls.append((method, path, api_key, time.monotonic()))
        if self.script:
            return self.script.pop(0)
        if method != "GET":
            self.value += 1
        return 200, {"value": self.value}, {}


def test_repeated_reads_across_workers_hit_the_cache(redis_server, tmp_path):
    from orchestrator import kaneo_cache as kc

    cfg, up = _cfg(redis_server, tmp_path, "hits"), Upstream()
    a, b = kc.build_transport(cfg, "alpha", up), kc.build_transport(cfg, "beta", up)
    for _ in range(10):
        assert a("GET", "/api/task/t1") == (200, {"value": 1})
        assert b("GET", "/api/task/t1") == (200, {"value": 1})
    assert len(up.calls) == 1
    assert kc.stats(cfg) == {"hits": 19, "misses": 1}


def test_writes_invalidate_and_ttl_expires(redis_server, tmp_path):
    from orchestrator import kaneo_cache as kc

    cfg, up = _cfg(redis_server, tmp_path, "inval", ttl_s=2.0), Upstream()
    a, b = kc.build_transport(cfg, "alpha", up), kc.build_transport(cfg, "beta", up)
    listing = "/api/task/tasks/p1?status=to-do&limit=100&page=1"
    a("GET", "/api/task/t1"), a("GET", listing)
    b("PUT", "/api/task/status/t1", {"status": "done"})
    assert a("GET", "/api/task/t1")[1] == {"value": 2}
    assert a("GET", listing)[1] == {"value": 2}
    before = len(up.calls)
    a("GET", "/api/task/t1")
    assert len(up.calls) == before
    time.sleep(2.6)
    a("GET", "/api/task/t1")
    assert len(up.calls) == before + 1


def test_slow_read_does_not_overwrite_a_newer_write(redis_server, tmp_path):
    from orchestrator import kaneo_cache as kc

    cfg = _cfg(redis_server, tmp_path, "stale")
    reading, written, up = threading.Event(), threading.Event(), Upstream()

    def slow(method, path, body, api_key):
        old = up.value
        reading.set()
        assert written.wait(20)
        return 200, {"value": old}, {}

    t = threading.Thread(target=lambda: kc.build_transport(cfg, "alpha", slow)("GET", "/api/task/t1"))
    t.start()
    assert reading.wait(20)
    kc.build_transport(cfg, "beta", up)("PUT", "/api/task/status/t1", {"status": "done"})
    written.set()
    t.join(30)
    assert kc.build_transport(cfg, "beta", up)("GET", "/api/task/t1")[1] == {"value": 2}


def test_racing_misses_make_one_upstream_call(redis_server, tmp_path):
    from orchestrator import kaneo_cache as kc

    cfg, calls, got = _cfg(redis_server, tmp_path, "flight"), [], []

    def slow(method, path, body, api_key):
        calls.append(path)
        time.sleep(1.0)
        return 200, {"value": 1}, {}

    workers = [threading.Thread(target=lambda s=s: got.append(kc.build_transport(cfg, s, slow)("GET", "/api/task/t1")))
               for s in ("alpha", "beta")]
    for w in workers:
        w.start()
    for w in workers:
        w.join(30)
    assert got == [(200, {"value": 1})] * 2 and len(calls) == 1


def test_two_processes_share_one_token_bucket(redis_server, tmp_path):
    cfg = _cfg(redis_server, tmp_path, "bucket", rate_per_s=4.0, burst=1)
    code = """
        import json, sys, time
        from orchestrator import kaneo_cache as kc
        stamps = []
        def send(method, path, body, api_key):
            stamps.append(time.time())
            return 200, {}, {}
        call = kc.build_transport(json.loads(sys.argv[1]), sys.argv[2], send)
        time.sleep(max(0, float(sys.argv[3]) - time.time()))
        for i in range(6):
            call("GET", f"/api/task/{sys.argv[2]}-{i}")
        print(json.dumps(stamps))
    """
    start = str(time.time() + 1.5)
    procs = [_child(code, json.dumps(cfg), s, start) for s in ("alpha", "beta")]
    stamps = sorted(x for p in procs for x in json.loads(_out(p)))
    assert len(stamps) == 12
    assert stamps[-1] - stamps[0] >= 11 / 4.0 * 0.9
    assert all(stamps[i + 4] - stamps[i] >= 0.8 for i in range(len(stamps) - 4))


def test_retry_after_is_shared_and_writes_are_not_retried(redis_server, tmp_path):
    from orchestrator import kaneo_cache as kc

    cfg, up = _cfg(redis_server, tmp_path, "retry"), Upstream()
    up.script = [(429, {}, {"Retry-After": "2"})]
    call = kc.build_transport(cfg, "alpha", up)
    assert call("POST", "/api/comment/t1", {"content": "c"})[0] == 429
    assert len(up.calls) == 1
    other = kc.build_transport(cfg, "alpha", up)
    assert other("GET", "/api/task/t2")[0] == 200
    assert up.calls[-1][3] - up.calls[0][3] >= 1.9
    up.script = [(429, {}, {"Retry-After": "1"})]
    before = len(up.calls)
    assert call("GET", "/api/task/t3")[0] == 200
    assert len(up.calls) == before + 2 and up.calls[-1][3] - up.calls[-2][3] >= 0.9
    up.script = [(429, {}, {"Retry-After": "0"})] * 50
    before = len(up.calls)
    assert call("GET", "/api/task/t4")[0] == 429
    assert len(up.calls) - before <= 6


def test_each_service_uses_its_own_key_and_keys_never_reach_redis(redis_server, tmp_path):
    from orchestrator import kaneo_cache as kc

    cfg, up = _cfg(redis_server, tmp_path, "keys"), Upstream()
    kc.build_transport(cfg, "alpha", up)("GET", "/api/task/a")
    kc.build_transport(cfg, "beta", up)("GET", "/api/task/b")
    assert [c[2] for c in up.calls] == ["key-of-alpha", "key-of-beta"]
    with pytest.raises(Exception):
        kc.build_transport(cfg, "nobody", up)("GET", "/api/task/c")
    pathlib.Path(cfg["service_keys"]["beta"]).write_text("")
    with pytest.raises(Exception):
        kc.build_transport(cfg, "beta", up)("GET", "/api/task/d")
    assert len(up.calls) == 2
    auth = "AUTH " + redis_server["password"]
    assert "key-of-" not in _resp(redis_server["port"], auth, "KEYS *")
    scan = ("for _,k in ipairs(redis.call('keys','*')) do local t=redis.call('type',k).ok; local v={} "
            "if t=='string' then v={redis.call('get',k)} elseif t=='hash' then v=redis.call('hvals',k) end "
            "for _,x in ipairs(v) do if string.find(x,'key-of-',1,true) then return 'LEAK' end end end return 'CLEAN'")
    assert "CLEAN" in _resp(redis_server["port"], auth, 'EVAL "' + scan + '" 0')


def test_backend_down_fails_closed(redis_server, tmp_path):
    from orchestrator import kaneo_cache as kc

    cfg, up = dict(_cfg(redis_server, tmp_path, "down"), **_dead(tmp_path)), Upstream()
    for method in ("GET", "PUT"):
        with pytest.raises(kc.CacheUnavailable):
            kc.build_transport(cfg, "alpha", up)(method, "/api/task/t1", None)
    assert up.calls == []


def test_intake_listing_is_served_from_cache(redis_server, tmp_path):
    from orchestrator.intake import bridge

    secret = tmp_path / "vm.env"
    secret.write_text("KANEO_API_KEY=key-of-shared\n")
    cfg = {"vm_dispatch": {"kaneo_base_url": "http://127.0.0.1:1", "kaneo_secret_file": str(secret)},
           "kaneo_cache": _cfg(redis_server, tmp_path, "intake")}
    seen = []

    class Reply:
        status, headers = 200, {}

        def __init__(self, doc):
            self.doc = doc

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def read(self):
            return json.dumps(self.doc).encode()

    def opener(req, timeout=None):
        seen.append(dict((k.lower(), v) for k, v in req.header_items()).get("x-api-key"))
        if "/api/task/tasks/" in req.full_url:
            return Reply({"columns": [{"slug": "to-do", "tasks": [{"id": "t1", "number": 1, "descriptionDeferred": True}]}]})
        return Reply({"id": "t1", "description": "full"})

    for _ in range(5):
        cards = bridge.list_kaneo_todo_cards(cfg, "p1", opener=opener)
        assert [c["description"] for c in cards] == ["full"]
    assert seen == ["key-of-intake"] * 2
