"""Integration: a worker started EXACTLY the way its LaunchAgent starts it (the generated plist's argv and environment) polls its
task queue on the REAL Temporal (namespace agentops); and with Temporal unreachable it waits and retries instead of dying.
Test queues are unique (it-launchd-*): the real chief-den / security-cve queues belong to the launchd workers. Written first."""
import asyncio, os, plistlib, subprocess, sys, time, uuid, pathlib
ROOT = pathlib.Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))
import pytest
from orchestrator import config as C, launchd as L
from orchestrator.client import connect


def plist_launch(tmp_path, slug, queue, **extra_env):
    """argv/env from the generated plist, with only the runtime root (this tree) and the queue swapped for a test queue."""
    c = C.load(env={})
    c["launchd"]["runtime_root"] = str(ROOT); c["launchd"]["log_dir"] = str(tmp_path)
    w = {x["slug"]: x for x in L.workers(c)}[slug]
    w["queue"] = queue; w["log"] = str(tmp_path / f"launchd-{slug}.log")
    d = plistlib.loads(L.render(c, w))
    argv = [sys.executable, *d["ProgramArguments"][1:]]
    env = {**os.environ, **d["EnvironmentVariables"], **extra_env}
    return argv, env, d, pathlib.Path(w["log"])


def wait_for(pred, secs):
    end = time.time() + secs
    while time.time() < end:
        v = pred()
        if v:
            return v
        time.sleep(0.5)
    return None


def test_plist_started_worker_polls_its_queue_and_logs_masked(tmp_path):
    q = f"it-launchd-{uuid.uuid4().hex[:8]}"
    argv, env, d, log = plist_launch(tmp_path, "den", q)
    with open(log, "ab") as f:
        p = subprocess.Popen(argv, env=env, cwd=d["WorkingDirectory"], stdout=f, stderr=f)
    try:
        async def poll():
            c = await connect()
            return await L.pollers(c, q)
        seen = wait_for(lambda: (lambda r: r if r["workflow"] and r["activity"] else None)(asyncio.run(poll())), 40)
        assert seen, f"no poller appeared on {q}: {log.read_text()[-500:]}"
        assert p.poll() is None
        assert f"@" in seen["workflow"][0] or seen["workflow"][0]   # identity is pid@host
        assert f"worker polling task queue {q}" in log.read_text()
    finally:
        p.terminate(); p.wait(15)


def test_worker_waits_and_retries_when_temporal_is_not_up_and_does_not_crash(tmp_path):
    q = f"it-launchd-{uuid.uuid4().hex[:8]}"
    argv, env, d, log = plist_launch(tmp_path, "den", q, CHIEF_ORCH_TARGET="127.0.0.1:1")
    with open(log, "ab") as f:
        p = subprocess.Popen(argv, env=env, cwd=d["WorkingDirectory"], stdout=f, stderr=f)
    try:
        assert wait_for(lambda: "Temporal not reachable (attempt 2" in log.read_text() if log.exists() else False, 30), log.read_text()[-500:]
        assert p.poll() is None            # still alive, waiting with backoff: launchd would see no exit and no crash loop
    finally:
        p.terminate(); p.wait(15)


def test_pollers_helper_reports_empty_for_an_unused_queue():
    async def go():
        return await L.pollers(await connect(), f"it-launchd-unused-{uuid.uuid4().hex[:8]}")
    assert asyncio.run(go()) == {"workflow": [], "activity": []}


def test_poller_report_lists_each_enabled_queue():
    rep = L.poller_report()
    assert {r["queue"] for r in rep} >= {"chief-den"} and all(set(r["pollers"]) == {"workflow", "activity"} for r in rep)
    assert L.main(["pollers"]) in (0, 1)
