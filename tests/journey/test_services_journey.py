"""Journey (real Docker + real Temporal): compose up the ESSENTIAL profile under a throwaway project on journey-only queues ->
the den and security-cve services become healthy -> a den-sweep (SweepWorkflow) is executed by the CONTAINER worker ->
the worker process is killed -> the container restarts and polls again -> compose down. Never touches the live queues.
Written BEFORE the services (red first)."""
import asyncio, json, os, pathlib, subprocess, sys, time, uuid
ROOT = pathlib.Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))
from orchestrator.client import connect
from orchestrator.temporal_probe import pollers

PROJECT = f"chief-orch-journey-{uuid.uuid4().hex[:6]}"


def sh(*args, env=None, check=True, timeout=600):
    r = subprocess.run(list(args), cwd=ROOT, env={**os.environ, **(env or {})}, capture_output=True, text=True, timeout=timeout)
    if check and r.returncode:
        raise AssertionError(f"{args} -> {r.returncode}: {r.stdout[-800:]} {r.stderr[-800:]}")
    return r


def wait(pred, secs, step=2):
    end = time.time() + secs
    while time.time() < end:
        v = pred()
        if v:
            return v
        time.sleep(step)
    return None


def health(cid):
    r = sh("docker", "inspect", "-f", "{{.State.Health.Status}}", cid, check=False)
    return r.stdout.strip()


def cid_of(svc):
    return sh("docker", "ps", "-aq", "--filter", f"label=com.docker.compose.project={PROJECT}",
              "--filter", f"label=com.docker.compose.service={svc}").stdout.strip()


def test_essential_services_run_a_den_sweep_and_survive_a_kill():
    tag = uuid.uuid4().hex[:6]
    env = {"CHIEF_DEN_QUEUE": f"journey-den-{tag}", "CHIEF_CVE_QUEUE": f"journey-cve-{tag}", "CHIEF_STATE_DIR": str(ROOT / "var/journey")}
    (ROOT / "var/journey").mkdir(parents=True, exist_ok=True)
    up = sh("bin/services.sh", "up", "--project", PROJECT, env=env, timeout=900)
    try:
        for svc in ("den", "security-cve"):
            assert wait(lambda: health(cid_of(svc)) == "healthy", 240), f"{svc} not healthy: {sh('docker', 'logs', cid_of(svc), check=False).stdout[-800:]}"

        async def sweep():
            c = await connect()
            h = await c.start_workflow("SweepWorkflow", {"chief": "DEN", "cap": 0}, id=f"journey-sweep-{tag}", task_queue=env["CHIEF_DEN_QUEUE"])
            res = await h.result()
            ids = set()
            async for e in h.fetch_history_events():
                for attr in ("activity_task_started_event_attributes", "workflow_task_started_event_attributes"):
                    if e.HasField(attr):
                        ids.add(getattr(e, attr).identity)
            return res, ids
        res, ids = asyncio.run(asyncio.wait_for(sweep(), 300))
        host = sh("docker", "inspect", "-f", "{{.Config.Hostname}}", cid_of("den")).stdout.strip()
        assert res["state"] in ("done_dry_run", "deferred") and res["dry_run"] is True
        assert ids and all(i.endswith("@" + host) for i in ids), ids       # executed by the container worker only

        den = cid_of("den")
        before = int(sh("docker", "inspect", "-f", "{{.RestartCount}}", den).stdout.strip())
        sh("docker", "exec", den, "pkill", "-9", "-f", "^python -m orchestrator.service run den")
        assert wait(lambda: int(sh("docker", "inspect", "-f", "{{.RestartCount}}", den).stdout.strip()) > before, 120)
        assert wait(lambda: health(den) == "healthy", 240)

        async def polled():
            return await pollers(await connect(), env["CHIEF_DEN_QUEUE"])
        assert wait(lambda: (lambda p: p["workflow"] and any(i.endswith("@" + host) for i in p["workflow"]))(asyncio.run(polled())), 120)
    finally:
        sh("bin/services.sh", "down", "--project", PROJECT, env=env, check=False)
