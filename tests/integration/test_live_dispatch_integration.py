"""Integration on the ISOLATED ACCEPTANCE Temporal (127.0.0.1:7243, never the live 7233): CardWorkflow's live path
(Ali, 9 Dec 2026 15:31 + 15:34 + 15:35 Dubai) with stub activities that keep the production names and shapes:
registered healthy chief -> dispatch -> chief pulls and completes -> four merge gates -> merge -> Kaneo done; any red gate
blocks; no healthy chief queues the card; a lapsed heartbeat requeues it with an escalation; progress and card changes are
signalled. Also: IntakeWorkflow's start hand-off creates ONE CardWorkflow per card key, the Kaneo poll Schedule, and the
colocated intake worker."""
import asyncio, concurrent.futures, pathlib, sys, uuid
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[2] / "src"))
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
import pytest
from temporalio import activity
from temporalio.worker import Worker
from orchestrator import acctemporal as AT, config as C, worker as W

CFG0 = C.load(env={})
S = {}


def fresh(**kw):
    S.clear()
    S.update(calls=[], healthy=True, chief=True, ci=True, ap=True, cov=90.0, tddv=[], pragmas=0, missing=0)
    S.update(kw)


@activity.defn(name="kaneo_card")
def s_kaneo(card_key):
    return {"id": "t-" + card_key, "key": card_key, "title": "stub", "status": "to-do", "description": ""}


@activity.defn(name="render_spec")
def s_spec(card, intention):
    return {"dir": "/tmp/none", "files": [], "kpis": [{"name": "k"}]}


@activity.defn(name="dispatch")
def s_dispatch(chief, card, spec, dry):
    S["calls"].append(("dispatch_dry", dry)); return {"orders": "x", "action": "would_send", "gui_lock": "acquired+released"}


@activity.defn(name="chief_select")
def s_select(chief):
    S["calls"].append(("select", chief))
    return {"chief_id": "den-chief", "kaneo_user": "u", "task_queue": "chief-den"} if S["chief"] else {"chief_id": None}


@activity.defn(name="chief_health")
def s_health(chief_id):
    S["calls"].append(("health", chief_id)); return {"healthy": S["healthy"], "chief_id": chief_id}


@activity.defn(name="dispatch_live")
def s_dlive(chief, card, spec, sel, wid):
    S["calls"].append(("dispatch_live", sel["chief_id"], wid)); return {"action": "dispatched", "chief_id": sel["chief_id"], "orders": "o", "kaneo": {}}


@activity.defn(name="requeue")
def s_requeue(chief, card_key, chief_id, reason):
    S["calls"].append(("requeue", card_key, reason)); S["healthy"] = True
    return {"action": "requeued"}


@activity.defn(name="pr_snapshot")
def s_snap(chief, repo, pr):
    return {"pr": pr, "state": "OPEN", "head": "h" * 40, "base": "b" * 40, "checks": [], "events": [], "reviews": [],
            "merged_at": None, "merge_state": "CLEAN", "gh_identity": "stub"}


@activity.defn(name="evaluate_ci")
def s_ci(snap, chief):
    return {"ok": S["ci"], "total": 1, "failing": []}


@activity.defn(name="evaluate_approvals")
def s_ap(snap, chief):
    return {"ok": S["ap"], "approved_roles": ["cicd-devsecops"], "bdat": []}


@activity.defn(name="tdd_gate")
def s_tdd(chief, repo, snap, intention):
    return {"ok": not S["tddv"], "violations": [{"code": v, "detail": ""} for v in S["tddv"]],
            "metrics": {"kpi_status": "met", "kpis": [], "coverage_lines": S["cov"], "ignore_pragmas_added": S["pragmas"],
                        "inherited_missing": S["missing"]}}


@activity.defn(name="security_scan")
def s_sec(chief, repo, snap):
    return {"ok": True, "violations": [], "metrics": {"cve": {"new_count": 0}}}


@activity.defn(name="zerosec_scan")
def s_zs(chief, repo, snap):
    return {"ok": True, "violations": [], "metrics": {"sbom": {"new_high_critical": 0}}}


@activity.defn(name="policy_gate")
def s_pol(chief, repo, snap):
    return {"ok": True, "violations": []}


@activity.defn(name="merge_execute")
def s_mexec(chief, repo, snap, gates):
    bl = sorted(k for k, v in gates.items() if not v)
    S["calls"].append(("merge_execute", bl, sorted(gates)))
    return {"action": "blocked" if bl else "merged", "blocking": bl, "head": snap["head"]}


@activity.defn(name="kaneo_done_live")
def s_done(card, chief):
    S["calls"].append(("kaneo_done_live", card["key"])); return {"action": "moved", "card": card["key"]}


@activity.defn(name="escalate")
def s_esc(chief, key, reason):
    S["calls"].append(("escalate", reason)); return {}


@activity.defn(name="nudge")
def s_nudge(chief, key, n):
    return {}


STUBS = [s_kaneo, s_spec, s_dispatch, s_select, s_health, s_dlive, s_requeue, s_snap, s_ci, s_ap, s_tdd, s_sec, s_zs, s_pol,
         s_mexec, s_done, s_esc, s_nudge]
