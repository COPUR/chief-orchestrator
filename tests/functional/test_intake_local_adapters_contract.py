"""Contract kit for the local adapters: Kaneo source (read-only SQL through an injected runner) and sink (assign-only:
live delivery refused), chat and MCP push-only sources, the store status sink, and the file / JSON / e-mail draft report
sinks (drafts only, never sent)."""
import json, pathlib, subprocess, sys, types
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
import pytest
import intakefx as F
from orchestrator.intake import contract_kit as K, model as M, ports
from orchestrator.intake.adapters import kaneo as KA, local as L

ROWS = "\x1f".join(["t1", "101", "Publish digest", "to-do", "Body\n```gherkin\n" + F.GHERKIN + "```\nKPI: coverage >= 85", "DEN"]) + "\x1e" + \
       "\x1f".join(["t2", "102", "Untitled idea", "to-do", "no acceptance", "DEN"]) + "\x1e"


def fake_run(calls, rc=0, out=ROWS):
    def run(cmd, **kw):
        calls.append(cmd)
        return types.SimpleNamespace(returncode=rc, stdout=out, stderr="boom token=abcdefghijklmnop")
    return run


def report(aud="po_weekly"):
    return {"audience": aud, "generated_at": "2026-12-09T10:00:00+00:00", "window": {"from": "2026-12-02T10:00:00+00:00", "to": "2026-12-09T10:00:00+00:00", "days": 7},
            "numbers": {"ci": {"coverage": {"value": 97.6, "source": "kpi.json"}, "x": {"value": None, "source": "s", "reason": "no data"}}},
            "wins": ["w"], "risks": [], "asks": ["a"], "dora": {"deployment_frequency": {"value": 0.5, "source": "log", "note": "n"}}}


class TestKaneoSourceContract(K.SourcePortContract):
    adapter_name = "kaneo"

    def make_source(self, tmp_path):
        self.calls = []
        c = F.make_cfg(tmp_path, {"intake": {"sources": {"kaneo": {"enabled": True, "projects": ["DEN"]}}}})
        return KA.KaneoSource(F.make_ctx(tmp_path, c, run=fake_run(self.calls)), c["intake"]["sources"]["kaneo"], "kaneo")


class TestKaneoSinkContract(K.SinkPortContract):
    adapter_name = "kaneo"

    def make_sink(self, tmp_path):
        c = F.make_cfg(tmp_path)
        return KA.KaneoSink(F.make_ctx(tmp_path, c), {"card_key": "DEN-1", "audiences": ["po_weekly"]}, "kaneo-contract")

    def payloads(self):
        it = M.WorkItem("kaneo", "DEN-101", metadata={"card_key": "DEN-101"}).to_dict()
        return [{"type": "status", "item": it, "status": "handed_off", "detail": {"card": "DEN-101"}},
                {"type": "report", "audience": "po_weekly", "report": report()}]


class TestChatSourceContract(K.SourcePortContract):
    adapter_name = "chat"

    def make_source(self, tmp_path):
        c = F.make_cfg(tmp_path)
        return L.ChatSource(F.make_ctx(tmp_path, c), {}, "chat")


class TestMcpSourceContract(K.SourcePortContract):
    adapter_name = "mcp"

    def make_source(self, tmp_path):
        c = F.make_cfg(tmp_path)
        return L.McpSource(F.make_ctx(tmp_path, c), {}, "mcp")


class TestStoreSinkContract(K.SinkPortContract):
    adapter_name = "store"

    def make_sink(self, tmp_path):
        c = F.make_cfg(tmp_path)
        ctx = F.make_ctx(tmp_path, c)
        self.item = M.WorkItem("chat", "chat-1", title="t").to_dict()
        ctx.store.upsert(self.item, owner="u")
        return L.StoreStatusSink(ctx, {"source": "chat"}, "chat-status")

    def payloads(self):
        return [{"type": "status", "item": self.item, "status": "handed_off", "detail": {"card": "x"}}]


class _ReportSinkContract(K.SinkPortContract):
    def payloads(self):
        return [{"type": "report", "audience": a, "report": report(a)} for a in ("engineering_daily", "po_weekly", "stakeholder_weekly")]


class TestFileSinkContract(_ReportSinkContract):
    adapter_name = "file"

    def make_sink(self, tmp_path):
        c = F.make_cfg(tmp_path)
        return L.FileReportSink(F.make_ctx(tmp_path, c), c["intake"]["sinks"]["report-file"], "report-file")


class TestJsonSinkContract(_ReportSinkContract):
    adapter_name = "json"

    def make_sink(self, tmp_path):
        c = F.make_cfg(tmp_path)
        return L.JsonReportSink(F.make_ctx(tmp_path, c), c["intake"]["sinks"]["report-json"], "report-json")


