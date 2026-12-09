"""The acceptance tests' OWN Temporal server (Ali approved 9 Dec 2026 11:16 Dubai).

compose.acceptance.yml is a separate compose project (own containers, own network, own Postgres volume, loopback port
7243 by default). Every name, port and path comes from the single config loader (config.acceptance_temporal). A2 restarts
THIS container only: restart() refuses any container that is a live container, is not the configured acceptance
container, or is not labelled with the acceptance compose project. The live chief-orch-temporal (127.0.0.1:7233) is never
started, stopped, restarted or connected to from here. Platform-independent: docker + compose + python only, no launchd.
"""
from __future__ import annotations
import asyncio, contextlib, os, pathlib, subprocess, sys, threading, time
from . import config as C

# Registered on the acceptance namespace exactly as compose.yml does for the live one (a unit test keeps them in step).
SEARCH_ATTRIBUTES = {"Chief": "Keyword", "CardKey": "Keyword", "Mvp": "Keyword", "CardState": "Keyword", "KpiStatus": "Keyword",
                     "SecurityStatus": "Keyword", "Program": "Keyword", "Coverage": "Double", "Violations": "Int",
                     "CveHighCritical": "Int", "StallNudges": "Int"}
_HELD = {}


class AcceptanceTemporalError(RuntimeError):
    pass


class RefusedToTouch(AcceptanceTemporalError):
    pass


def _t(c):
    return C.acceptance_temporal(c)


def compose_env(c=None) -> dict:
    c = c or C.cfg(); t = _t(c)
    return {"ACC_TEMPORAL_HOST": t["host"], "ACC_TEMPORAL_PORT": str(t["port"]), "ACC_TEMPORAL_CONTAINER": t["container"],
            "ACC_DB_CONTAINER": t["db_container"], "ACC_NAMESPACE": t["namespace"],
            "ACC_DYNAMICCONFIG_DIR": str(pathlib.Path(c["root"]) / "config/dynamicconfig")}


def compose_cmd(c, *args) -> list:
    t = _t(c)
    return ["docker", "compose", "-p", t["project"], "-f", t["compose_file"], *args]


def _call(c, run, args):
    """Run a docker command; compose commands get the names/ports from the loader through their environment."""
    env = {**os.environ, **compose_env(c)} if args[:2] == ["docker", "compose"] else None
    return run(args, capture_output=True, text=True, env=env)


def _tail(r):
    return ((r.stderr or "") + (r.stdout or ""))[-300:]


def _label(c, run, name):
    r = _call(c, run, ["docker", "inspect", "-f", '{{index .Config.Labels "com.docker.compose.project"}}', name])
    return r.stdout.strip() if r.returncode == 0 else None


def check_container(c, run, name):
    """Defence in depth on top of the loader: only the configured acceptance container, in the acceptance project."""
    t = _t(c)
    if name in set(c["acceptance"]["live_containers"]) or name != t["container"]:
        raise RefusedToTouch(f"{name!r} is not the acceptance Temporal container {t['container']!r}; refusing to touch it")
    if _label(c, run, name) != t["project"]:
        raise RefusedToTouch(f"{name!r} is not labelled with the acceptance compose project {t['project']!r}; refusing")


async def _ready(target, namespace):
    from temporalio.client import Client
    from temporalio.api.workflowservice.v1 import DescribeNamespaceRequest
    from temporalio.api.operatorservice.v1 import ListSearchAttributesRequest
    c = await Client.connect(target, namespace=namespace)
    await c.workflow_service.describe_namespace(DescribeNamespaceRequest(namespace=namespace))
    sa = await c.operator_service.list_search_attributes(ListSearchAttributesRequest(namespace=namespace))
    return set(SEARCH_ATTRIBUTES) <= set(sa.custom_attributes)


def is_ready(c=None) -> bool:
    c = c or C.cfg(); t = _t(c)
    try:
        return bool(asyncio.run(asyncio.wait_for(_ready(t["target"], t["namespace"]), 10)))
    except Exception:
        return False


