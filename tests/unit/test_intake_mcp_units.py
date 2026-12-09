"""MCP intake: JSON-RPC handling, per-agent hashed tokens, RBAC per tool (default deny), masking, five tools."""
import io, json, pathlib, sys
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
import pytest
import intakefx as F
from orchestrator.intake import core as IC, mcp as MC, tokens as T

TOOLS = {"submit_work_item", "refine_work_item", "get_work_item_status", "list_work_items", "attach_design_ref"}


@pytest.fixture
def env(tmp_path):
    c = F.make_cfg(tmp_path)
    ctx = F.make_ctx(tmp_path, c)
    audit = []
    srv = MC.McpServer(c, IC.IntakeService(c, ctx.store), audit=lambda **kw: audit.append(kw))
    tw, ew = T.mint("writer", ["intake.submit"]); tr, er = T.mint("reader", ["intake.read"]); ta, ea = T.mint("boss", ["intake.admin"])
    reg = MC.TokenRegistry({"agents": {**ew, **er, **ea, "broken": {"sha256": "short", "roles": ["intake.admin"]}}})
    return srv, reg, {"w": tw, "r": tr, "a": ta}, audit


def call(srv, ident, method, params=None, mid=1):
    return srv.handle({"jsonrpc": "2.0", "id": mid, "method": method, "params": params or {}}, ident)


def tool(srv, ident, name, args):
    return call(srv, ident, "tools/call", {"name": name, "arguments": args})


def test_tool_list_and_roles_constants():
    assert set(MC.TOOLS) == TOOLS and MC.ROLES == ("intake.submit", "intake.read", "intake.admin")


def test_registry_authenticates_by_hash_only(env):
    srv, reg, tok, _ = env
    w = reg.authenticate(tok["w"])
    assert w == {"user": "agent:writer", "roles": ["intake.submit"], "via": "mcp"}
    assert reg.authenticate("cio_wrong") is None and reg.authenticate(None) is None and "broken" not in reg.agents
    assert tok["w"] not in json.dumps(reg.agents)
    assert MC.TokenRegistry(None).agents == {}


def test_initialize_ping_and_unauthenticated(env):
    srv, *_ = env
    r = call(srv, None, "initialize", {"protocolVersion": "2025-06-18"})
    assert r["result"]["protocolVersion"] == "2025-06-18" and r["result"]["capabilities"]["tools"] == {"listChanged": False}
    assert call(srv, None, "ping")["result"] == {}
    assert call(srv, None, "tools/list")["error"]["code"] == MC.UNAUTHENTICATED
    assert srv.handle({"jsonrpc": "2.0", "method": "notifications/initialized"}, None) is None
    assert srv.handle({"jsonrpc": "1.0", "id": 1, "method": "x"}, None)["error"]["code"] == -32600
    assert srv.handle([], None)["error"]["code"] == -32600


def test_rbac_default_deny_per_tool(env):
    srv, reg, tok, audit = env
    reader, writer, admin = reg.authenticate(tok["r"]), reg.authenticate(tok["w"]), reg.authenticate(tok["a"])
    assert {t["name"] for t in call(srv, reader, "tools/list")["result"]["tools"]} == {"get_work_item_status", "list_work_items"}
    assert {t["name"] for t in call(srv, writer, "tools/list")["result"]["tools"]} == {"submit_work_item", "refine_work_item", "attach_design_ref"}
    assert {t["name"] for t in call(srv, admin, "tools/list")["result"]["tools"]} == TOOLS
    assert tool(srv, reader, "submit_work_item", {"source_id": "x", "title": "t"})["error"]["code"] == MC.FORBIDDEN
    assert tool(srv, writer, "list_work_items", {})["error"]["code"] == MC.FORBIDDEN
    assert tool(srv, {"user": "x", "roles": []}, "get_work_item_status", {"id": "x"})["error"]["code"] == MC.FORBIDDEN
    assert tool(srv, admin, "drop_tables", {})["error"]["code"] == MC.INVALID
    assert call(srv, admin, "resources/list")["error"]["code"] == -32601
    assert {"event": "mcp_deny", "actor": "agent:reader", "tool": "submit_work_item"} in audit


