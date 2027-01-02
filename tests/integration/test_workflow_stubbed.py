"""Integration (real Temporal server, in-process worker) with stub activities: deterministic branch coverage of
CardWorkflow / ChiefWorkflow / SweepWorkflow. Stub activities keep the production activity NAMES and shapes."""
import asyncio, concurrent.futures, pathlib, sys, uuid
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[2] / "src"))
import pytest
from temporalio import activity
from temporalio.client import WorkflowUpdateFailedError
from temporalio.worker import Worker
from orchestrator.client import connect
from orchestrator import worker as W

OK = {"ok": True, "violations": []}
STATE = {"calls": [], "tdd": None, "sec": None, "pol": None, "ci": True, "ap": True}


def fresh(**kw):
    STATE.update(calls=[], tdd={**OK, "metrics": {"kpi_status": "met", "kpis": [], "coverage_lines": 90.0}},
                 sec={**OK, "metrics": {"cve": {"new_count": 0}}}, pol=dict(OK), ci=True, ap=True)
    STATE.update(kw)


@activity.defn(name="kaneo_card")
def s_kaneo(card_key: str) -> dict:
    return {"id": "t1", "key": card_key, "title": "stub", "status": "in-progress", "description": ""}


@activity.defn(name="render_spec")
def s_spec(card: dict, intention: str) -> dict:
    return {"dir": "/tmp/none", "files": [], "kpis": [{"name": "k"}]}


@activity.defn(name="dispatch")
def s_dispatch(chief: str, card: dict, spec: dict, dry: bool) -> dict:
    return {"orders": "x", "action": "would_send", "gui_lock": "acquired+released"}


@activity.defn(name="pr_snapshot")
def s_snap(chief: str, repo: str, pr: int) -> dict:
    return {"pr": pr, "state": "OPEN", "head": "h" * 40, "base": "b" * 40, "checks": [], "events": [], "reviews": [],
            "merged_at": None, "merge_state": "CLEAN", "gh_identity": "stub"}


@activity.defn(name="evaluate_ci")
def s_ci(snap: dict, chief: str) -> dict:
    return {"ok": STATE["ci"], "total": 1, "failing": []}


@activity.defn(name="evaluate_approvals")
def s_ap(snap: dict, chief: str) -> dict:
    return {"ok": STATE["ap"], "approved_roles": ["cicd-devsecops"], "bdat": []}


@activity.defn(name="tdd_gate")
def s_tdd(chief, repo, snap, intention):
    return STATE["tdd"]


@activity.defn(name="security_scan")
def s_sec(chief, repo, snap):
    return STATE["sec"]


@activity.defn(name="zerosec_scan")
def s_zs(chief, repo, snap):
    return {"ok": True, "violations": [], "metrics": {"sbom": {"new_high_critical": 0}}}


@activity.defn(name="policy_gate")
def s_pol(chief, repo, snap):
    return STATE["pol"]


@activity.defn(name="merge_decision")
def s_merge(chief, repo, snap, verdicts, dry):
    bl = sorted(k for k, v in verdicts.items() if not v)
    STATE["calls"].append(("merge", bl))
    return {"action": "blocked" if bl else "would_merge", "blocking": bl, "head": snap["head"]}


@activity.defn(name="kaneo_done")
def s_done(card, dry):
    STATE["calls"].append(("done", card["key"]))
    return {"action": "would_move", "card": card["key"]}


@activity.defn(name="nudge")
def s_nudge(chief, key, n):
    STATE["calls"].append(("nudge", n)); return {}


@activity.defn(name="escalate")
def s_esc(chief, key, reason):
    STATE["calls"].append(("escalate", reason)); return {}


@activity.defn(name="mac_guard")
def s_guard() -> dict:
    return {"ok": True, "reason": "stub"}


@activity.defn(name="list_open_prs")
def s_list(chief: str, repo: str) -> dict:
    return {"prs": [{"number": 25, "title": "[DEN-87] stub", "card": "DEN-87"}], "gh_identity": "stub"}


@activity.defn(name="record_sweep")
def s_record(report: dict) -> dict:
    return {"recorded": True}


STUBS = [s_list, s_record, s_kaneo, s_spec, s_dispatch, s_snap, s_ci, s_ap, s_tdd, s_sec, s_zs, s_pol, s_merge, s_done, s_nudge, s_esc, s_guard]
INP = {"chief": "DEN", "card_key": "DEN-1", "repo": "x/y", "pr": 7, "mode": "replay", "mvp": "MVP-2", "intention": "den-mvp2"}


def scenario_runner(fn):
    async def go():
        c = await connect()
        q = f"stub-{uuid.uuid4().hex[:8]}"
        with concurrent.futures.ThreadPoolExecutor(max_workers=4) as ex:
            async with Worker(c, task_queue=q, workflows=W.WORKFLOWS, activities=STUBS, activity_executor=ex):
                return await fn(c, q)
    return asyncio.run(go())


def start(c, q, **over):
    return c.start_workflow("CardWorkflow", {**INP, **over}, id=f"stub-{uuid.uuid4().hex[:8]}", task_queue=q)


def run_card(**over):
    async def fn(c, q):
        return await (await start(c, q, **over)).result()
    return scenario_runner(fn)


