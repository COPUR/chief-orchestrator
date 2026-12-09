"""Integration: the nightly cve-rescan workflow on the REAL Temporal (namespace agentops) with real git + trivy on planted
fixtures; the schedule is created PAUSED and only an explicit enable unpauses it. Written BEFORE the code."""
import asyncio, json, pathlib, subprocess, sys, uuid, concurrent.futures
ROOT = pathlib.Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))
import pytest
from temporalio.worker import Worker
from orchestrator.client import connect
from orchestrator import rescan_worker as RW, cve_schedule as CS, activities as A
from orchestrator.rescan_workflows import CveRescanWorkflow


def run(scenario):
    async def go():
        c = await connect()
        q = f"it-cve-{uuid.uuid4().hex[:8]}"
        with concurrent.futures.ThreadPoolExecutor(max_workers=3) as ex:
            async with Worker(c, task_queue=q, workflows=RW.WORKFLOWS, activities=RW.ACTS, activity_executor=ex):
                return await scenario(c, q)
    return asyncio.run(go())


def fixture_repo(tmp_path, files):
    r = tmp_path / "fx"; r.mkdir()
    g = lambda *a: subprocess.run(["git", *a], cwd=r, check=True, capture_output=True)
    g("init", "-q", "-b", "main"); g("config", "user.email", "t@x.invalid"); g("config", "user.name", "t")
    for p, c in files.items():
        (r / p).parent.mkdir(parents=True, exist_ok=True); (r / p).write_text(c)
    g("add", "-A"); g("commit", "-qm", "base")
    return r


def start(c, q, inp):
    return c.execute_workflow(CveRescanWorkflow.run, inp, id=f"it-cve-{uuid.uuid4().hex[:8]}", task_queue=q)


def test_new_critical_dispatches_fix_order_to_owner_then_quiet(tmp_path):
    r = fixture_repo(tmp_path, {"requirements.txt": "pyyaml==5.3\n"})
    inp = {"targets": {"repos": [{"repo": "it/fx", "chief": "ITEST", "branch": "main", "url": str(r)}], "images": {"running": False},
                       "block": ["CRITICAL", "HIGH"]}, "var": str(tmp_path / "var")}
    rep = run(lambda c, q: start(c, q, inp))
    t = rep["targets"][0]
    assert rep["state"] == "done" and t["new_blocking"] >= 1 and t["dispatch"]["action"] in ("would_send", "gui_busy")
    assert pathlib.Path(t["dispatch"]["orders"]).exists() and "CVE-2020-14343" in pathlib.Path(t["spec_dir"], "requirements.md").read_text()
    assert t["sbom"].endswith(".cdx.json") and pathlib.Path(t["sbom"]).exists()
    rep2 = run(lambda c, q: start(c, q, inp))
    assert rep2["targets"][0]["new_blocking"] == 0 and "dispatch" not in rep2["targets"][0]
    assert len((tmp_path / "var/cve-rescan/runs.jsonl").read_text().splitlines()) == 2


def test_repo_baseline_suppresses_known_and_bad_repo_does_not_hide_others(tmp_path):
    keys = None
    r = fixture_repo(tmp_path, {"requirements.txt": "pyyaml==5.3\n"})
    inp = {"targets": {"repos": [{"repo": "it/missing", "chief": "ITEST", "branch": "main", "url": str(tmp_path / "nope")},
                                 {"repo": "it/fx", "chief": "ITEST", "branch": "main", "url": str(r)}],
                       "images": {"running": False}, "block": ["CRITICAL", "HIGH"]}, "var": str(tmp_path / "v1")}
    rep = run(lambda c, q: start(c, q, inp))
    assert rep["targets"][0]["error"] and rep["targets"][1]["new_blocking"] >= 1
    keys = [json.loads(l) for l in (tmp_path / "v1/cve-rescan/runs.jsonl").read_text().splitlines()][0]["targets"][1]["new_keys"]
    (r / ".security").mkdir(); (r / ".security/cve-baseline.json").write_text(json.dumps({"version": 1, "entries": [{"key": k} for k in keys]}))
    subprocess.run(["git", "add", "-A"], cwd=r, check=True); subprocess.run(["git", "commit", "-qm", "baseline"], cwd=r, check=True, capture_output=True)
    inp["var"] = str(tmp_path / "v2")
    rep = run(lambda c, q: start(c, q, inp))
    assert rep["targets"][1]["new_blocking"] == 0 and rep["targets"][1]["baselined"] == len(keys)


