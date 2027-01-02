"""Integration: intake workflows on the ISOLATED ACCEPTANCE Temporal only (127.0.0.1:7243 via acctemporal; the live server is
never connected to), in-process worker on a throwaway `intake-it-*` queue through intake.worker.build_worker (the same
guarded builder production uses). Real store, real adapters, real Gherkin parser; CardWorkflow activities are stubbed by
NAME for the opt-in child hand-off so no chief, Kaneo write or GUI is touched."""
import asyncio, json, pathlib, sys, uuid
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
import pytest
from temporalio import activity
import intakefx as F
from orchestrator import acctemporal as AT, config as C
from orchestrator.intake import activities as IA, model as M, ports, worker as IW
from orchestrator.intake.core import workflow_id

CFG0 = C.load(env={})


@pytest.fixture(scope="module")
def acc():
    with AT.session_lock(CFG0):
        started = AT.ensure(CFG0)
        yield
        if started:
            AT.down(CFG0)


@activity.defn(name="kaneo_card")
def s_kaneo(card_key: str) -> dict:
    return {"id": "t1", "key": card_key, "title": "stub", "status": "to-do", "description": ""}


@activity.defn(name="render_spec")
def s_spec(card: dict, intention: str) -> dict:
    return {"dir": "/tmp/none", "files": [], "kpis": [{"name": "k"}]}


@activity.defn(name="dispatch")
def s_dispatch(chief: str, card: dict, spec: dict, dry: bool) -> dict:
    return {"orders": "x", "action": "would_send", "gui_lock": "acquired+released"}


@activity.defn(name="nudge")
def s_nudge(chief: str, card_key: str, n: int) -> dict:
    return {"action": "would_nudge"}


@activity.defn(name="escalate")
def s_escalate(chief: str, card_key: str, reason: str) -> dict:
    return {"action": "would_escalate"}


STUBS = [s_kaneo, s_spec, s_dispatch, s_nudge, s_escalate]


class FakeSource(ports.SourcePort):
    name = "fake"
    supports_poll = True

    def poll(self, cursor):
        n = int(cursor or 0)
        items = [M.WorkItem("jira", f"PAY-{n + 1}", title="Ready one", family="DEN", acceptance=F.GHERKIN, kpis=F.KPIS),
                 M.WorkItem("jira", f"PAY-{n + 2}", title="Thin one", family="DEN")]
        return ports.PollResult(items=items, cursor=n + 2)


@pytest.fixture
def run_intake(tmp_path, acc):
    c = F.make_cfg(tmp_path, {"intake": {"sinks": {"jira-status": {"enabled": False}}}})
    ctx = F.make_ctx(tmp_path, c)
    ad = ports.build(ctx)
    ad["sources"]["fake"] = FakeSource(ctx, {})
    IA.configure(ctx, ad)

    def runner(scenario):
        async def go():
            cl = await AT.connect(CFG0)
            assert AT._t(CFG0)["target"].endswith(":7243") and "7233" not in AT._t(CFG0)["target"]
            q = f"intake-it-{uuid.uuid4().hex[:8]}"
            w, ex = IW.build_worker(cl, c, queue=q, extra_activities=STUBS)
            try:
                async with w:
                    return await scenario(cl, q)
            finally:
                ex.shutdown(wait=False)
        try:
            return asyncio.run(go())
        finally:
            IA.configure()
    return runner, ctx


def ready_item(sid="REQ-1", source="chat"):
    return M.WorkItem(source, sid, title="Export invoices", family="DEN", acceptance=F.GHERKIN, kpis=F.KPIS).to_dict()


async def start(cl, q, item, **extra):
    return await cl.execute_workflow("IntakeWorkflow", {"item": item, "actor": {"user": ("a" + "li"), "via": "test"}, **extra},
                                     id=workflow_id(item) + "-" + uuid.uuid4().hex[:4], task_queue=q)


def test_ready_item_is_handed_off_in_record_mode_and_status_mirrored(run_intake):
    run, ctx = run_intake
    item = ready_item()
    r = run(lambda cl, q: start(cl, q, item))
    steps = [s["step"] for s in r["steps"]]
    assert r["state"] == "handed_off" and r["dry_run"] is True
    assert steps == ["normalize", "dedupe", "gherkin_lint", "kpi_check", "kaneo_card", "handoff", "mirror_status"]
    ho = next(s for s in r["steps"] if s["step"] == "handoff")
    assert ho["action"] == "would_start_card_workflow" and ho["target_queue"] == "chief-den"
    rec = ctx.store.get(item["id"])
    assert rec["status"] == "handed_off" and rec["handoff"]["dry_run"] is True
    assert rec["sinks"][-1]["status"] == "handed_off"                     # chat-status sink (store) recorded it
    assert ctx.store.verify_audit() is True


