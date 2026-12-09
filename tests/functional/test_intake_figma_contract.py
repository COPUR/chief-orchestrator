"""Figma adapters against a LOCAL fake Figma API (loopback HTTP) serving documented-shape fixtures: contract kit for the
source and sink, command-tag comments, Ready-for-dev frames with image export URLs (no downloads), version cursor,
Webhooks V2 passcode, status replies and design-status-only reports. No live calls."""
import json, pathlib, sys
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
import pytest
import intakefx as F
from orchestrator.intake import contract_kit as K, model as M, ports
from orchestrator.intake.adapters import figma as G

FK = F.FIGMA_FILE


def routes():
    return {("GET", f"/v1/files/{FK}/comments"): (200, F.fixture("figma_comments.json")),
            ("GET", f"/v1/files/{FK}/versions"): (200, F.fixture("figma_versions.json")),
            ("GET", f"/v1/images/{FK}"): (200, F.fixture("figma_images.json")),
            ("GET", f"/v1/files/{FK}"): (200, F.fixture("figma_file.json")),
            ("POST", f"/v1/files/{FK}/comments"): (200, {"id": "c-77"}),
            ("GET", "/v1/teams/T1/projects"): (200, {"projects": [{"id": "P1"}]}),
            ("GET", "/v1/projects/P1/files"): (200, {"files": [{"key": FK}]})}


@pytest.fixture
def figma(tmp_path):
    srv = F.FakeServer(routes())
    c = F.figma_cfg(tmp_path)
    yield c, F.make_ctx(tmp_path, c, base_override=srv.url), srv
    srv.close()


def hook(passcode="passcode-test-only"):
    d = F.fixture("figma_webhook_comment.json"); d["passcode"] = passcode
    return {}, json.dumps(d).encode()


class TestFigmaSourceContract(K.SourcePortContract):
    adapter_name = "figma"

    @pytest.fixture(autouse=True)
    def _srv(self):
        self.srv = F.FakeServer(routes())
        yield
        self.srv.close()

    def make_source(self, tmp_path):
        c = F.figma_cfg(tmp_path)
        return G.FigmaSource(F.make_ctx(tmp_path, c, base_override=self.srv.url), c["intake"]["sources"]["figma"], "figma")

    def transport_calls(self):
        return self.srv.methods()

    def signed_webhook(self):
        return hook()

    def forged_webhook(self):
        return hook("wrong")


class TestFigmaSinkContract(K.SinkPortContract):
    adapter_name = "figma"

    @pytest.fixture(autouse=True)
    def _srv(self):
        self.srv = F.FakeServer(routes())
        yield
        self.srv.close()

    def make_sink(self, tmp_path):
        c = F.figma_cfg(tmp_path)
        return G.FigmaSink(F.make_ctx(tmp_path, c, base_override=self.srv.url), {"file_key": FK, "audiences": ["po_weekly"]}, "figma-contract")

    def payloads(self):
        it = M.WorkItem("figma", f"{FK}:comment:900001", title="t", metadata={"file_key": FK, "comment_id": "900001"}).to_dict()
        rep = {"audience": "po_weekly", "generated_at": "2026-12-09T10:00:00+00:00", "window": {"from": "2026-12-02", "to": "2026-12-09"},
               "numbers": {}, "wins": [], "risks": [], "asks": [], "design_status": {"value": 2, "source": "intake store"}}
        return [{"type": "status", "item": it, "status": "needs_refinement", "detail": {"problems": "acceptance missing"}},
                {"type": "report", "audience": "po_weekly", "report": rep}]

    def transport_calls(self):
        return self.srv.methods()


def test_poll_comments_and_ready_frames(figma):
    c, ctx, srv = figma
    res = G.FigmaSource(ctx, c["intake"]["sources"]["figma"], "figma").poll(None)
    comment, frame = res.items
    assert comment.source_id == f"{FK}:comment:900001" and comment.family == "OPF" and comment.title == "Checkout summary card"
    assert comment.acceptance.startswith("Feature: Checkout summary") and comment.kpis[0].measure == "lighthouse_a11y"
    assert comment.design_refs[0]["node_id"] == "5:7" and comment.requester["handle"] == "designer-a"
    assert M.validate(comment, ctx.intake["families"])["status"] == "ready"
    assert frame.source_id == f"{FK}:node:12:34" and frame.title == "Ready for dev: Invoice list"
    ref = frame.design_refs[0]
    assert ref["image_url"].endswith("fake-render-1234.png") and ref["status"] == "READY_FOR_DEV" and ref["version"] == "4001"
    assert M.validate(frame, ctx.intake["families"])["status"] == "needs_refinement"     # a frame carries no Gherkin yet
    cur = json.loads(res.cursor)
    assert cur == {"comments": {FK: "2026-12-09T08:20:00Z"}, "versions": {FK: "4001"}}
    img = [x for x in srv.calls if x["path"].startswith("/v1/images/")][0]
    assert "ids=12%3A34" in img["query"] and "format=png" in img["query"]
    assert all(x["headers"].get("X-Figma-Token") for x in srv.calls)


