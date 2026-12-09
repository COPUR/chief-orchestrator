"""IntakeService: strict validation, idempotent submit, ownership on refine/attach, status/list views, starter contract."""
import pathlib, sys
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
import pytest
import intakefx as F
from orchestrator.intake import core as IC, model as M

U1 = {"user": "agent:a", "roles": ["intake.submit"]}
U2 = {"user": "agent:b", "roles": ["intake.submit"]}
ADMIN = {"user": "agent:root", "roles": ["intake.admin"]}


@pytest.fixture
def svc(tmp_path):
    c = F.make_cfg(tmp_path)
    started = []
    s = IC.IntakeService(c, F.make_ctx(tmp_path, c).store, starter=lambda item, actor: started.append((item["id"], actor)) or IC.workflow_id(item))
    s.started = started
    return s


def item(**kw):
    return {"source": "mcp", "source_id": "a-1", "title": "T", "family": "DEN", "acceptance": F.GHERKIN, "kpis": F.KPIS, **kw}


def test_submit_ready_then_duplicate_then_update(svc):
    r = svc.submit(item(), U1)
    assert r["status"] == "ready" and r["outcome"] == "created" and r["dispatchable"] and r["workflow_id"].startswith("intake-wi-")
    assert svc.submit(item(), U1)["outcome"] == "duplicate" and len(svc.started) == 1
    r2 = svc.submit(item(kpis=[]), U1)
    assert r2["status"] == "needs_refinement" and r2["revision"] == 2 and not r2["dispatchable"]
    assert svc.started[0][1] == {"user": "agent:a", "via": "", "roles": ["intake.submit"]}
    assert svc.store.get(r["id"])["item"]["chief"] == "DEN"


def test_refine_and_attach_enforce_ownership(svc):
    r = svc.submit(item(acceptance=""), U1)
    with pytest.raises(IC.Forbidden):
        svc.refine(r["id"], {"acceptance": F.GHERKIN}, U2)
    with pytest.raises(M.ValidationError, match="not refinable"):
        svc.refine(r["id"], {"source": "jira"}, U1)
    assert svc.refine(r["id"], {"acceptance": F.GHERKIN}, U1)["status"] == "ready"
    url = "https://www.figma.com/design/FIGMAFAKEFILE0000000/x?node-id=1-2"
    assert svc.attach_design_ref(r["id"], url, ADMIN)["outcome"] == "updated"
    assert svc.attach_design_ref(r["id"], url, U1)["outcome"] == "duplicate"
    rec = svc.store.get(r["id"])
    assert rec["owner"] == "agent:a" and rec["item"]["design_refs"][0]["node_id"] == "1:2"


def test_status_and_list_views(svc):
    r = svc.submit(item(), U1)
    st = svc.status(r["id"])
    assert st["status"] == "ready" and st["source_id"] == "a-1" and st["card"] is None
    assert [x["id"] for x in svc.list()] == [r["id"]] and svc.list(owner="agent:b") == []


def test_temporal_starter_guards_queue_and_passes_handoff_config(tmp_path):
    c = F.make_cfg(tmp_path)
    calls = {}

    class Cl:
        async def start_workflow(self, wf, arg, id, task_queue):
            calls.update(wf=wf, arg=arg, id=id, q=task_queue)
            return type("H", (), {"id": id})()

    async def connect():
        return Cl()
    st = IC.TemporalStarter(c, connect)
    d = M.WorkItem("mcp", "x-1", title="t").to_dict()
    assert st(d, {"user": "u"}) == IC.workflow_id(d)
    assert calls["wf"] == "IntakeWorkflow" and calls["q"] == "intake" and calls["arg"]["handoff_mode"] == "record"
    c2 = F.make_cfg(tmp_path)
    c2["intake"]["queue"] = "chief-den"
    with pytest.raises(F.C.ConfigError):
        IC.TemporalStarter(c2, connect)


def test_starter_tolerates_already_started(tmp_path):
    from temporalio.exceptions import WorkflowAlreadyStartedError
    c = F.make_cfg(tmp_path)

    class Cl:
        async def start_workflow(self, *a, **k):
            raise WorkflowAlreadyStartedError("intake-x", "IntakeWorkflow")

    async def connect():
        return Cl()
    d = M.WorkItem("mcp", "x-2", title="t").to_dict()
    assert IC.TemporalStarter(c, connect)(d, {}) == IC.workflow_id(d)


def test_context_builds_from_config(tmp_path):
    c = F.make_cfg(tmp_path)
    ctx = IC.context(c, env={})
    assert ctx.store.root == pathlib.Path(F.C.intake(c)["store_dir"]) and ctx.http("https://x", {}).base == "https://x"