INP = {"chief": "DEN", "repo": "COPUR/daily-ev-news-agent", "live": True, "health_check_s": 1, "requeue_wait_s": 1,
       "intention": "den-mvp2"}


@pytest.fixture(scope="module")
def acc():
    with AT.session_lock(CFG0):
        started = AT.ensure(CFG0)
        assert AT._t(CFG0)["target"] != CFG0["temporal"]["target"]
        yield
        if started:
            AT.down(CFG0)


def run(scenario):
    async def go():
        c = await AT.connect(CFG0)
        q = f"live-acc-{uuid.uuid4().hex[:8]}"
        with concurrent.futures.ThreadPoolExecutor(max_workers=4) as ex:
            async with Worker(c, task_queue=q, workflows=W.WORKFLOWS, activities=STUBS, activity_executor=ex):
                return await scenario(c, q)
    return asyncio.run(go())


async def start(c, q, **over):
    key = over.pop("card_key", f"DEN-{uuid.uuid4().hex[:6]}")
    return await c.start_workflow("CardWorkflow", {**INP, "card_key": key, **over}, id=f"card-{key}-{uuid.uuid4().hex[:4]}", task_queue=q)


async def until(h, state, timeout=30):
    for _ in range(timeout * 10):
        st = await h.query("status")
        if st["state"] == state:
            return st
        await asyncio.sleep(0.1)
    raise AssertionError(f"state {state!r} not reached: {st}")


def complete_flow(**gate_state):
    fresh(**gate_state)

    async def sc(c, q):
        h = await start(c, q)
        await until(h, "waiting_chief")
        await h.signal("progress", {"note": "red tests pushed", "chief_id": "den-chief"})
        await h.execute_update("chief_report", {"pr": 31, "note": "ready", "chief_id": "den-chief"})
        return await h.result()
    return run(sc)


def test_live_all_green_dispatches_merges_and_moves_card(acc):
    r = complete_flow()
    assert r["state"] == "done"
    steps = [s["step"] for s in r["steps"]]
    assert steps[:3] == ["kaneo_card", "spec", "dispatch"] and "chief_progress" in steps and steps[-2:] == ["merge_execute", "kaneo_done"]
    names = [x[0] for x in S["calls"]]
    assert "dispatch_dry" not in names and names.index("dispatch_live") < names.index("merge_execute") < names.index("kaneo_done_live")
    mex = [x for x in S["calls"] if x[0] == "merge_execute"][0]
    assert mex[1] == [] and mex[2] == sorted(["ci_green", "coverage_gt_85_no_exclusions", "cumulative_manifest_pass",
                                              "architect_approval_on_head", "tdd", "security", "policy"])


@pytest.mark.parametrize("state,gate", [({"ci": False}, "ci_green"), ({"cov": 85.0}, "coverage_gt_85_no_exclusions"),
                                         ({"pragmas": 1}, "coverage_gt_85_no_exclusions"),
                                         ({"tddv": ["test_removed"]}, "cumulative_manifest_pass"),
                                         ({"tddv": ["new_skip"]}, "cumulative_manifest_pass"),
                                         ({"ap": False}, "architect_approval_on_head")])
def test_any_red_gate_blocks_the_merge(acc, state, gate):
    r = complete_flow(**state)
    assert r["state"] == "blocked"
    mex = [x for x in S["calls"] if x[0] == "merge_execute"][0]
    assert gate in mex[1]
    assert not any(x[0] == "kaneo_done_live" for x in S["calls"])
    assert any(x[0] == "escalate" and "merge blocked" in x[1] for x in S["calls"])


def test_no_healthy_chief_queues_the_card_until_one_registers(acc):
    fresh(chief=False)

    async def sc(c, q):
        h = await start(c, q)
        await until(h, "queued")
        S["chief"] = True
        await until(h, "waiting_chief")
        await h.signal("abort", "test over")
        return await h.result()
    r = run(sc)
    assert any(x[0] == "escalate" and "no registered healthy chief" in x[1] for x in S["calls"])
    assert sum(1 for x in S["calls"] if x[0] == "escalate" and "no registered" in x[1]) == 1     # escalated once, not per retry
    assert any(x[0] == "dispatch_live" for x in S["calls"])


def test_lapsed_heartbeat_requeues_and_redispatches(acc):
    fresh()

    async def sc(c, q):
        h = await start(c, q, card_key="DEN-77")
        await until(h, "waiting_chief")
        S["healthy"] = False
        for _ in range(100):
            if any(x[0] == "requeue" for x in S["calls"]):
                break
            await asyncio.sleep(0.1)
        await until(h, "waiting_chief")
        await h.signal("card_changed", {"idempotency_key": "k2"})
        await h.signal("abort", "test over")
        return await h.result()
    r = run(sc)
    rq = [x for x in S["calls"] if x[0] == "requeue"]
    assert rq and rq[0][1] == "DEN-77" and "heartbeat" in rq[0][2]
    assert sum(1 for x in S["calls"] if x[0] == "dispatch_live") >= 2
    steps = [s["step"] for s in r["steps"]]
    assert "requeued" in steps and "card_changed" in steps