def test_all_green_reaches_done_dry_run():
    fresh()
    r = run_card()
    assert r["state"] == "done_dry_run" and r["kpi_status"] == "met"
    assert ("done", "DEN-1") in STATE["calls"]


def test_security_block_blocks_merge_and_escalates():
    fresh(sec={"ok": False, "violations": [{"code": "new_cve"}], "metrics": {"cve": {"new_count": 2}}})
    r = run_card()
    assert r["state"] == "blocked"
    assert ("merge", ["security"]) in STATE["calls"]
    assert any(c[0] == "escalate" for c in STATE["calls"]) and not any(c[0] == "done" for c in STATE["calls"])


def test_coverage_below_85_blocks_even_if_tdd_ok():
    fresh(tdd={**OK, "metrics": {"kpi_status": "met", "kpis": [], "coverage_lines": 70.0}})
    r = run_card()
    assert r["state"] == "blocked" and ("merge", ["coverage>=85"]) in STATE["calls"]


def test_failing_ci_and_missing_approvals_and_policy_each_block():
    fresh(ci=False, ap=False, pol={"ok": False, "violations": [{"code": "force_push"}]})
    r = run_card()
    assert r["state"] == "blocked"
    assert ("merge", ["approvals", "ci", "policy"]) in STATE["calls"]


def test_require_human_waits_for_signal():
    fresh()

    async def fn(c, q):
        h = await start(c, q, require_human=True)
        await asyncio.sleep(2)
        assert (await h.query("status"))["state"] == "gating"
        await h.signal("human_approval", ("a" + "li"))
        return await h.result()
    assert scenario_runner(fn)["state"] == "done_dry_run"


def test_report_driven_flow_uses_pr_from_chief_report_and_rejects_bad_report():
    fresh()

    async def fn(c, q):
        h = await start(c, q, pr=None, mode="replay", stall_seconds=600)
        await asyncio.sleep(1.5)
        with pytest.raises(WorkflowUpdateFailedError):
            await h.execute_update("chief_report", {"bogus": 1})
        out = await h.execute_update("chief_report", {"pr": 9, "note": "local green"})
        assert out["accepted"] is True
        return await h.result()
    r = scenario_runner(fn)
    assert r["state"] == "done_dry_run" and "chief_report" in [s["step"] for s in r["steps"]]


def test_stall_nudges_then_escalates_to_blocked():
    fresh()
    r = run_card(pr=None, stall_seconds=1, max_nudges=2)
    assert r["state"] == "blocked" and r["nudges"] == 2
    assert [c for c in STATE["calls"] if c[0] == "nudge"] == [("nudge", 1), ("nudge", 2)]
    assert any(c[0] == "escalate" and "stalled" in c[1] for c in STATE["calls"])


def test_abort_signal_ends_the_wait_without_done():
    fresh()

    async def fn(c, q):
        h = await start(c, q, pr=None, stall_seconds=600)
        await asyncio.sleep(1.5)
        await h.signal("abort", ("a" + "li said stop"))
        return await h.result()
    r = scenario_runner(fn)
    assert r["state"] != "done_dry_run" and not any(c[0] == "done" for c in STATE["calls"])


def test_chief_workflow_runs_cards_within_wip_and_reports_board():
    fresh()

    async def fn(c, q):
        h = await c.start_workflow("ChiefWorkflow", {"chief": "DEN", "wip": 1, "queue": []}, id=f"chief-{uuid.uuid4().hex[:6]}", task_queue=q)
        for i in (1, 2):
            await h.signal("enqueue", {**INP, "card_key": f"DEN-{i}"})
        peak = 0
        for _ in range(80):
            b = await h.query("board")
            peak = max(peak, b["running"])
            if b["done"] == 2:
                break
            await asyncio.sleep(0.25)
        await h.terminate("test done")
        return {**b, "peak": peak}
    b = scenario_runner(fn)
    assert b["peak"] <= 1, "WIP cap of 1 was exceeded"
    assert b["done"] == 2 and b["running"] == 0 and b["queued"] == []


def test_sweep_workflow_checks_mac_guard():
    fresh()

    async def fn(c, q):
        return await c.execute_workflow("SweepWorkflow", {"chief": "DEN"}, id=f"sw-{uuid.uuid4().hex[:6]}", task_queue=q)
    r = scenario_runner(fn)
    assert r["guard"] == {"ok": True, "reason": "stub"} and r["chief"] == "DEN"   # same check as before
    # Phase 1: the sweep now also gates every open PR (dry run, never merges)
    assert r["state"] == "done_dry_run" and r["dry_run"] is True and r["merged_on_github"] is False
    assert [p["pr"] for p in r["prs"]] == [25]


def test_durability_mode_finishes_after_report_without_pr_steps():
    fresh()

    async def fn(c, q):
        h = await start(c, q, pr=None, mode="durability", stall_seconds=600)
        await asyncio.sleep(1.5)
        await h.execute_update("chief_report", {"note": "done locally"})
        return await h.result()
    r = scenario_runner(fn)
    assert r["state"] == "done_dry_run" and "pr_watch" not in [s["step"] for s in r["steps"]]