def test_second_poll_with_cursor_yields_nothing_new_and_skips_file_fetch(figma):
    c, ctx, srv = figma
    src = G.FigmaSource(ctx, c["intake"]["sources"]["figma"], "figma")
    cur = src.poll(None).cursor
    n = len(srv.calls)
    again = src.poll(cur)
    assert again.items == [] and ("GET", f"/v1/files/{FK}") not in srv.methods()[n:]


def test_team_projects_expand_to_files_and_oauth_header(tmp_path):
    srv = F.FakeServer(routes())
    try:
        c = F.figma_cfg(tmp_path, intake={"sources": {"figma": {"file_keys": [], "team_id": "T1", "auth": "oauth", "ready_for_dev": False}}})
        src = G.FigmaSource(F.make_ctx(tmp_path, c, base_override=srv.url), c["intake"]["sources"]["figma"], "figma")
        res = src.poll(None)
        assert [i.source_id for i in res.items] == [f"{FK}:comment:900001"]
        assert srv.calls[0]["headers"]["Authorization"].startswith("Bearer ")
        assert not any(p.startswith("/v1/images") for _, p in srv.methods())
    finally:
        srv.close()


def test_tag_without_known_family_falls_back_and_title(figma):
    c, ctx, _ = figma
    src = G.FigmaSource(ctx, {**c["intake"]["sources"]["figma"], "file_family": {}, "family_default": ""}, "figma")
    it = src.comment_item(FK, {"id": "1", "message": "#chief Build the empty state"})
    assert it.family is None and it.title == "Build the empty state"
    assert src.comment_item(FK, {"id": "2", "message": "no tag"}) is None


def test_webhooks_comment_and_dev_status(figma):
    c, ctx, _ = figma
    src = G.FigmaSource(ctx, c["intake"]["sources"]["figma"], "figma")
    h, body = hook()
    assert src.verify_webhook(h, body) and not src.verify_webhook({}, b"not json")
    it = src.parse_webhook(body)[0]
    assert it.source_id == f"{FK}:comment:900010" and it.title == "Empty state for invoices"
    dev = json.dumps({"event_type": "DEV_MODE_STATUS_UPDATE", "file_key": FK, "node_id": "12:34", "status": "READY_FOR_DEV",
                      "node_name": "Invoice list", "passcode": "passcode-test-only"}).encode()
    assert src.parse_webhook(dev)[0].source_id == f"{FK}:node:12:34"
    assert src.parse_webhook(json.dumps({"event_type": "PING", "file_key": FK}).encode()) == []
    assert src.parse_webhook(json.dumps({"event_type": "FILE_COMMENT"}).encode()) == []


def test_status_reply_live_and_frame_pin(figma):
    c, ctx, srv = figma
    sink = G.FigmaSink(ctx, {}, "figma-status")
    p = TestFigmaSinkContract().payloads()[0]
    r = ports.emit(sink, p, {"user": "system"}, False, c)
    assert r["action"] == "commented" and json.loads(srv.calls[-1]["body"])["comment_id"] == "900001"
    frame = M.WorkItem("figma", f"{FK}:node:12:34", metadata={"file_key": FK, "node_id": "12:34"}).to_dict()
    body = sink.render({"type": "status", "item": frame, "status": "handed_off"})["body"]
    assert body["client_meta"]["node_id"] == "12:34"
    with pytest.raises(ports.SinkRefused):
        sink.render({"type": "status", "item": M.WorkItem("jira", "PAY-1").to_dict(), "status": "x"})
    with pytest.raises(ports.SinkRefused):
        sink.deliver({}, {"target": None, "body": {}})


def test_report_sink_posts_design_status_only(figma):
    c, ctx, srv = figma
    sink = G.FigmaSink(ctx, c["intake"]["sinks"]["report-figma"], "report-figma")
    p = TestFigmaSinkContract().payloads()[1]
    p["report"]["risks"] = ["internal risk text must not leak to Figma"]
    msg = sink.render(p)["body"]["message"]
    assert "design work items: 2" in msg and "internal risk" not in msg


def test_option_validation(tmp_path):
    c = F.figma_cfg(tmp_path)
    with pytest.raises(F.C.ConfigError):
        G.FigmaSource(F.make_ctx(tmp_path, c), {"file_keys": [], "team_id": ""}, "figma")