def test_report_without_pr_is_escalated_not_merged(acc):
    fresh()

    async def sc(c, q):
        h = await start(c, q)
        await until(h, "waiting_chief")
        await h.execute_update("chief_report", {"note": "nothing to merge"})
        return await h.result()
    r = run(sc)
    assert r["state"] == "reported_no_pr" and not any(x[0] == "merge_execute" for x in S["calls"])


def test_dry_run_input_overrides_live(acc):
    fresh()

    async def sc(c, q):
        h = await start(c, q, dry_run=True, mode="durability", pr=None, stall_seconds=30)
        await until(h, "waiting_chief")
        await h.execute_update("chief_report", {"note": "x"})
        return await h.result()
    r = run(sc)
    assert r["state"] == "done_dry_run" and ("dispatch_dry", True) in S["calls"]
    assert not any(x[0] == "dispatch_live" for x in S["calls"])


# ------------------------------------------------------------------ intake start hand-off, schedule, colocated worker
def test_intake_start_handoff_creates_one_card_workflow_per_card_key(acc, tmp_path):
    import intakefx as F
    from orchestrator.intake import activities as IA, model as M, worker as IW
    c = F.make_cfg(tmp_path, {"intake": {"dry_run": False, "handoff": {"mode": "start"}}})
    suffix = uuid.uuid4().hex[:6]
    seen = []

    async def scenario(cl, q):
        real = IA.CardStarter(lambda: AT.connect(CFG0))

        def starter(wid, queue, inp):
            seen.append((wid, queue))
            return real(f"{wid}-{suffix}", q, inp)                  # the family queue is replaced by this test's queue
        IA.configure(F.make_ctx(tmp_path, c), card_starter=starter)
        iq = f"intake-acc-{uuid.uuid4().hex[:8]}"
        c2 = F.merge(c, {"intake": {"queue": iq}})
        w, ex = IW.build_worker(cl, c2, queue=iq, extra_activities=STUBS)
        async with w:
            desc = "Card\n```gherkin\n" + F.GHERKIN + "```\nKPI: coverage >= 85\n"
            outs = []
            for rev in ("one", "two"):
                wi = M.WorkItem(source="kaneo", source_id="DEN-950", title=f"Fifty {rev}", description=desc, family="DEN",
                                kaneo_project="DEN", acceptance=M.extract_gherkin(desc), kpis=M.parse_kpis(desc),
                                metadata={"card_key": "DEN-950", "task_id": "t-950"}).to_dict()
                h = await cl.start_workflow("IntakeWorkflow", {"item": wi, "actor": {"user": "source:kaneo"}, "handoff_mode": "start"},
                                            id=f"intake-{wi['id']}-{wi['idempotency_key'][:12]}-{suffix}", task_queue=iq)
                outs.append(await h.result())
            card = cl.get_workflow_handle(f"card-DEN-950-{suffix}")
            await until(card, "waiting_chief")
            st = await card.query("status")
            await card.signal("abort", "test over")
            ex.shutdown(wait=False)
            return outs, st
    fresh()
    outs, st = run(scenario)
    IA.configure()
    actions = [next(s for s in o["steps"] if s["step"] == "handoff")["action"] for o in outs]
    assert actions == ["started", "signalled_existing"]
    assert seen == [("card-DEN-950", "chief-den"), ("card-DEN-950", "chief-den")]
    assert "card_changed" in st["steps"]


def test_kaneo_poll_schedule_is_created_once_and_updated(acc):
    from orchestrator.intake import service as SV

    async def sc(cl, q):
        sid = f"intake-poll-kaneo-{uuid.uuid4().hex[:6]}"
        c = C.load(env={"CHIEF_PROFILE": "live"})
        a = await SV.ensure_schedule(cl, c, "kaneo", schedule_id=sid)
        b = await SV.ensure_schedule(cl, c, "kaneo", schedule_id=sid)
        h = cl.get_schedule_handle(sid)
        d = await h.describe()
        await h.delete()
        return a, b, d
    a, b, d = run(sc)
    assert (a, b) == ("created", "updated")
    assert d.schedule.action.workflow == "IntakePollWorkflow" and d.schedule.action.task_queue == "intake"
    assert d.schedule.spec.intervals[0].every.total_seconds() == C.load(env={"CHIEF_PROFILE": "live"})["intake"]["sources"]["kaneo"]["poll_interval_s"]


def test_colocated_intake_worker_runs_beside_the_den_worker(acc):
    async def sc(cl, q):
        c = C.load(env={"CHIEF_PROFILE": "live"})
        c["worker"]["queue"] = c["intake"]["colocate_on"]
        ws = W.build_workers(cl, c)
        c2 = C.load(env={}); c2["worker"]["queue"] = "chief-measure-x"
        return [w.task_queue for w in ws], [w.task_queue for w in W.build_workers(cl, c2)]
    both, one = run(sc)
    assert both == ["chief-den", "intake"] and one == ["chief-measure-x"]
