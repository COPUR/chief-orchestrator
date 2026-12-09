"""Chief gateway MCP (Ali, 9 Dec 2026 15:34 + 15:35 Dubai): register_chief / heartbeat / deregister / list_chiefs plus the
pull tools next_work / report_progress / complete_work, all behind a per-chief token (SHA-256 hash only in the vault) and
RBAC: chief.self may act only on itself, orchestrator.admin on any chief, everything else is denied (default deny).
Progress and completion are signalled back to the card's CardWorkflow."""
import json, pathlib, sys
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[2] / "src"))
import pytest
from orchestrator.chiefs import gateway as G, registry as R, tokens as T

TTL = 60


class Clock:
    t = 1000.0

    def __call__(self):
        return self.t


@pytest.fixture()
def world(tmp_path):
    clk = Clock()
    reg = R.ChiefRegistry(tmp_path / "chiefs", ttl_s=TTL, clock=clk)
    tok_den, e1 = T.mint("den-chief", "DEN", ["chief.self"])
    tok_con, e2 = T.mint("con-chief", "CON", ["chief.self"])
    tok_adm, e3 = T.mint("ops-admin", "PLT", ["orchestrator.admin"])
    tok_none, e4 = T.mint("nobody", "MSF", ["chief.self"])
    e4["nobody"]["roles"] = ["intake.read"]                          # unknown role for this gateway: dropped -> no rights
    tokens = G.TokenRegistry({"chiefs": {**e1, **e2, **e3, **e4}})
    signals, audit = [], []
    c = {"chiefs": {"protocol_version": "2025-06-18"}, "repos": [{"chief": "DEN", "slug": "den", "queue": "chief-den", "enabled": True},
                                                                  {"chief": "CON", "slug": "con", "queue": "chief-con", "enabled": False}]}
    gw = G.ChiefGateway(c, reg, signal=lambda wid, kind, payload: signals.append((wid, kind, payload)) or {"ok": True},
                        audit=lambda **kw: audit.append(kw))
    ids = {k: tokens.authenticate(v) for k, v in (("den", tok_den), ("con", tok_con), ("adm", tok_adm), ("none", tok_none))}
    return type("W", (), dict(gw=gw, reg=reg, clk=clk, ids=ids, signals=signals, audit=audit, tok_den=tok_den, tokens=tokens))


def call(w, ident, tool, **args):
    r = w.gw.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": tool, "arguments": args}}, ident)
    return r


def ok(r):
    assert "result" in r, r
    assert r["result"]["isError"] is False, r
    return r["result"]["structuredContent"]


def register(w, who="den", **kw):
    a = dict(chief_id="den-chief", family="DEN", task_queue="chief-den", capabilities=["tdd"], kaneo_user="FP3XXQXgsueYPRTktCuoxuanTJsbiNjw",
             identity_ref="keychain:chief.den.orch-token")
    a.update(kw)
    return call(w, w.ids[who], "register_chief", **a)


def test_token_is_stored_only_as_hash_and_authenticates(world):
    entry = world.tokens.chiefs["den-chief"]
    assert entry["sha256"] == G.token_hash(world.tok_den) and world.tok_den not in json.dumps(world.tokens.chiefs)
    assert world.ids["den"] == {"user": "chief:den-chief", "chief_id": "den-chief", "family": "DEN", "roles": ["chief.self"], "via": "mcp"}
    assert world.tokens.authenticate("cio_wrong") is None and world.tokens.authenticate(None) is None


def test_unauthenticated_is_rejected_and_initialize_is_open(world):
    assert world.gw.handle({"jsonrpc": "2.0", "id": 1, "method": "initialize"}, None)["result"]["serverInfo"]["name"] == "chief-orchestrator-gateway"
    r = call(world, None, "list_chiefs")
    assert r["error"]["code"] == G.UNAUTHENTICATED


def test_chief_registers_and_heartbeats_itself(world):
    rec = ok(register(world))
    assert rec["status"] == "live" and rec["chief_id"] == "den-chief"
    world.clk.t += TTL - 1
    assert ok(call(world, world.ids["den"], "heartbeat", chief_id="den-chief"))["healthy"] is True


def test_chief_self_cannot_register_or_heartbeat_another_chief(world):
    r = register(world, "den", chief_id="con-chief", family="CON", task_queue="chief-con")
    assert r["error"]["code"] == G.FORBIDDEN
    r = register(world, "den", family="CON", task_queue="chief-con")            # own id, other family
    assert r["error"]["code"] == G.FORBIDDEN
    ok(register(world, "adm", chief_id="con-chief", family="CON", task_queue="chief-con", kaneo_user="ZewDennGiK5beMB1YPtleNR3smBzdKSM",
                identity_ref="keychain:chief.con.orch-token"))
    assert call(world, world.ids["den"], "heartbeat", chief_id="con-chief")["error"]["code"] == G.FORBIDDEN
    assert call(world, world.ids["den"], "deregister", chief_id="con-chief")["error"]["code"] == G.FORBIDDEN
    assert any(a["event"] == "chief_deny" for a in world.audit)


def test_admin_manages_any_chief(world):
    ok(register(world))
    assert ok(call(world, world.ids["adm"], "heartbeat", chief_id="den-chief"))["healthy"]
    assert ok(call(world, world.ids["adm"], "deregister", chief_id="den-chief"))["status"] == "deregistered"


def test_default_deny_for_identity_without_gateway_role(world):
    assert world.ids["none"]["roles"] == []
    r = call(world, world.ids["none"], "list_chiefs")
    assert r["error"]["code"] == G.FORBIDDEN
    tl = world.gw.handle({"jsonrpc": "2.0", "id": 2, "method": "tools/list"}, world.ids["none"])
    assert tl["result"]["tools"] == []