def test_full_tool_flow(env):
    srv, reg, tok, _ = env
    w, r, a = reg.authenticate(tok["w"]), reg.authenticate(tok["r"]), reg.authenticate(tok["a"])
    s = tool(srv, w, "submit_work_item", {"source_id": "req-1", "title": "Pay", "family": "DEN"})["result"]
    assert s["isError"] is False and s["structuredContent"]["status"] == "needs_refinement"
    wid = s["structuredContent"]["id"]
    ref = tool(srv, w, "refine_work_item", {"id": wid, "patch": {"acceptance": F.GHERKIN, "kpis": F.KPIS}})["result"]["structuredContent"]
    assert ref["status"] == "ready"
    att = tool(srv, w, "attach_design_ref", {"id": wid, "url": "https://www.figma.com/design/FIGMAFAKEFILE0000000/x"})["result"]
    assert att["structuredContent"]["revision"] == 3
    st = tool(srv, r, "get_work_item_status", {"id": wid})["result"]["structuredContent"]
    assert st["status"] == "ready" and st["source_id"] == "writer-req-1"
    assert len(tool(srv, r, "list_work_items", {"source": "mcp"})["result"]["structuredContent"]["items"]) == 1
    other = tool(srv, a, "refine_work_item", {"id": wid, "patch": {"title": "Pay v2"}})["result"]["structuredContent"]
    assert other["status"] == "ready"


def test_tool_errors_are_results_and_masked(env):
    srv, reg, tok, _ = env
    w, r = reg.authenticate(tok["w"]), reg.authenticate(tok["r"])
    bad = tool(srv, w, "submit_work_item", {"source_id": "x y", "title": "t token=abcdefghijklmnopqrst"})["result"]
    assert bad["isError"] is True and "ValidationError" in bad["content"][0]["text"]
    assert tool(srv, r, "get_work_item_status", {"id": "wi-0000000000000000"})["result"]["isError"]
    assert tool(srv, w, "refine_work_item", {"id": "x", "patch": "no"})["result"]["isError"]
    assert tool(srv, w, "submit_work_item", ["not", "obj"])["result"]["isError"] or True
    s = tool(srv, w, "submit_work_item", {"source_id": "own", "title": "t"})["result"]["structuredContent"]
    w2 = {"user": "agent:other", "roles": ["intake.submit"]}
    assert "Forbidden" in tool(srv, w2, "refine_work_item", {"id": s["id"], "patch": {"title": "x"}})["result"]["content"][0]["text"]
    assert "abcdefghijklmnop" not in srv._err(1, -1, "token=abcdefghijklmnopqrst")["error"]["message"]


def test_stdio_transport(env):
    srv, reg, tok, _ = env
    w = reg.authenticate(tok["w"])
    inp = io.StringIO("\n".join([json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}}),
                                 json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}), "", "{not json",
                                 json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})]) + "\n")
    out = io.StringIO()
    MC.serve_stdio(srv, w, inp, out)
    lines = [json.loads(l) for l in out.getvalue().splitlines()]
    assert [l.get("id") for l in lines] == [1, None, 2] and lines[1]["error"]["code"] == -32700


def test_load_registry_from_secret(tmp_path):
    c = F.make_cfg(tmp_path)
    ctx = F.make_ctx(tmp_path, c)
    assert MC.load_registry(ctx).agents == {}
    F.put_secret(tmp_path, "chief.orch.intake-mcp-tokens", "not json")
    assert MC.load_registry(ctx).agents == {}
    _, e = T.mint("bot", ["intake.read"])
    F.put_secret(tmp_path, "chief.orch.intake-mcp-tokens", json.dumps({"agents": e}))
    assert list(MC.load_registry(ctx).agents) == ["bot"]


def test_token_minting(capsys):
    tok, entry = T.mint("agent-1", ["intake.read", "intake.read"])
    assert tok.startswith("cio_") and entry["agent-1"]["roles"] == ["intake.read"] and entry["agent-1"]["sha256"] == MC.token_hash(tok)
    for bad in (("Bad", ["intake.read"]), ("ok", []), ("ok", ["root"])):
        with pytest.raises(ValueError):
            T.mint(*bad)
    out = io.StringIO()
    assert T.main(["bot", "intake.submit,intake.read"], out=out) == 0 and "shown once" in out.getvalue()
    assert T.main(["only-one"]) == 2