def test_running_image_rescan_routes_to_owner(tmp_path):
    inp = {"targets": {"repos": [], "images": {"running": False, "list": ["alpine:latest"], "owners": {"alpine": "PLT"}, "default_chief": "PLT"},
                       "block": ["CRITICAL", "HIGH"]}, "var": str(tmp_path / "var")}
    rep = run(lambda c, q: start(c, q, inp))
    im = rep["images"][0]
    assert im["image"] == "alpine:latest" and im["chief"] == "PLT" and pathlib.Path(im["sbom"]).exists()


def test_deferred_when_mac_guard_refuses(tmp_path, monkeypatch):
    gsh = tmp_path / "g.sh"; gsh.write_text('#!/bin/sh\necho \'{"ok":false,"reason":"swap growing"}\'\nexit 3\n'); gsh.chmod(0o755)
    monkeypatch.setattr(A, "GUARD", gsh)
    rep = run(lambda c, q: start(c, q, {"targets": {"repos": [], "images": {"running": False}, "block": ["CRITICAL"]}, "var": str(tmp_path)}))
    assert rep["state"] == "deferred" and rep["guard"]["reason"] == "swap growing"


def test_schedule_created_paused_idempotent_and_only_explicit_enable_unpauses():
    sid = f"it-cve-rescan-{uuid.uuid4().hex[:6]}"

    async def go():
        c = await connect()
        try:
            assert await CS.ensure(c, schedule_id=sid) == "created"
            assert (await CS.status(c, sid))["paused"] is True
            assert await CS.ensure(c, schedule_id=sid) == "exists"
            assert (await CS.status(c, sid))["paused"] is True
            await CS.set_paused(c, False, sid, "test enable")
            s = await CS.status(c, sid)
            assert s["paused"] is False and s["cron"] == ["30 2 * * *"] and s["time_zone"] == "Asia/Dubai" and s["task_queue"] == "security-cve"
            await CS.set_paused(c, True, sid, "test pause")
            assert (await CS.status(c, sid))["paused"] is True
        finally:
            await c.get_schedule_handle(sid).delete()
    asyncio.run(go())


def test_schedule_cli(capsys):
    sid = f"it-cve-cli-{uuid.uuid4().hex[:6]}"
    try:
        asyncio.run(CS.main(["ensure", sid])); asyncio.run(CS.main(["status", sid]))
        assert '"paused": true' in capsys.readouterr().out
        asyncio.run(CS.main(["enable", sid])); asyncio.run(CS.main(["pause", sid])); asyncio.run(CS.main(["status", sid]))
        assert '"paused": true' in capsys.readouterr().out
        with pytest.raises(SystemExit):
            asyncio.run(CS.main(["bogus", sid]))
    finally:
        async def rm():
            await (await connect()).get_schedule_handle(sid).delete()
        asyncio.run(rm())


def test_real_cve_rescan_schedule_exists_on_the_nightly_cron():
    async def go():
        return await CS.status(await connect(), "cve-rescan")
    s = asyncio.run(go())
    assert s["cron"] == ["30 2 * * *"] and s["task_queue"] == "security-cve" and s["workflow"] == "CveRescanWorkflow"


def test_rescan_worker_main_polls_until_cancelled(monkeypatch):
    monkeypatch.setenv("CVE_RESCAN_QUEUE", f"it-cvew-{uuid.uuid4().hex[:6]}")
    with pytest.raises(asyncio.TimeoutError):
        asyncio.run(asyncio.wait_for(RW.main(), 4))
