"""Integration: SweepWorkflow on the real Temporal server (in-process worker) with stub activities: deterministic gate verdicts."""
import asyncio, concurrent.futures, pathlib, sys, uuid
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[2] / "src"))
from temporalio import activity
from temporalio.worker import Worker
from orchestrator.client import connect
from orchestrator import worker as W

OK = {"ok": True, "violations": []}
S = {}


def reset(**kw):
    S.clear()
    S.update(guard_ok=True, identity="keychain:chief.den.github-pat", recorded=[], merges=[],
             prs=[{"number": 30, "title": "[DEN-94] adr", "card": "DEN-94", "isDraft": False},
                  {"number": 31, "title": "[DEN-95] media", "card": "DEN-95", "isDraft": False},
                  {"number": 32, "title": "mongo", "card": None, "isDraft": False}],
             ci={30: True, 31: False, 32: True}, tdd_ok={30: True, 31: True, 32: True}, cov={30: 90.0, 31: 91.0, 32: 92.0})
    S.update(kw)


@activity.defn(name="mac_guard")
def a_guard():
    return {"ok": S["guard_ok"], "reason": "test"}


@activity.defn(name="list_open_prs")
def a_list(chief, repo):
    return {"prs": S["prs"], "gh_identity": S["identity"], "report_only": S.get("report_only", [])}


@activity.defn(name="pr_snapshot")
def a_snap(chief, repo, pr):
    if pr in S.get("snap_fail", []):
        raise RuntimeError("gh pr view failed: Could not resolve to a PullRequest")
    return {"pr": pr, "state": S.get("snap_state", {}).get(pr, "OPEN"), "head": f"{pr:040x}", "base": "b" * 40, "checks": [], "events": [], "reviews": [],
            "merged_at": None, "merge_state": "CLEAN", "gh_identity": S["identity"]}


@activity.defn(name="evaluate_ci")
def a_ci(snap, chief):
    return {"ok": S["ci"][snap["pr"]], "total": 3, "failing": [] if S["ci"][snap["pr"]] else [{"name": "Quality"}]}


@activity.defn(name="evaluate_approvals")
def a_ap(snap, chief):
    return {"ok": True, "approved_roles": ["cicd-devsecops"], "bdat": []}


@activity.defn(name="tdd_gate")
def a_tdd(chief, repo, snap, intention):
    return {"ok": S["tdd_ok"][snap["pr"]], "violations": [], "metrics": {"kpi_status": "met", "kpis": [], "coverage_lines": S["cov"][snap["pr"]]}}


@activity.defn(name="security_scan")
def a_sec(chief, repo, snap):
    return {"ok": True, "violations": [], "metrics": {"cve": {"new_count": 0}}}


@activity.defn(name="zerosec_scan")
def a_zs(chief, repo, snap):
    return {"ok": True, "violations": [], "metrics": {"foxguard": {"new_critical": 0, "new_high": 2 if snap["pr"] == 31 else 0}, "sbom": {"new_high_critical": 0}}}


@activity.defn(name="policy_gate")
def a_pol(chief, repo, snap):
    return dict(OK)


@activity.defn(name="merge_decision")
def a_merge(chief, repo, snap, verdicts, dry):
    assert dry is True
    bl = sorted(k for k, v in verdicts.items() if not v)
    S["merges"].append((snap["pr"], bl))
    return {"action": "blocked" if bl else "would_merge", "blocking": bl, "head": snap["head"]}


@activity.defn(name="record_sweep")
def a_rec(report):
    S["recorded"].append(report); return {"recorded": True}


STUBS = [a_guard, a_list, a_snap, a_ci, a_ap, a_tdd, a_sec, a_zs, a_pol, a_merge, a_rec]


def run(inp):
    async def go():
        c = await connect()
        q = f"sw-{uuid.uuid4().hex[:8]}"
        with concurrent.futures.ThreadPoolExecutor(max_workers=4) as ex:
            async with Worker(c, task_queue=q, workflows=W.WORKFLOWS, activities=STUBS, activity_executor=ex):
                return await c.execute_workflow("SweepWorkflow", inp, id=f"sweep-{uuid.uuid4().hex[:6]}", task_queue=q)
    return asyncio.run(go())


