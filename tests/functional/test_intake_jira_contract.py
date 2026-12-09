"""Jira Cloud adapters against a LOCAL fake Jira (real HTTP on loopback) serving documented-shape fixtures: contract kit
for the source and the sink, plus mapping, paging, retry, webhook HMAC and write-back specifics. No live calls."""
import hashlib, hmac, json, pathlib, sys
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
import pytest
import intakefx as F
from orchestrator.intake import contract_kit as K, model as M, ports
from orchestrator.intake.adapters import jira as J

ATTACH = (b"Feature: Export\n  Scenario: csv export\n    Given 3 invoices\n    When I export\n    Then a CSV with 3 rows is downloaded\n")


def routes(extra=None):
    r = {("POST", "/rest/api/3/search/jql"): (200, F.fixture("jira_search.json")),
         ("GET", "/rest/api/3/attachment/content/20001"): (200, ATTACH),
         ("POST", "/rest/api/3/issue/"): lambda call: ((200, {"id": "c-1"}) if call["path"].endswith("/comment") else (204, b"")),
         ("GET", "/rest/api/3/issue/"): (200, {"transitions": [{"id": "31", "name": "In Progress"}, {"id": "41", "name": "Done"}]})}
    r.update(extra or {})
    return r


@pytest.fixture
def jira(tmp_path):
    srv = F.FakeServer(routes())
    c = F.jira_cfg(tmp_path)
    ctx = F.make_ctx(tmp_path, c, base_override=srv.url)
    yield c, ctx, srv
    srv.close()


