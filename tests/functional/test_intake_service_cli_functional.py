"""Service entrypoint: adapters listing, local report delivery with RBAC roles of the local operator, usage, http bring-up,
poll start through an injected (fake) Temporal client, worker/mcp dispatch."""
import asyncio, io, json, pathlib, sys
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
import pytest
import intakefx as F
from orchestrator import config as C
from orchestrator.intake import service as SV


@pytest.fixture
def cfg(tmp_path, monkeypatch):
    c = F.make_cfg(tmp_path)
    monkeypatch.setattr(C, "cfg", lambda reload=False: c)
    return c


def test_adapters_and_usage(cfg):
    out = io.StringIO()
    assert SV.main(["adapters"], out=out) == 0
    d = json.loads(out.getvalue())
    assert "jira" in d["registered"]["source"] and d["enabled"]["sources"] == ["chat", "mcp"]
    assert SV.main(["bogus"], out=io.StringIO()) == 2


def test_report_cli_writes_files_and_refuses_disabled_sink(cfg, tmp_path):
    out = io.StringIO()
    assert SV.main(["report", "po_weekly"], out=out) == 0
    d = json.loads(out.getvalue())
    assert [x["action"] for x in d["deliveries"]] == ["written", "written"]
    assert list((tmp_path / "reports").glob("po_weekly-*.md")) and list((tmp_path / "reports/json").glob("po_weekly-latest.json"))
    out = io.StringIO()
    assert SV.main(["report", "stakeholder_weekly", "report-email-draft"], out=out) == 1
    assert json.loads(out.getvalue())["deliveries"][0]["error"] == "sink not enabled"


def test_report_cli_records_rbac_refusal(tmp_path, monkeypatch):
    c = F.make_cfg(tmp_path, {"reports": {"local_operator_roles": ["report.engineering"]}})
    monkeypatch.setattr(C, "cfg", lambda reload=False: c)
    from temporalio.exceptions import ApplicationError
    with pytest.raises(ApplicationError, match="lacks role"):
        SV.main(["report", "po_weekly"], out=io.StringIO())
    c2 = F.make_cfg(tmp_path, {"intake": {"sinks": {"report-file": {"audiences": ["engineering_daily"]}}}})
    monkeypatch.setattr(C, "cfg", lambda reload=False: c2)
    out = io.StringIO()
    SV.main(["report", "po_weekly"], out=out)
    acts = {x["sink"]: x["action"] for x in json.loads(out.getvalue())["deliveries"]}
    assert acts == {"report-file": "refused", "report-json": "written"}


def test_http_poll_worker_and_mcp_dispatch(cfg, monkeypatch):
    out = io.StringIO()
    assert SV.main(["http"], out=out, connect=None, serve=False) == 0 and "intake http on 127.0.0.1" in out.getvalue()
    seen = {}

    class H:
        async def result(self):
            return {"source": "jira", "items": []}

    class Cl:
        async def start_workflow(self, wf, arg, id, task_queue):
            seen.update(wf=wf, arg=arg, q=task_queue)
            return H()

    async def connect():
        return Cl()
    out = io.StringIO()
    assert SV.main(["poll", "jira"], out=out, connect=connect) == 0
    assert seen["wf"] == "IntakePollWorkflow" and seen["q"] == "intake" and seen["arg"]["source"] == "jira"
    from orchestrator.intake import mcp, worker
    called = []

    async def fake_run(c, conn):
        called.append("worker")
    monkeypatch.setattr(worker, "run", fake_run)
    monkeypatch.setattr(mcp, "main", lambda **kw: called.append("mcp") or 0)
    assert SV.main(["worker"], connect=connect) == 0 and SV.main(["mcp-stdio"], connect=connect) == 0
    assert called == ["worker", "mcp"]
