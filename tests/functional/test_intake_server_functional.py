"""Intake HTTP endpoint over real loopback sockets: verified webhooks (Jira HMAC, Figma passcode), MCP streamable HTTP with
bearer tokens, Origin check, body cap, health, nothing accepted unauthenticated."""
import hashlib, hmac, json, pathlib, sys, threading, urllib.error, urllib.request
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
import pytest
import intakefx as F
from orchestrator.intake import service as SV, server as SR, tokens as T


def post(url, body, headers=None):
    data = body if isinstance(body, bytes) else json.dumps(body).encode()
    req = urllib.request.Request(url, data=data, method="POST", headers={"Content-Type": "application/json", **(headers or {})})
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            raw = r.read()
            return r.status, json.loads(raw) if raw else None
    except urllib.error.HTTPError as e:
        raw = e.read()
        return e.code, json.loads(raw) if raw else None


def get(url):
    try:
        with urllib.request.urlopen(url, timeout=10) as r:
            return r.status, json.loads(r.read())
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read())


@pytest.fixture
def server(tmp_path):
    c = F.jira_cfg(tmp_path, intake={"sources": {"figma": {"enabled": True, "file_keys": [F.FIGMA_FILE], "file_family": {F.FIGMA_FILE: "OPF"}}}})
    F.put_secret(tmp_path, "chief.orch.figma-token", "x"); F.put_secret(tmp_path, "chief.orch.figma-webhook-passcode", "passcode-test-only")
    tok, entry = T.mint("writer", ["intake.submit", "intake.read"])
    F.put_secret(tmp_path, "chief.orch.intake-mcp-tokens", json.dumps({"agents": entry}))
    ctx = F.make_ctx(tmp_path, c)
    started = []
    app = SV.build_http(c, ctx, starter=lambda item, actor: started.append(item["id"]) or "wf")
    srv = SR.make_server(c, app, port=0)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{srv.server_address[1]}", tok, ctx, started
    srv.shutdown(); srv.server_close()


def test_health_and_unknown_routes(server):
    url, *_ = server
    assert get(url + "/healthz") == (200, {"ok": True})
    assert get(url + "/nope")[0] == 404 and get(url + "/mcp")[0] == 405
    assert post(url + "/nope", {"a": 1})[0] == 404


def test_jira_webhook_requires_valid_hmac(server):
    url, _, ctx, started = server
    body = json.dumps(F.fixture("jira_webhook_issue_updated.json")).encode()
    assert post(url + "/webhooks/jira", body)[0] == 401
    assert post(url + "/webhooks/jira", body, {"X-Hub-Signature": "sha256=" + "0" * 64})[0] == 401
    sig = "sha256=" + hmac.new(b"whsec-test-only", body, hashlib.sha256).hexdigest()
    code, r = post(url + "/webhooks/jira", body, {"X-Hub-Signature": sig})
    assert code == 202 and r["accepted"][0]["status"] == "ready" and len(started) == 1
    bad = b"{not json"
    assert post(url + "/webhooks/jira", bad, {"X-Hub-Signature": "sha256=" + hmac.new(b"whsec-test-only", bad, hashlib.sha256).hexdigest()})[0] == 400
    events = [json.loads(l)["event"] for l in (pathlib.Path(ctx.store.root) / "audit.jsonl").read_text().splitlines()]
    assert events.count("webhook_rejected") == 2


def test_figma_webhook_passcode_and_disabled_sources(server):
    url, *_ = server
    d = F.fixture("figma_webhook_comment.json")
    assert post(url + "/webhooks/figma", {**d, "passcode": "nope"})[0] == 401
    code, r = post(url + "/webhooks/figma", d)
    assert code == 202 and r["accepted"][0]["status"] == "needs_refinement"
    assert post(url + "/webhooks/kaneo", d)[0] == 404 and post(url + "/webhooks/chat", d)[0] == 404


def test_mcp_http_auth_origin_and_flow(server):
    url, tok, *_ = server
    init = {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}}
    assert post(url + "/mcp", init)[1]["result"]["serverInfo"]["name"] == "chief-orchestrator-intake"
    lst = {"jsonrpc": "2.0", "id": 2, "method": "tools/list"}
    code, r = post(url + "/mcp", lst)
    assert code == 401 and r["error"]["code"] == -32001
    assert post(url + "/mcp", lst, {"Authorization": "Bearer cio_wrong"})[0] == 401
    assert post(url + "/mcp", lst, {"Authorization": "Bearer " + tok, "Origin": "https://evil.example"})[0] == 403
    code, r = post(url + "/mcp", lst, {"Authorization": "Bearer " + tok, "Origin": "http://127.0.0.1:3000"})
    assert code == 200 and len(r["result"]["tools"]) == 5
    sub = {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "submit_work_item",
           "arguments": {"source_id": "r1", "title": "T", "family": "DEN", "acceptance": F.GHERKIN, "kpis": F.KPIS}}}
    code, r = post(url + "/mcp", sub, {"Authorization": "Bearer " + tok})
    assert code == 200 and r["result"]["structuredContent"]["status"] == "ready"
    assert tok not in json.dumps(r)
    assert post(url + "/mcp", {"jsonrpc": "2.0", "method": "notifications/initialized"}, {"Authorization": "Bearer " + tok}) == (202, None)
    assert post(url + "/mcp", b"{bad")[0] == 400 and post(url + "/mcp", [init])[0] == 400


def test_body_cap(server):
    url, tok, *_ = server
    assert post(url + "/mcp", b"x" * 300000)[0] == 413
    req = urllib.request.Request(url + "/mcp", data=b"", method="POST")
    try:
        urllib.request.urlopen(req, timeout=5)
    except urllib.error.HTTPError as e:
        assert e.code == 400
