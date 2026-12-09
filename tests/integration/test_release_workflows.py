"""Integration (real Temporal, in-process workers on per-repo queues): BuildPackage + RepoLane, parallel repos,
failure isolation, heavy-slot limiter wiring, repo-namespaced workflow ids."""
import asyncio, concurrent.futures, pathlib, sys, time, uuid
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[2] / "src"))
from temporalio import activity
from temporalio.exceptions import ApplicationError
from temporalio.worker import Worker
from orchestrator.client import connect
from orchestrator import release_wf as RW

S = {"order": []}


@activity.defn(name="rel_build")
def s_build(a):
    if a["repo"] == "slow":
        time.sleep(4)
    if a["repo"] == "bad":
        raise ApplicationError("boom: bad repo", non_retryable=True)
    S["order"].append(("build", a["repo"], a["mvp"]))
    return {"package_id": f"{a['repo']}-{a['mvp'][-1]}.0.0", "semver": f"{a['mvp'][-1]}.0.0"}


@activity.defn(name="rel_regress")
def s_regress(a):
    S["order"].append(("regress", a["repo"], a["package_id"]))
    return {"ok": True, "inherited": [], "lost": [], "failing": [], "slot": 0}


@activity.defn(name="rel_verify")
def s_verify(a):
    S["order"].append(("verify", a["repo"], a["package_id"], a.get("against")))
    return {"verdict": "verified", "against": a.get("against"), "records": []}


STUBS = [s_build, s_regress, s_verify]


async def workers(c, queues):
    ex = concurrent.futures.ThreadPoolExecutor(max_workers=8)
    ws = [Worker(c, task_queue=q, workflows=RW.WORKFLOWS, activities=STUBS, activity_executor=ex) for q in queues]
    return ws, ex


def test_build_package_runs_build_regress_verify_with_namespaced_id():
    S["order"].clear()

    async def go():
        c = await connect(); q = f"chief-it-{uuid.uuid4().hex[:6]}"
        ws, ex = await workers(c, [q])
        async with ws[0]:
            wid = RW.package_wf_id("den", "MVP-2", uuid.uuid4().hex[:4])
            r = await c.execute_workflow(RW.BuildPackage.run, {"repo": "den", "mvp": "MVP-2", "source_sha": "s", "against": "den-1.0.0"},
                                         id=wid, task_queue=q)
            return wid, r
    wid, r = asyncio.run(go())
    assert wid.startswith("den/pkg/MVP-2/") and r["verdict"] == "verified" and r["regression"]["ok"]
    assert [o[0] for o in S["order"]] == ["build", "regress", "verify"] and S["order"][2][3] == "den-1.0.0"


def test_repos_progress_independently_slow_and_failing_repo_do_not_block():
    S["order"].clear()

    async def go():
        c = await connect(); tag = uuid.uuid4().hex[:6]
        qs = {r: f"chief-{r}-{tag}" for r in ("slow", "fast", "bad")}
        ws, ex = await workers(c, list(qs.values()))
        async with ws[0], ws[1], ws[2]:
            hs = {r: await c.start_workflow(RW.RepoLane.run, {"repo": r, "items": [{"mvp": "MVP-1", "source_sha": "s"}, {"mvp": "MVP-2", "source_sha": "s"}]},
                                            id=RW.lane_wf_id(r, tag), task_queue=q) for r, q in qs.items()}
            t0 = time.time(); fast = await hs["fast"].result(); t_fast = time.time() - t0
            bad = await hs["bad"].result()
            slow_running = (await hs["slow"].describe()).status.name
            slow = await hs["slow"].result()
            return fast, t_fast, bad, slow_running, slow
    fast, t_fast, bad, slow_running, slow = asyncio.run(go())
    assert [x["verdict"] for x in fast] == ["verified", "verified"] and t_fast < 4
    assert slow_running == "RUNNING"                               # fast finished while slow was still working
    assert all("boom" in x["error"] for x in bad) and len(bad) == 2   # failure recorded per item, lane continues
    assert [x["verdict"] for x in slow] == ["verified", "verified"]


def test_heavy_activity_uses_limiter_capacity(monkeypatch, tmp_path):
    from orchestrator import release_wf as RW2, limiter as L
    monkeypatch.setattr(RW2, "_guard", lambda: {"ok": True, "swap_used_mb": 99999})
    monkeypatch.setattr(RW2, "_slots", lambda: L.HeavySlots(tmp_path, 60))
    with RW2.heavy_slot("den") as slot:
        assert slot == 0
        try:
            with RW2.heavy_slot("con"):
                raise AssertionError("second slot must not be granted under swap pressure")
        except ApplicationError as e:
            assert "heavy slot" in str(e)
    monkeypatch.setattr(RW2, "_guard", lambda: {"ok": False})
    try:
        with RW2.heavy_slot("den"):
            raise AssertionError("no slot when mac_guard defers")
    except ApplicationError as e:
        assert "capacity 0" in str(e)
