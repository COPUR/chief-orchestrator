"""Integration on the REAL Temporal server (namespace agentops), own throwaway queues steward-it-* only.
Activities run against a fake machine (tmp dirs + fake Docker), never the real disk."""
import asyncio, concurrent.futures, pathlib, sys, uuid
ROOT = pathlib.Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src")); sys.path.insert(0, str(ROOT / "tests/unit"))
import pytest
import jfx
from temporalio.worker import Worker
from orchestrator.client import connect
from orchestrator.steward import audit as AU, core as K, sources as S, workflows as SW

REPO = "COPUR/daily-ev-news-agent"


@pytest.fixture()
def machine(tmp_path, monkeypatch):
    c = jfx.make_cfg(tmp_path, "linux", mutate=lambda d: d["inventory"].update(min_mib=1))
    d = jfx.FakeDocker(); fx = jfx.populate(tmp_path, c, d)
    audit = AU.FileAudit(tmp_path / "audit.jsonl")
    ctx = K.Context(c, docker=d, guard=lambda: {"ok": True})
    monkeypatch.setattr(SW, "_c", lambda: c)
    monkeypatch.setattr(SW, "_steward", lambda: K.Steward(c, ctx=ctx, audit=audit, pins=set()))
    return type("M", (), {"c": c, "d": d, "fx": fx, "audit": audit})


def run(scenario):
    async def go():
        cl = await connect()
        q = f"steward-it-{uuid.uuid4().hex[:8]}"
        with concurrent.futures.ThreadPoolExecutor(max_workers=4) as ex:
            async with Worker(cl, task_queue=q, workflows=SW.WORKFLOWS, activities=SW.ACTIVITIES, activity_executor=ex):
                return await scenario(cl, q)
    return asyncio.run(go())


def wid():
    return f"steward-it-{uuid.uuid4().hex[:10]}"


def test_steward_run_dry_sweep_then_pr_close_event_then_approval(machine):
    wt = machine.fx["wts"] / "den-x"

    async def sc(cl, q):
        dry = await cl.execute_workflow(SW.StewardRun.run, {"trigger": "gui", "dry_run": True}, id=wid(), task_queue=q)
        dry["removed_after_dry"] = list(machine.d.removed)
        ev = K.Event("pr_closed", repo=REPO, branch="feature/x", pr=31, sha=machine.fx["sha"]).to_dict()
        real = await cl.execute_workflow(SW.StewardRun.run, {"event": ev, "dry_run": False}, id=wid(), task_queue=q)
        appr = await cl.execute_workflow(SW.StewardRun.run, {"approve": [str(wt / "coverage")], "actor": "ali"}, id=wid(), task_queue=q)
        return dry, real, appr
    import json
    var = pathlib.Path(machine.c["steward"]["var_dir"]); var.mkdir(parents=True, exist_ok=True)
    (var / "approvals.json").write_text(json.dumps([{"ref": str(wt / "coverage"), "module": "node", "kind": "path", "size": 1, "rule": "x"}]))
    dry, real, appr = run(sc)
    assert dry["trigger"] == "gui" and dry["report"]["dry_run"] and dry["unknown"] >= 1 and dry["removed_after_dry"] == []
    rep = real["reports"][0]
    assert rep["deleted_bytes"] > 0 and rep["failures"] == 0 and not (wt / "node_modules").exists()
    assert ("image", "sha256:pr31") in machine.d.removed
    assert appr["trigger"] == "approval" and appr["outcomes"] in (["gone"], ["deleted"])
    assert appr["remaining"] == 1          # the stopped container the dry sweep queued for approval (0.1.0: containers need approval)
    assert AU.verify(machine.audit.rows())["ok"]


def test_watch_one_pass_handles_polled_events_and_threshold(machine, monkeypatch):
    ev = K.Event("pr_closed", repo=REPO, branch="feature/x", pr=31, sha=machine.fx["sha"])
    monkeypatch.setattr(S, "poll_all", lambda srcs: ([ev], []))
    monkeypatch.setattr(S, "default_sources", lambda c: [])
    machine.c["lifecycle"]["triggers"]["threshold_free_gib"] = 10 ** 6          # force "below threshold" -> safety sweep

    async def sc(cl, q):
        return await cl.execute_workflow(SW.StewardWatch.run, {"interval_s": 1, "iterations": 1, "dry_run": True, "once": True},
                                         id=wid(), task_queue=q)
    out = run(sc)
    assert out["handled"] == 1 and out["since_inventory_s"] == 1
    recs = AU.records(machine.audit.rows())
    assert any(r["event"] == "pr_closed" and r["action"] == "plan" for r in recs)
    assert any(r["event"] == "safety_sweep" for r in recs) and machine.d.removed == []


def test_watch_runs_inventory_on_its_tick(machine, monkeypatch):
    monkeypatch.setattr(S, "poll_all", lambda srcs: ([], []))
    monkeypatch.setattr(S, "default_sources", lambda c: [])

    async def sc(cl, q):
        return await cl.execute_workflow(SW.StewardWatch.run, {"interval_s": 1, "iterations": 1, "once": True, "inventory_tick_s": 0},
                                         id=wid(), task_queue=q)
    assert run(sc)["handled"] == 0
    assert any(r["action"] == "flag_unknown" for r in AU.records(machine.audit.rows()))


def test_ensure_watch_and_schedule_on_test_ids(machine):
    c = machine.c

    async def sc(cl, q):
        c["steward"].update(queue=q, watch_workflow_id=wid(), nightly_schedule_id=f"steward-it-sched-{uuid.uuid4().hex[:6]}",
                            watch_iterations=1, watch_interval_s=3600)
        other = await SW.ensure_watch(cl, c, "steward-it-other-queue")
        try:
            await SW.ensure_watch(cl, c, "chief-den")
            raise AssertionError("a live queue must be refused")
        except ValueError:
            pass
        first = await SW.ensure_watch(cl, c, q)
        second = await SW.ensure_watch(cl, c, q)
        await cl.get_workflow_handle(c["steward"]["watch_workflow_id"]).terminate("steward-it cleanup")
        s1 = await SW.ensure_schedule(cl, c, queue=q, paused=True)
        h = cl.get_schedule_handle(c["steward"]["nightly_schedule_id"])
        paused = (await h.describe()).schedule.state.paused
        s2 = await SW.ensure_schedule(cl, c, queue=q)
        desc = await h.describe()
        await h.delete()
        return other, first, second, s1, s2, desc, paused
    other, first, second, s1, s2, desc, paused = run(sc)
    assert paused is True and s1["paused"] is True and desc.schedule.state.paused is False and s2["paused"] is False
    assert other["started"] is False and first == {"started": True} and second == {"started": False, "reason": "already running"}
    assert s1["created"] and s2.get("updated")
    spec = desc.schedule.spec
    assert spec.time_zone_name == "Asia/Dubai" and spec.calendars[0].hour[0].start == 3 and spec.calendars[0].minute[0].start == 30


def test_gui_starter_starts_a_steward_run_on_the_steward_queue(machine):
    from orchestrator import web as WEB

    async def sc(cl, q):
        machine.c["steward"]["queue"] = q
        loop = asyncio.get_running_loop()
        wid_ = await loop.run_in_executor(None, WEB.steward_start, machine.c, {"trigger": "gui", "dry_run": True, "actor": "ali"})
        return wid_, await cl.get_workflow_handle(wid_).result()
    w, res = run(sc)
    assert w.startswith("artifact-steward-gui-") and res["trigger"] == "gui" and res["report"]["dry_run"] and machine.d.removed == []