def test_sweep_gates_every_open_pr_and_blocks_failing_ci_dry_run_only():
    reset()
    r = run({"chief": "DEN"})
    got = {p["pr"]: p for p in r["prs"]}
    assert sorted(got) == [30, 31, 32]
    assert got[30]["decision"] == "would_merge" and got[32]["decision"] == "would_merge"
    assert got[31]["decision"] == "blocked" and got[31]["blocking"] == ["ci"]
    assert got[31]["recorded"]["foxguard_high_new"] == 2          # high SAST findings recorded, not blocking
    assert got[30]["card"] == "DEN-94"
    assert r["merged_on_github"] is False and r["dry_run"] is True
    assert len(S["recorded"]) == 1


def test_sweep_defers_when_mac_guard_not_ok():
    reset(guard_ok=False)
    r = run({"chief": "DEN"})
    assert r["state"] == "deferred" and r["prs"] == [] and S["merges"] == []


def test_sweep_only_filter_and_coverage_block():
    reset(cov={30: 90.0, 31: 60.0, 32: 92.0})
    r = run({"chief": "DEN", "only": [31]})
    assert [p["pr"] for p in r["prs"]] == [31]
    assert r["prs"][0]["decision"] == "blocked" and set(r["prs"][0]["blocking"]) == {"ci", "coverage>=85"}


# ---- report-only mode (the owner 9 Dec 07:57: another worker is changing PRs #30/#31/#32; the sweep may only READ them) ----
def reset_ro(**kw):
    reset(report_only=[30, 31, 32], **kw)
    S["prs"] = S["prs"] + [{"number": 18, "title": "bump", "card": None, "isDraft": False}]
    S["ci"][18] = True; S["tdd_ok"][18] = True; S["cov"][18] = 90.0


def test_report_only_prs_are_read_and_recorded_but_never_given_a_merge_decision():
    reset_ro()
    r = run({"chief": "DEN"})
    got = {p["pr"]: p for p in r["prs"]}
    for n in (30, 31, 32):
        assert got[n]["mode"] == "report_only" and got[n]["decision"] == "report_only"
        assert got[n]["actions"] == [] and "would_block" in got[n]
    assert not [m for m in S["merges"] if m[0] in (30, 31, 32)]       # merge_decision activity never ran for them
    assert got[31]["would_block"] == ["ci"] and got[30]["would_block"] == []
    assert got[18]["mode"] == "normal" and got[18]["decision"] == "would_merge"   # other PRs unchanged
    assert r["report_only_prs"] == [30, 31, 32] and r["merged_on_github"] is False


def test_report_only_comes_from_sweep_input_too():
    reset()
    r = run({"chief": "DEN", "report_only": [31]})
    got = {p["pr"]: p for p in r["prs"]}
    assert got[31]["decision"] == "report_only" and got[30]["decision"] == "would_merge"


def test_report_only_pr_that_vanished_or_merged_is_recorded_not_failed(monkeypatch=None):
    reset_ro()
    S["snap_state"] = {30: "MERGED"}
    r = run({"chief": "DEN"})
    p30 = {p["pr"]: p for p in r["prs"]}[30]
    assert p30["pr_state"] == "MERGED" and p30["decision"] == "report_only"


def test_one_pr_failing_to_read_does_not_fail_the_sweep_and_is_recorded():
    reset_ro()
    S["snap_fail"] = [32]     # e.g. PR #32 closed and recreated under another number mid-sweep
    r = run({"chief": "DEN"})
    got = {p["pr"]: p for p in r["prs"]}
    assert got[32]["decision"] == "error" and "PullRequest" in got[32]["error"] and got[32]["actions"] == []
    assert got[31]["decision"] == "report_only" and got[18]["decision"] == "would_merge"
