"""Integration: the cve-rescan worker started the way its LaunchAgent starts it polls its queue on the REAL Temporal (namespace
agentops), on a unique it-* queue (security-cve belongs to the launchd worker)."""
import asyncio, os, plistlib, subprocess, sys, time, uuid, pathlib
ROOT = pathlib.Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))
from orchestrator import config as C, launchd as L
from orchestrator.client import connect


def test_plist_started_rescan_worker_polls_its_queue(tmp_path):
    q = f"it-launchd-cve-{uuid.uuid4().hex[:8]}"
    c = C.load(env={}); c["launchd"]["runtime_root"] = str(ROOT); c["launchd"]["log_dir"] = str(tmp_path)
    w = {x["slug"]: x for x in L.workers(c)}["security-cve"]; w["queue"] = q; w["log"] = str(tmp_path / "rescan.log")
    d = plistlib.loads(L.render(c, w))
    assert d["EnvironmentVariables"]["CVE_RESCAN_QUEUE"] == q
    with open(w["log"], "ab") as f:
        p = subprocess.Popen([sys.executable, *d["ProgramArguments"][1:]], env={**os.environ, **d["EnvironmentVariables"]},
                             cwd=d["WorkingDirectory"], stdout=f, stderr=f)
    try:
        async def poll():
            return await L.pollers(await connect(), q)
        end, seen = time.time() + 40, None
        while time.time() < end and not seen:
            r = asyncio.run(poll()); seen = r if r["workflow"] and r["activity"] else None
            time.sleep(0.5)
        assert seen, pathlib.Path(w["log"]).read_text()[-500:]
        assert p.poll() is None
        assert f"rescan worker polling task queue {q}" in pathlib.Path(w["log"]).read_text()
    finally:
        p.terminate(); p.wait(15)
