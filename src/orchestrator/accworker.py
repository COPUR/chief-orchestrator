"""The worker that the Phase 0 acceptance tests start for themselves (Ali approved 9 Dec 2026 09:58 Dubai).

It connects to the acceptance Temporal (acctemporal: own container and port) and listens on the dedicated acceptance queue (config.acceptance_queue(), default chief-acceptance-<pytest pid>).
Its pid is tracked in var/acceptance-worker-<pytest pid>.pid. kill_tracked() sends SIGKILL only to that tracked pid and
only after reading CHIEF_QUEUE from the process environment: a worker on a live queue (chief-den, security-cve, release,
chief-den-canary, any repo queue) is never touched. bin/worker.sh is not used: its pidfile is filled by pgrep, which can
pick a launchd worker.
"""
from __future__ import annotations
import os, pathlib, re, signal, subprocess, sys, time
from . import config as C


class RefusedToKill(RuntimeError):
    pass


def pidfile(c, owner=None) -> pathlib.Path:
    return pathlib.Path(c["paths"]["var_dir"]) / f"acceptance-worker-{os.getpid() if owner is None else owner}.pid"


def process_queue(pid: int):
    """CHIEF_QUEUE from the environment of a running process (macOS: ps eww), or None."""
    try:
        out = subprocess.run(["ps", "eww", "-p", str(pid)], capture_output=True, text=True).stdout
    except OSError:
        return None
    m = re.search(r"(?:^|\s)CHIEF_QUEUE=(\S+)", out)
    return m.group(1) if m else None


def alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
        return True
    except (ProcessLookupError, PermissionError):
        return False


def _read(pf: pathlib.Path):
    try:
        return int(pf.read_text().strip())
    except (OSError, ValueError):
        return None


def start(c=None, owner=None) -> int:
    c = c or C.cfg()
    q = C.acceptance_queue(c)
    pf = pidfile(c, owner)
    pid = _read(pf)
    if pid and alive(pid) and process_queue(pid) == q:
        return pid
    root = pathlib.Path(c["root"])
    t = C.acceptance_temporal(c)       # the worker serves the acceptance Temporal, never the live one
    env = {**os.environ, "CHIEF_QUEUE": q, "PYTHONPATH": str(root / "src"),
           "CHIEF_ORCH_TARGET": t["target"], "CHIEF_ORCH_NAMESPACE": t["namespace"], "CHIEF_ACCEPTANCE_WORKER": "1"}
    log = pf.with_suffix(".log")
    log.parent.mkdir(parents=True, exist_ok=True)
    with open(log, "ab") as fh:
        p = subprocess.Popen([sys.executable, "-u", "-m", "orchestrator.worker"], cwd=root, env=env,
                             stdin=subprocess.DEVNULL, stdout=fh, stderr=subprocess.STDOUT, start_new_session=True)
    pf.write_text(f"{p.pid}\n")
    deadline = time.monotonic() + c["acceptance"]["worker_start_wait_s"]
    while p.poll() is None and time.monotonic() < deadline:
        time.sleep(0.2)
    if p.poll() is not None:
        raise RuntimeError(f"acceptance worker exited early (see {log})")
    return p.pid


def kill_tracked(pf: pathlib.Path, c=None):
    """SIGKILL the tracked acceptance worker only. Returns the killed pid, None if there is nothing to kill."""
    c = c or C.cfg()
    pf = pathlib.Path(pf)
    pid = _read(pf)
    if pid is None or not alive(pid):
        pf.unlink(missing_ok=True)
        return None
    q = process_queue(pid)
    if q is None or q in C.live_queues(c) or q != C.acceptance_queue(c):
        raise RefusedToKill(f"pid {pid} serves {q!r}, not this acceptance run's queue {C.acceptance_queue(c)!r}"
                            + (" (live queue)" if q in C.live_queues(c) else "") + "; refusing to kill it")
    os.kill(pid, signal.SIGKILL)
    for _ in range(50):
        if not alive(pid):
            break
        time.sleep(0.1)
    pf.unlink(missing_ok=True)
    return pid


def stop(c=None, owner=None):
    c = c or C.cfg()
    return kill_tracked(pidfile(c, owner), c)