class TestEmailDraftSinkContract(_ReportSinkContract):
    adapter_name = "email-draft"

    def make_sink(self, tmp_path):
        c = F.make_cfg(tmp_path)
        return L.EmailDraftSink(F.make_ctx(tmp_path, c), {"to": ["po@example.invalid"], "from_name": "Engineering",
                                                         "audiences": ["engineering_daily", "po_weekly", "stakeholder_weekly"]}, "report-email-draft")


def test_kaneo_source_maps_cards_and_uses_read_only_sql(tmp_path):
    calls = []
    c = F.make_cfg(tmp_path, {"intake": {"sources": {"kaneo": {"enabled": True, "projects": ["DEN"], "statuses": ["to-do", "in-progress"]}}}})
    src = KA.KaneoSource(F.make_ctx(tmp_path, c, run=fake_run(calls)), c["intake"]["sources"]["kaneo"], "kaneo")
    a, b = src.poll("cursor-kept").items
    assert (a.source_id, a.family, a.kaneo_project, a.metadata["card_key"]) == ("DEN-101", "DEN", "DEN", "DEN-101")
    assert M.validate(a, src.ctx.intake["families"])["status"] == "ready" and M.validate(b, src.ctx.intake["families"])["status"] == "needs_refinement"
    sql = calls[0][-1]
    assert "default_transaction_read_only=on" in calls[0][-2] and "in ('to-do','in-progress')" in sql and sql.startswith("select ")
    assert src.poll("c").cursor == "c"


def test_kaneo_source_read_failure_is_masked(tmp_path):
    c = F.make_cfg(tmp_path, {"intake": {"sources": {"kaneo": {"enabled": True, "projects": ["DEN"]}}}})
    src = KA.KaneoSource(F.make_ctx(tmp_path, c, run=fake_run([], rc=1)), c["intake"]["sources"]["kaneo"], "kaneo")
    with pytest.raises(RuntimeError) as e:
        src.poll(None)
    assert "abcdefghijklmnop" not in str(e.value)
    with pytest.raises(F.C.ConfigError):
        KA.KaneoSource(src.ctx, {"projects": []}, "kaneo")


def test_kaneo_sink_refuses_live_writes_assign_only(tmp_path):
    s = TestKaneoSinkContract().make_sink(tmp_path)
    p = TestKaneoSinkContract().payloads()[0]
    assert ports.emit(s, p, {"user": "system"}, True, s.ctx.config)["action"] == "would_write"
    with pytest.raises(ports.SinkRefused, match="assign-only"):
        ports.emit(s, p, {"user": "system"}, False, s.ctx.config)


def test_file_and_json_sinks_write_reports(tmp_path):
    s = TestFileSinkContract().make_sink(tmp_path)
    ident = {"user": "u", "roles": ["report.po"]}
    r = ports.emit(s, {"type": "report", "audience": "po_weekly", "report": report()}, ident, True, s.ctx.config)
    md, html = sorted(r["files"], key=lambda x: x.endswith(".html"))
    assert "## Numbers" in pathlib.Path(md).read_text() and "no data (no data)" in pathlib.Path(md).read_text()
    assert "<h2>Numbers</h2>" in pathlib.Path(html).read_text()
    j = TestJsonSinkContract().make_sink(tmp_path)
    r = ports.emit(j, {"type": "report", "audience": "po_weekly", "report": report()}, ident, True, j.ctx.config)
    assert json.loads(pathlib.Path(r["files"][1]).read_text())["audience"] == "po_weekly"
    with pytest.raises(F.C.ConfigError):
        L.FileReportSink(s.ctx, {"formats": ["pdf"]}, "x")


def test_email_sink_only_creates_drafts_and_has_no_send_path(tmp_path):
    s = TestEmailDraftSinkContract().make_sink(tmp_path)
    r = ports.emit(s, {"type": "report", "audience": "stakeholder_weekly", "report": report("stakeholder_weekly")},
                   {"user": "u", "roles": ["report.stakeholder"]}, False, s.ctx.config)
    assert r["action"] == "draft_created" and r["sent"] is False
    raw = pathlib.Path(r["files"][0]).read_text()
    assert "X-Unsent: 1" in raw and "To: po@example.invalid" in raw and "Stakeholder weekly" in raw
    src = (F.ROOT / "src/orchestrator/intake/adapters/local.py").read_text()
    assert "smtplib" not in src and ".send(" not in src
    assert F.C.load(env={})["intake"]["sinks"]["report-email-draft"]["enabled"] is False
    with pytest.raises(F.C.ConfigError):
        L.EmailDraftSink(s.ctx, {"to": ["not-an-address"]}, "x")


def test_store_sink_needs_store(tmp_path):
    s = TestStoreSinkContract().make_sink(tmp_path)
    s.ctx.store = None
    with pytest.raises(ports.SinkRefused):
        s.deliver({}, {"target": "wi-0000000000000000", "body": {}})