def _guard_ok(c):
    r = subprocess.run([c["paths"]["mac_guard"]], capture_output=True, text=True)
    try:
        import json
        return json.loads(r.stdout.strip().splitlines()[-1])
    except (ValueError, IndexError):
        return {"ok": r.returncode == 0}


def _wait_ready(c, ready, sleep, clock, what):
    deadline = clock() + _t(c)["startup_wait_s"]
    while not ready(c):
        if clock() >= deadline:
            raise AcceptanceTemporalError(f"acceptance Temporal not ready after {_t(c)['startup_wait_s']}s ({what})")
        sleep(2)


def ensure(c=None, run=subprocess.run, ready=is_ready, guard=None, sleep=time.sleep, clock=time.monotonic) -> bool:
    """Bring the acceptance Temporal up if it is not serving. Returns True when this call started it."""
    c = c or C.cfg()
    if ready(c):
        return False
    guard = guard or (lambda: _guard_ok(c))
    deadline = clock() + c["limiter"]["wait_s"]
    while not guard().get("ok"):
        if clock() >= deadline:
            raise AcceptanceTemporalError("mac_guard defers heavy work; refusing to start the acceptance Temporal")
        sleep(c["limiter"]["poll_s"])
    r = _call(c, run, compose_cmd(c, "up", "-d"))
    if r.returncode != 0:
        raise AcceptanceTemporalError(f"docker compose up failed: {_tail(r)}")
    _wait_ready(c, ready, sleep, clock, "after compose up")
    return True


def restart(c=None, run=subprocess.run, ready=is_ready, sleep=time.sleep, clock=time.monotonic):
    """docker restart of the acceptance container, and only that one; returns when the server is serving again."""
    c = c or C.cfg(); name = _t(c)["container"]
    check_container(c, run, name)
    r = _call(c, run, ["docker", "restart", name])
    if r.returncode != 0:
        raise AcceptanceTemporalError(f"docker restart {name} failed: {_tail(r)}")
    _wait_ready(c, ready, sleep, clock, "after restart")


def down(c=None, run=subprocess.run):
    c = c or C.cfg()
    r = _call(c, run, compose_cmd(c, "down"))                  # no -v: the acceptance volume survives
    if r.returncode != 0:
        raise AcceptanceTemporalError(f"docker compose down failed: {_tail(r)}")


@contextlib.contextmanager
def session_lock(c=None, wait_s=None, poll_s=2):
    """One acceptance session on the Mac at a time (several worktrees share this server). Re-entrant inside a process."""
    import fcntl
    c = c or C.cfg(); t = _t(c)
    path = t["lock_file"]; key = (path, threading.get_ident())
    if _HELD.get(key):
        _HELD[key] += 1
        try:
            yield
        finally:
            _HELD[key] -= 1
        return
    pathlib.Path(path).parent.mkdir(parents=True, exist_ok=True)
    fh = open(path, "a+")
    deadline = time.monotonic() + (t["lock_wait_s"] if wait_s is None else wait_s)
    while True:
        try:
            fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
            break
        except OSError:
            if time.monotonic() >= deadline:
                fh.close()
                raise AcceptanceTemporalError(f"could not take the acceptance session lock {path} (another run holds it)")
            time.sleep(poll_s)
    _HELD[key] = 1
    try:
        yield
    finally:
        _HELD[key] = 0
        fcntl.flock(fh, fcntl.LOCK_UN); fh.close()


async def connect(c=None):
    """Temporal client for the ACCEPTANCE server (never the live one)."""
    from temporalio.client import Client
    t = _t(c or C.cfg())
    return await Client.connect(t["target"], namespace=t["namespace"])


def main(argv=None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    cmd = argv[0] if argv else ""
    if cmd == "env":
        print("\n".join(f"{k}={v}" for k, v in compose_env().items()))
    elif cmd == "target":
        print(_t(C.cfg())["target"])
    elif cmd == "up":
        print("started" if ensure() else "already running")
    elif cmd == "down":
        down()
    elif cmd == "restart":
        restart()
    else:
        print("usage: acctemporal env|target|up|down|restart", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
