"""Locked journey: distributed lock with fencing. EL-authored; never edit, skip, xfail or weaken.

Public interface (orchestrator.locks):
  LockManager(cfg)  cfg = {"enabled": True, "url": str, "password_file": str, "ttl_s": float, "wait_s": float,
                           "namespace": str}; this same dict is the "locks" section of the orchestrator config
  .acquire(resource, owner, wait_s=None) -> lease (.resource .owner .token:int, strictly increasing per resource)
                           raises LockBusy (held) or LockUnavailable (backend down or unauthenticated)
  .release(lease) -> bool  True only if this lease still held the lock
  .renew(lease) -> bool    extends the TTL only for the current holder
  .hold(resource, owner)   context manager yielding a lease
  fenced_write_json(manager, lease, path, data)  atomic write; raises StaleToken, file unchanged
  update_approvals(manager, path, card_key, record, owner)  locked read-modify-write of the approvals JSON
  resources.approvals(), .order_file(card_key), .kaneo_status(card_key), .worktree(card_key), .family_slot(family)
Wiring (only when cfg["locks"]["enabled"] is true; absent or false keeps current behaviour):
  vm_dispatch.dispatch_vm_chief_order holds family_slot(family) and worktree(card_key) while the runner runs
  kaneo_assign.KaneoClient.set_status holds kaneo_status(card_key) around the write
  intake.bridge.draft_order_for_card(..., locks=manager) holds order_file(card_key) and returns
      {"action": "deferred_lock", "order_path": "", ...} without drafting when it cannot get it
  Busy or unavailable: the protected side effect must not happen (raise, or report a non-success result).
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


def _cfg(server, ns, ttl=5.0):
    return {"enabled": True, "url": server["url"], "password_file": server["password_file"],
            "ttl_s": ttl, "wait_s": 0.0, "namespace": ns}


def test_two_worker_processes_race_and_exactly_one_wins(redis_server):
    from orchestrator import locks

    cfg = _cfg(redis_server, "race", ttl=30.0)
    code = """
        import json, sys, time
        from orchestrator import locks
        m = locks.LockManager(json.loads(sys.argv[1]))
        time.sleep(max(0, float(sys.argv[2]) - time.time()))
        try:
            m.acquire(locks.resources.worktree("PLT-1"), sys.argv[3])
            print("won")
        except locks.LockBusy:
            print("busy")
    """
    start = str(time.time() + 1.5)
    procs = [_child(code, json.dumps(cfg), start, f"worker-{i}") for i in range(4)]
    assert sorted(_out(p) for p in procs) == ["busy", "busy", "busy", "won"]


def test_concurrent_approval_writers_lose_no_update(redis_server, tmp_path):
    path = tmp_path / "approvals.json"
    path.write_text(json.dumps({"OLD-1": {"approved_by": "x"}}))
    cfg = dict(_cfg(redis_server, "approvals"), wait_s=30.0)
    code = """
        import json, sys
        from orchestrator import locks
        m = locks.LockManager(json.loads(sys.argv[1]))
        for i in range(15):
            locks.update_approvals(m, sys.argv[2], f"{sys.argv[3]}-{i}", {"approved_by": "lead"}, sys.argv[3])
    """
    procs = [_child(code, json.dumps(cfg), str(path), who) for who in ("A", "B")]
    for p in procs:
        _out(p)
    assert set(json.loads(path.read_text())) == {"OLD-1"} | {f"{w}-{i}" for w in "AB" for i in range(15)}


def test_crashed_holder_expires_and_token_increases(redis_server):
    from orchestrator import locks

    cfg = _cfg(redis_server, "crash", ttl=2.0)
    code = """
        import json, os, sys
        from orchestrator import locks
        lease = locks.LockManager(json.loads(sys.argv[1])).acquire("res", "crasher")
        print(lease.token, flush=True)
        os._exit(0)
    """
    old = int(_out(_child(code, json.dumps(cfg))))
    manager = locks.LockManager(cfg)
    with pytest.raises(locks.LockBusy):
        manager.acquire("res", "next")
    lease = manager.acquire("res", "next", wait_s=10.0)
    assert lease.token > old


def test_stale_fencing_token_is_rejected(redis_server, tmp_path):
    from orchestrator import locks

    manager = locks.LockManager(_cfg(redis_server, "fence", ttl=1.0))
    target = tmp_path / "order.json"
    slow = manager.acquire(locks.resources.approvals(), "slow")
    time.sleep(1.6)
    fresh = manager.acquire(locks.resources.approvals(), "fresh")
    locks.fenced_write_json(manager, fresh, target, {"by": "fresh"})
    with pytest.raises(locks.StaleToken):
        locks.fenced_write_json(manager, slow, target, {"by": "slow"})
    assert json.loads(target.read_text()) == {"by": "fresh"}
    assert manager.release(fresh) is True
    with pytest.raises(locks.StaleToken):
        locks.fenced_write_json(manager, slow, target, {"by": "slow"})
    assert json.loads(target.read_text()) == {"by": "fresh"}


def test_release_and_renew_are_owner_safe(redis_server):
    from orchestrator import locks

    manager = locks.LockManager(_cfg(redis_server, "owner", ttl=1.0))
    old = manager.acquire("res", "one")
    time.sleep(1.6)
    new = manager.acquire("res", "two")
    assert manager.release(old) is False
    assert manager.renew(old) is False
    with pytest.raises(locks.LockBusy):
        manager.acquire("res", "three")
    for _ in range(4):
        time.sleep(0.5)
        assert manager.renew(new) is True
    with pytest.raises(locks.LockBusy):
        manager.acquire("res", "three")
    assert manager.release(new) is True
    assert manager.acquire("res", "three").token > new.token


def test_backend_down_or_wrong_password_fails_closed(redis_server, tmp_path):
    from orchestrator import locks

    bad = tmp_path / "bad"
    bad.write_text("wrong")
    for cfg in (dict(_cfg(redis_server, "down"), **_dead(tmp_path)),
                dict(_cfg(redis_server, "down"), password_file=str(bad))):
        started = time.monotonic()
        with pytest.raises(locks.LockUnavailable):
            locks.LockManager(cfg).acquire("res", "w")
        assert time.monotonic() - started < 15


def _dispatch(tmp_path, lock_cfg, calls, card="PLT-7"):
    from orchestrator import vm_dispatch

    order = tmp_path / "order.md"
    order.write_text("order")
    (tmp_path / "holds").mkdir(exist_ok=True)
    result = tmp_path / "result.json"
    result.write_text(json.dumps({"family": "PLT", "order": str(order), "exit_code": 0, "conversation_id": "c",
                                  "status": "ok", "result": "done"}))

    def runner(cmd, timeout):
        calls.append(card)
        return subprocess.CompletedProcess(cmd, 0, stdout=str(result) + "\n", stderr="")

    cfg = {"locks": lock_cfg, "vm_dispatch": {"enabled": True, "families": ["PLT"],
           "hold_dir": str(tmp_path / "holds"), "state_file": str(tmp_path / f"state-{uuid.uuid4().hex}.json"),
           "script_path": str(tmp_path / "agy_dispatch.sh"), "kaneo_secret_file": ""}}
    return vm_dispatch.dispatch_vm_chief_order(cfg, "PLT", str(order), card_key=card,
                                               attempt_key=uuid.uuid4().hex, runner=runner)


@pytest.mark.parametrize("resource", ["family", "worktree"])
def test_dispatch_waits_its_turn_for_family_slot_and_card_worktree(redis_server, tmp_path, resource):
    from orchestrator import locks

    cfg = _cfg(redis_server, "dispatch-" + resource, ttl=30.0)
    manager = locks.LockManager(cfg)
    name = locks.resources.family_slot("PLT") if resource == "family" else locks.resources.worktree("PLT-7")
    lease = manager.acquire(name, "other-worker")
    calls = []
    with pytest.raises(Exception) as err:
        _dispatch(tmp_path, cfg, calls)
    assert calls == [] and "Lock" in type(err.value).__name__
    manager.release(lease)
    assert _dispatch(tmp_path, cfg, calls)["status"] == "ok"
    assert calls == ["PLT-7"]
    manager.release(manager.acquire(name, "after"))


def test_dispatch_fails_closed_when_redis_is_down(redis_server, tmp_path):
    cfg = dict(_cfg(redis_server, "down-dispatch"), **_dead(tmp_path))
    calls = []
    with pytest.raises(Exception) as err:
        _dispatch(tmp_path, cfg, calls)
    assert calls == [] and "Lock" in type(err.value).__name__


def test_kaneo_status_transition_is_serialised_per_card(redis_server, tmp_path):
    from orchestrator import config, kaneo_assign, locks

    pid, sent = "p" * 24, []

    def transport(method, path, body=None):
        if method == "GET":
            return 200, {"id": "t" * 24, "projectId": pid, "number": 7, "status": "to-do"}
        sent.append((method, path))
        return 200, {}

    def move(lock_cfg):
        kaneo = dict(config.DEFAULTS["kaneo"], writes_enabled=True, audit_file=str(tmp_path / "audit.jsonl"),
                     expected_owners={pid: {"project": "PLT", "user_id": "u", "agent": "a"}})
        client = kaneo_assign.KaneoClient({"kaneo": kaneo, "locks": lock_cfg}, transport=transport)
        try:
            return client.set_status("t" * 24, "in-progress").get("result")
        except Exception as exc:
            return type(exc).__name__

    cfg = _cfg(redis_server, "status", ttl=30.0)
    manager = locks.LockManager(cfg)
    lease = manager.acquire(locks.resources.kaneo_status("PLT-7"), "other-worker")
    assert move(cfg) != "moved" and sent == []
    manager.release(lease)
    assert move(dict(cfg, **_dead(tmp_path))) != "moved" and sent == []
    assert move(cfg) == "moved" and len(sent) == 1


def test_order_placement_is_exclusive_per_card(redis_server, tmp_path):
    from orchestrator import locks
    from orchestrator.intake import bridge

    cfg = _cfg(redis_server, "orders", ttl=30.0)
    manager = locks.LockManager(cfg)
    drafted = []

    def draft(prompt, order_path, timeout_s):
        drafted.append(order_path)
        order_path.write_text("PLT-7 UC FS F")
        return "ok"

    def place(m):
        return bridge.draft_order_for_card(
            card={"card_key": "PLT-7", "description": "d", "title": "t"}, family_spec={"chief": "PLT", "repo": "o/r"},
            mapping={"UseCaseId": "UC", "FeatureSetId": "FS", "FeatureId": "F", "Gherkin": "g"},
            orders_dir=tmp_path / "orders", failures_file=tmp_path / "failures.json", agy_runner=draft,
            active_agy_fn=lambda: 0, locks=m)

    lease = manager.acquire(locks.resources.order_file("PLT-7"), "other-worker")
    assert place(manager)["action"] == "deferred_lock"
    assert place(locks.LockManager(dict(cfg, **_dead(tmp_path))))["action"] == "deferred_lock"
    assert drafted == []
    manager.release(lease)
    assert place(manager)["action"] == "drafted" and len(drafted) == 1