def test_duplicate_submission_stops_after_dedupe(run_intake):
    run, _ = run_intake
    item = ready_item("REQ-2")

    async def twice(cl, q):
        await start(cl, q, item)
        return await start(cl, q, item)
    r = run(twice)
    assert r["state"] == "duplicate" and [s["step"] for s in r["steps"]] == ["normalize", "dedupe"]


def test_item_stored_by_an_entry_point_first_is_still_processed_once(run_intake):
    """Chat, MCP and webhooks store the item, then start the workflow: the first run must proceed, a re-run must not."""
    run, ctx = run_intake
    item = M.resolve_family(M.WorkItem.from_dict(ready_item("REQ-3", source="mcp")), ctx.intake["families"]).to_dict()
    ctx.store.upsert(item, owner="agent:x")                 # exactly what IntakeService.submit stores

    async def go(cl, q):
        first = await start(cl, q, item)
        return first, await start(cl, q, item)
    first, again = run(go)
    assert first["state"] == "handed_off" and [s for s in first["steps"] if s["step"] == "dedupe"][0]["outcome"] == "accepted"
    assert again["state"] == "duplicate"


def test_item_without_gherkin_or_kpis_is_never_dispatched(run_intake):
    run, ctx = run_intake
    item = M.WorkItem("mcp", "agent-x", title="Vague", family="DEN").to_dict()
    r = run(lambda cl, q: start(cl, q, item))
    assert r["state"] == "needs_refinement"
    assert "handoff" not in [s["step"] for s in r["steps"]] and "kaneo_card" not in [s["step"] for s in r["steps"]]
    lint = next(s for s in r["steps"] if s["step"] == "gherkin_lint")
    assert lint["ok"] is False
    assert ctx.store.get(item["id"])["status"] == "needs_refinement"
    assert all(e.get("event") != "handoff" for e in map(json.loads, (pathlib.Path(ctx.store.root) / "audit.jsonl").read_text().splitlines()))


def test_child_handoff_runs_card_workflow_dry_on_the_intake_queue(run_intake):
    run, ctx = run_intake
    item = M.WorkItem("kaneo", "den-7", title="Kaneo card", family="DEN", acceptance=F.GHERKIN, kpis=F.KPIS,
                      metadata={"card_key": "den-7"}).to_dict()
    r = run(lambda cl, q: start(cl, q, item, handoff_mode="child", stall_seconds=1, max_nudges=1))
    ho = next(s for s in r["steps"] if s["step"] == "handoff")
    assert ho["mode"] == "child" and ho["card_state"] == "blocked"        # no chief answered: nudged, escalated (stubs)
    assert next(s for s in r["steps"] if s["step"] == "kaneo_card")["action"] == "linked"
    assert ctx.store.get(item["id"])["handoff"]["action"] == "child_card_workflow"


def test_poll_workflow_runs_one_child_per_item_and_commits_cursor(run_intake):
    run, ctx = run_intake
    r = run(lambda cl, q: cl.execute_workflow("IntakePollWorkflow", {"source": "fake"}, id=f"intake-poll-it-{uuid.uuid4().hex[:6]}", task_queue=q))
    assert [x["state"] for x in r["items"]] == ["handed_off", "needs_refinement"] and r["truncated"] is False
    assert ctx.store.cursor("fake") == 2


def test_poll_of_disabled_source_fails_cleanly(run_intake):
    run, _ = run_intake
    from temporalio.client import WorkflowFailureError

    async def go(cl, q):
        with pytest.raises(WorkflowFailureError):
            await cl.execute_workflow("IntakePollWorkflow", {"source": "jira"}, id=f"intake-poll-it-{uuid.uuid4().hex[:6]}", task_queue=q)
        return True
    assert run(go)


def test_report_workflow_builds_and_delivers(run_intake, tmp_path):
    run, ctx = run_intake
    (tmp_path / "kpi.json").write_text(json.dumps({"status": "met", "coverage_lines": 91.0, "tests_total": 10, "failed": 0, "skipped": 0}))
    ident = {"user": "lead", "roles": ["report.po"]}
    r = run(lambda cl, q: cl.execute_workflow("ReportWorkflow", {"audience": "po_weekly", "identity": ident,
                                                                   "sinks": ["report-file", "report-json", "report-email-draft"]},
                                              id=f"report-it-{uuid.uuid4().hex[:6]}", task_queue=q))
    assert [d["action"] for d in r["deliveries"]] == ["written", "written", "error"] and r["wins"] >= 1
    assert list((tmp_path / "reports").glob("po_weekly-*.md"))


def test_worker_entrypoint_runs_against_acceptance_temporal(tmp_path, acc):
    c = F.make_cfg(tmp_path, {"intake": {"queue": f"intake-it-{uuid.uuid4().hex[:6]}"}})

    async def go():
        t = asyncio.create_task(IW.run(c, connect=lambda: AT.connect(CFG0)))
        await asyncio.sleep(2)
        assert not t.done()
        t.cancel()
        with pytest.raises((asyncio.CancelledError, Exception)):
            await t
    asyncio.run(go())