def test_list_chiefs_is_read_only_and_visible_to_chiefs(world):
    ok(register(world))
    out = ok(call(world, world.ids["con"], "list_chiefs"))
    assert [c["chief_id"] for c in out["chiefs"]] == ["den-chief"] and out["chiefs"][0]["healthy"] is True
    assert "identity_ref" not in out["chiefs"][0]                  # no secret reference leaks to other chiefs


def test_tools_list_names_all_tools_for_a_chief(world):
    names = {t["name"] for t in world.gw.handle({"jsonrpc": "2.0", "id": 3, "method": "tools/list"}, world.ids["den"])["result"]["tools"]}
    assert names == {"register_chief", "heartbeat", "deregister", "list_chiefs", "next_work", "report_progress", "complete_work"}


def test_unknown_tool_and_bad_method(world):
    assert call(world, world.ids["den"], "drop_tables")["error"]["code"] == G.INVALID
    assert world.gw.handle({"jsonrpc": "2.0", "id": 4, "method": "resources/list"}, world.ids["den"])["error"]["code"] == -32601
    assert world.gw.handle({"jsonrpc": "1.0"}, None)["error"]["code"] == -32600
    assert world.gw.handle({"jsonrpc": "2.0", "method": "notifications/initialized"}, None) is None
    assert world.gw.handle({"jsonrpc": "2.0", "id": 5, "method": "ping"}, None)["result"] == {}


def test_register_of_a_family_without_a_configured_repo_is_an_error_result(world):
    r = register(world, "adm", chief_id="zz-chief", family="ZZ", task_queue="chief-zz")
    assert r["result"]["isError"] is True and "ZZ" in r["result"]["content"][0]["text"]


def test_next_work_returns_own_dispatched_task_or_none(world):
    ok(register(world))
    assert ok(call(world, world.ids["den"], "next_work", family="DEN")) == {"work": None}
    world.reg.enqueue_work("den-chief", {"card_key": "DEN-901", "workflow_id": "card-DEN-901", "title": "t", "orders": "/x/DEN-901.md"})
    w = ok(call(world, world.ids["den"], "next_work", family="DEN"))["work"]
    assert w["card_key"] == "DEN-901" and w["workflow_id"] == "card-DEN-901"
    assert call(world, world.ids["den"], "next_work", family="CON")["error"]["code"] == G.FORBIDDEN


def test_next_work_for_unhealthy_chief_returns_none_and_says_why(world):
    ok(register(world))
    world.reg.enqueue_work("den-chief", {"card_key": "DEN-901", "workflow_id": "card-DEN-901"})
    world.clk.t += TTL + 1
    out = ok(call(world, world.ids["den"], "next_work", family="DEN"))
    assert out["work"] is None and "heartbeat" in out["reason"]


def test_report_progress_and_complete_work_signal_the_card_workflow(world):
    ok(register(world))
    world.reg.enqueue_work("den-chief", {"card_key": "DEN-901", "workflow_id": "card-DEN-901"})
    ok(call(world, world.ids["den"], "next_work", family="DEN"))
    ok(call(world, world.ids["den"], "report_progress", card_key="DEN-901", note="red tests pushed"))
    out = ok(call(world, world.ids["den"], "complete_work", card_key="DEN-901", pr=42, note="ready"))
    assert out["state"] == "completed"
    assert world.signals == [("card-DEN-901", "progress", {"note": "red tests pushed", "chief_id": "den-chief"}),
                             ("card-DEN-901", "complete", {"pr": 42, "note": "ready", "chief_id": "den-chief"})]
    assert world.reg.work_for("den-chief", "DEN-901") is None


def test_progress_on_work_not_assigned_to_the_chief_is_refused(world):
    ok(register(world))
    r = call(world, world.ids["den"], "report_progress", card_key="DEN-404", note="x")
    assert r["result"]["isError"] is True
    assert world.signals == []


def test_complete_work_needs_pr_or_note(world):
    ok(register(world))
    world.reg.enqueue_work("den-chief", {"card_key": "DEN-901", "workflow_id": "card-DEN-901"})
    r = call(world, world.ids["den"], "complete_work", card_key="DEN-901")
    assert r["result"]["isError"] is True and world.signals == []


def test_tokens_are_masked_in_errors(world):
    r = register(world, identity_ref="cio_" + "A" * 40)
    assert "cio_AAAA" not in json.dumps(r)


def test_mint_validates(world):
    with pytest.raises(ValueError):
        T.mint("Bad", "DEN", ["chief.self"])
    with pytest.raises(ValueError):
        T.mint("den-chief", "den", ["chief.self"])
    with pytest.raises(ValueError):
        T.mint("den-chief", "DEN", ["root"])


def test_token_registry_ignores_malformed_entries():
    t = G.TokenRegistry({"chiefs": {"a": {"sha256": "short", "roles": ["chief.self"], "family": "DEN"}, "b": "junk"}})
    assert t.chiefs == {}
    assert G.TokenRegistry(None).chiefs == {}


def test_load_tokens_reads_the_vault_secret_by_configured_name():
    class S:
        def get(self, name):
            assert name == "chief.orch.chief-tokens"
            return json.dumps({"chiefs": T.mint("den-chief", "DEN", ["chief.self"])[1]})
    t = G.load_tokens(S(), "chief.orch.chief-tokens")
    assert "den-chief" in t.chiefs

    class Bad:
        def get(self, name):
            return "{broken"
    assert G.load_tokens(Bad(), "x").chiefs == {}


def test_chief_gateway_tokens_are_masked_everywhere():
    from orchestrator.mask import mask
    tok, _ = T.mint("den-chief", "DEN", ["chief.self"])
    assert tok.startswith("cgw_") and tok not in mask(f"token {tok} leaked") and "***MASKED***" in mask(tok)