def signed(body: bytes, secret="whsec-test-only"):
    return {"X-Hub-Signature": "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()}, body


class TestJiraSourceContract(K.SourcePortContract):
    adapter_name = "jira"

    @pytest.fixture(autouse=True)
    def _srv(self, tmp_path):
        self.srv = F.FakeServer(routes())
        yield
        self.srv.close()

    def make_source(self, tmp_path):
        c = F.jira_cfg(tmp_path)
        ctx = F.make_ctx(tmp_path, c, base_override=self.srv.url)
        return J.JiraSource(ctx, c["intake"]["sources"]["jira"], "jira")

    def transport_calls(self):
        return self.srv.methods()

    def signed_webhook(self):
        return signed(json.dumps(F.fixture("jira_webhook_issue_updated.json")).encode())

    def forged_webhook(self):
        return signed(json.dumps(F.fixture("jira_webhook_issue_updated.json")).encode(), secret="wrong")


class TestJiraSinkContract(K.SinkPortContract):
    adapter_name = "jira"

    @pytest.fixture(autouse=True)
    def _srv(self, tmp_path):
        self.srv = F.FakeServer(routes())
        self.tmp = tmp_path
        yield
        self.srv.close()

    def make_sink(self, tmp_path):
        c = F.jira_cfg(tmp_path)
        ctx = F.make_ctx(tmp_path, c, base_override=self.srv.url)
        return J.JiraSink(ctx, {"transitions": {"handed_off": "In Progress"}, "issue_key": "PAY-1", "audiences": ["po_weekly"]}, "jira-contract")

    def payloads(self):
        item = M.WorkItem("jira", "PAY-12", title="t", family="DEN", acceptance=F.GHERKIN, kpis=F.KPIS).to_dict()
        rep = {"audience": "po_weekly", "generated_at": "2026-12-09T10:00:00+00:00", "window": {"from": "2026-12-02", "to": "2026-12-09"},
               "numbers": {}, "wins": [], "risks": [], "asks": []}
        return [{"type": "status", "item": item, "status": "handed_off", "detail": {"card": "DEN-1"}},
                {"type": "report", "audience": "po_weekly", "report": rep}]

    def transport_calls(self):
        return self.srv.methods()


def test_poll_maps_issues_to_work_items_with_three_acceptance_paths(jira):
    c, ctx, srv = jira
    src = J.JiraSource(ctx, c["intake"]["sources"]["jira"], "jira")
    res = src.poll(None)
    a, b, d = res.items
    assert (a.source_id, a.family, a.priority, a.title) == ("PAY-12", "DEN", "high", "Show paid invoices as paid")
    assert a.acceptance.startswith("Feature: Paid invoices") and [k.to_dict() for k in a.kpis] == [{"measure": "coverage", "op": ">=", "target": 85}]
    assert a.design_refs[0]["file_key"] == F.FIGMA_FILE and a.design_refs[0]["node_id"] == "12:34"
    assert a.links == [f"{F.JIRA_SITE}/browse/PAY-12"] and a.requester["display"] == "PO One"
    assert b.family == "LEND" and b.acceptance.startswith("Feature: Refunds")           # custom field
    assert d.acceptance.startswith("Feature: Export") and d.kpis[0].measure == "export_ms"  # attached .feature
    assert res.cursor == "2026-12-09 10:05"
    assert M.validate(a, ctx.intake["families"])["status"] == "ready"
    assert M.validate(b, ctx.intake["families"])["status"] == "needs_refinement"          # no KPIs
    body = json.loads(srv.calls[0]["body"])
    assert body["jql"] == "project in (PAY) ORDER BY updated ASC" and "customfield_10050" in body["fields"]
    assert srv.calls[0]["headers"]["Authorization"].startswith("Basic ")


def test_poll_with_cursor_and_paging(tmp_path):
    pages = iter([(200, {"issues": [], "nextPageToken": "p2", "isLast": False}), (200, {"issues": [], "isLast": True})])
    srv = F.FakeServer({("POST", "/rest/api/3/search/jql"): lambda call: next(pages)})
    try:
        c = F.jira_cfg(tmp_path, intake={"sources": {"jira": {"jql": "project = PAY AND labels = intake ORDER BY created DESC"}}})
        src = J.JiraSource(F.make_ctx(tmp_path, c, base_override=srv.url), c["intake"]["sources"]["jira"], "jira")
        res = src.poll("2026-12-09 10:00")
        bodies = [json.loads(x["body"]) for x in srv.calls]
        assert bodies[0]["jql"] == '(project = PAY AND labels = intake) AND updated >= "2026-12-09 10:00" ORDER BY updated ASC'
        assert bodies[1]["nextPageToken"] == "p2" and res.items == [] and res.cursor == "2026-12-09 10:00"
    finally:
        srv.close()


def test_rate_limit_429_backs_off_then_succeeds(tmp_path):
    seq = iter([(429, {}), (503, {}), (200, {"issues": [], "isLast": True})])
    srv = F.FakeServer({("POST", "/rest/api/3/search/jql"): lambda call: next(seq)})
    try:
        c = F.jira_cfg(tmp_path)
        src = J.JiraSource(F.make_ctx(tmp_path, c, base_override=srv.url), c["intake"]["sources"]["jira"], "jira")
        assert src.poll(None).items == [] and len(srv.calls) == 3
    finally:
        srv.close()


def test_oauth_mode_uses_bearer_and_cloud_base(tmp_path):
    c = F.jira_cfg(tmp_path, intake={"sources": {"jira": {"auth": "oauth", "cloud_id": "0b8b8f8e-1111-2222-3333-444455556666"}}})
    ctx = F.make_ctx(tmp_path, c)
    seen = {}
    ctx.http = lambda base, headers: seen.update(base=base, auth=headers["Authorization"][:7]) or None
    J.JiraSource(ctx, c["intake"]["sources"]["jira"], "jira")._client()
    assert seen == {"base": "https://api.atlassian.com/ex/jira/0b8b8f8e-1111-2222-3333-444455556666", "auth": "Bearer "}


def test_webhook_hmac_and_event_filter(jira):
    c, ctx, _ = jira
    src = J.JiraSource(ctx, c["intake"]["sources"]["jira"], "jira")
    h, body = signed(json.dumps(F.fixture("jira_webhook_issue_updated.json")).encode())
    assert src.verify_webhook(h, body) and src.parse_webhook(body)[0].title.endswith("(edited)")
    assert not src.verify_webhook({"X-Hub-Signature": "sha1=abc"}, body)
    assert src.parse_webhook(json.dumps({"webhookEvent": "jira:issue_deleted", "issue": {"key": "PAY-1"}}).encode()) == []


def test_webhook_refused_when_secret_missing(tmp_path):
    c = F.jira_cfg(tmp_path)
    (tmp_path / "secrets/chief.orch.jira-webhook-secret").unlink()
    src = J.JiraSource(F.make_ctx(tmp_path, c), c["intake"]["sources"]["jira"], "jira")
    assert src.verify_webhook(*signed(b"{}")) is False


def test_status_write_back_comments_and_transitions_live(jira):
    c, ctx, srv = jira
    sink = J.JiraSink(ctx, c["intake"]["sinks"]["jira-status"], "jira-status")
    item = M.WorkItem("jira", "PAY-12", title="t").to_dict()
    r = ports.emit(sink, {"type": "status", "item": item, "status": "handed_off", "detail": {"card": "DEN-9", "pr": "https://github.com/x/y/pull/1"}},
                   {"user": "system"}, False, c)
    assert r["action"] == "commented" and r["transition"] == "In Progress"
    assert srv.methods() == [("POST", "/rest/api/3/issue/PAY-12/comment"), ("GET", "/rest/api/3/issue/PAY-12/transitions"),
                             ("POST", "/rest/api/3/issue/PAY-12/transitions")]
    adf = json.loads(srv.calls[0]["body"])["body"]
    assert adf["type"] == "doc" and "DEN-9" in json.dumps(adf)
    assert json.loads(srv.calls[2]["body"]) == {"transition": {"id": "31"}}


def test_missing_transition_is_reported_not_invented(jira):
    c, ctx, srv = jira
    sink = J.JiraSink(ctx, {"transitions": {"needs_refinement": "Needs info"}}, "jira-status")
    r = sink.deliver({}, {"target": "PAY-12", "body": "x", "transition": "Needs info"})
    assert r["transition_missing"] == "Needs info"


def test_sink_refuses_foreign_items_and_bad_keys(jira):
    c, ctx, _ = jira
    sink = J.JiraSink(ctx, {}, "jira-status")
    with pytest.raises(ports.SinkRefused):
        sink.render({"type": "status", "item": M.WorkItem("figma", "f:1").to_dict(), "status": "x"})
    with pytest.raises(ports.SinkRefused):
        sink.deliver({}, {"target": "not a key", "body": "x"})


def test_report_comment_live_to_configured_issue(jira):
    c, ctx, srv = jira
    sink = J.JiraSink(ctx, c["intake"]["sinks"]["report-jira"], "report-jira")
    rep = TestJiraSinkContract().payloads()[1]
    r = ports.emit(sink, rep, {"user": "po", "roles": ["report.po"]}, False, c)
    assert r["action"] == "commented" and srv.methods()[-1] == ("POST", "/rest/api/3/issue/PAY-1/comment")


def test_adf_to_text_and_back():
    assert J.adf_to_text(None) == "" and J.adf_to_text("x") == "x"
    doc = {"type": "doc", "content": [{"type": "heading", "content": [{"type": "text", "text": "H"}]}, {"type": "hardBreak"},
                                      {"type": "bulletList", "content": [{"type": "listItem", "content": [{"type": "text", "text": "a"}]}]}]}
    assert J.adf_to_text(doc) == "H\n\na\n"
    assert J.adf_doc("a\n\nb")["content"][1]["content"][0]["text"] == "b" and J.adf_doc("")["content"] == [{"type": "paragraph", "content": []}]


def test_source_option_validation(tmp_path):
    c = F.jira_cfg(tmp_path)
    with pytest.raises(F.C.ConfigError):
        J.JiraSource(F.make_ctx(tmp_path, c), {"jql": "", "project_keys": []}, "jira")
