"""Functional tests for PLT-130 ([FS-ISAC #5]): live AI provider/model inventory over ChiefGateway MCP."""
import json
import os
import pathlib
import subprocess
import sys

import yaml

ROOT = pathlib.Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))
import pytest
from orchestrator.chiefs import gateway as G, registry as R, tokens as T


class Clock:
    t = 1000.0

    def __call__(self):
        return self.t


@pytest.fixture()
def world(tmp_path):
    clk = Clock()
    reg = R.ChiefRegistry(tmp_path / "chiefs", ttl_s=60, clock=clk)
    tok_den, e1 = T.mint("den-chief", "DEN", ["chief.self"])
    tok_agent, e2 = T.mint("den-coder", "DEN", ["chief.self"])
    tok_con, e3 = T.mint("con-chief", "CON", ["chief.self"])
    tok_adm, e4 = T.mint("ops-admin", "PLT", ["orchestrator.admin"])
    tokens = G.TokenRegistry({"chiefs": {**e1, **e2, **e3, **e4}})
    audit = []
    cfg = {
        "chiefs": {"protocol_version": "2025-06-18"},
        "repos": [
            {"chief": "DEN", "slug": "den", "queue": "chief-den", "enabled": True},
            {"chief": "CON", "slug": "con", "queue": "chief-con", "enabled": True},
        ],
    }
    gw = G.ChiefGateway(cfg, reg, audit=lambda **kw: audit.append(kw))
    ids = {
        k: tokens.authenticate(v)
        for k, v in (("den", tok_den), ("agent", tok_agent), ("con", tok_con), ("adm", tok_adm))
    }
    return type("W", (), dict(gw=gw, reg=reg, clk=clk, ids=ids, audit=audit, tokens=tokens, tmp=tmp_path))


def call(gw, ident, tool, **args):
    return gw.handle(
        {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": tool, "arguments": args}},
        ident,
    )


def ok(resp):
    assert "result" in resp, resp
    assert resp["result"]["isError"] is False, resp
    return resp["result"]["structuredContent"]


def test_gateway_ai_inventory_journey_reflects_live_changes_and_rbac(world):
    # Register chief and agent with AI providers, models, and versions
    r_chief = ok(
        call(
            world.gw,
            world.ids["den"],
            "register_chief",
            chief_id="den-chief",
            family="DEN",
            task_queue="chief-den",
            capabilities=["tdd", "bdd"],
            kaneo_user="FP3XXQXgsueYPRTktCuoxuanTJsbiNjw",
            identity_ref="keychain:chief.den.orch-token",
            entity_type="chief",
            ai_models=[{"provider": "google", "model": "gemini-2.5-pro", "version": "001"}],
        )
    )
    assert r_chief["entity_type"] == "chief"
    assert r_chief["ai_models"] == [{"provider": "google", "model": "gemini-2.5-pro", "version": "001"}]

    r_agent = ok(
        call(
            world.gw,
            world.ids["agent"],
            "register_chief",
            chief_id="den-coder",
            family="DEN",
            task_queue="chief-den",
            capabilities=["implement"],
            kaneo_user="FP3XXQXgsueYPRTktCuoxuanTJsbiNjw",
            identity_ref="keychain:agent.den.orch-token",
            entity_type="agent",
            ai_models=[
                {"provider": "anthropic", "model": "claude-sonnet-4-5", "version": "20250929"},
                {"provider": "openai", "model": "gpt-5.1", "version": "2026-11"},
            ],
        )
    )
    assert r_agent["entity_type"] == "agent"

    # Generate live AI inventory via MCP list_chiefs(include_ai_inventory=True)
    inv_resp = ok(call(world.gw, world.ids["den"], "list_chiefs", family="DEN", include_ai_inventory=True))
    inv = inv_resp["ai_inventory"]
    assert inv["total_registered"] == 2
    assert inv["with_ai_models"] == 2
    assert inv["agents_with_ai_provider_and_model_listed_pct"] == 100.0
    assert inv["providers_summary"] == {"anthropic": 1, "google": 1, "openai": 1}

    # Change provider/model/version via heartbeat — reflected immediately without manual edit
    world.clk.t += 10
    ok(
        call(
            world.gw,
            world.ids["den"],
            "heartbeat",
            chief_id="den-chief",
            ai_models=[{"provider": "anthropic", "model": "claude-opus-4-1", "version": "20250805"}],
        )
    )
    inv_after = ok(call(world.gw, world.ids["den"], "list_chiefs", family="DEN", include_ai_inventory=True))["ai_inventory"]
    by_id = {e["chief_id"]: e for e in inv_after["entries"]}
    assert by_id["den-chief"]["ai_models"] == [
        {"provider": "anthropic", "model": "claude-opus-4-1", "version": "20250805"}
    ]
    assert inv_after["providers_summary"] == {"anthropic": 2, "openai": 1}

    # Cross-family RBAC: chief.self cannot inspect another family's inventory; admin can inspect all
    denied = call(world.gw, world.ids["den"], "list_chiefs", family="CON", include_ai_inventory=True)
    assert denied["error"]["code"] == G.FORBIDDEN
    denied_unscoped = call(world.gw, world.ids["den"], "list_chiefs", include_ai_inventory=True)
    assert denied_unscoped["error"]["code"] == G.FORBIDDEN

    ok(
        call(
            world.gw,
            world.ids["con"],
            "register_chief",
            chief_id="con-chief",
            family="CON",
            task_queue="chief-con",
            capabilities=["tdd"],
            kaneo_user="ZewDennGiK5beMB1YPtleNR3smBzdKSM",
            identity_ref="keychain:chief.con.orch-token",
            ai_models=[{"provider": "google", "model": "gemini-2.5-flash", "version": "001"}],
        )
    )
    adm_inv = ok(call(world.gw, world.ids["adm"], "list_chiefs", include_ai_inventory=True))["ai_inventory"]
    assert adm_inv["total_registered"] == 3
    assert adm_inv["agents_with_ai_provider_and_model_listed_pct"] == 100.0


def test_stdio_gateway_exposes_ai_inventory_end_to_end(tmp_path):
    tok, entry = T.mint("den-chief", "DEN", ["chief.self"])
    sec = tmp_path / "secrets"
    sec.mkdir()
    (sec / "chief.orch.chief-tokens").write_text(json.dumps({"chiefs": entry}))
    (sec / "chief.den.orch-token").write_text(tok)
    base = yaml.safe_load((ROOT / "config/orchestrator.yaml").read_text())
    base.setdefault("intake", {})["secrets"] = {"dir": str(sec), "keychain": False, "env_prefix": "CHIEF_SECRET_"}
    base["chiefs"] = {**base.get("chiefs", {}), "store_dir": str(tmp_path / "chiefs")}
    cfgp = tmp_path / "c.yaml"
    cfgp.write_text(yaml.safe_dump(base))
    env = {
        "PATH": os.environ["PATH"],
        "PYTHONPATH": str(ROOT / "src"),
        "CHIEF_CONFIG": str(cfgp),
        "CHIEF_GATEWAY_TOKEN_SECRET": "chief.den.orch-token",
        "HOME": str(tmp_path),
    }
    msgs = [
        {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
        {
            "jsonrpc": "2.0",
            "id": 2,
            "method": "tools/call",
            "params": {
                "name": "register_chief",
                "arguments": {
                    "chief_id": "den-chief",
                    "family": "DEN",
                    "task_queue": "chief-den",
                    "capabilities": ["tdd"],
                    "kaneo_user": "FP3XXQXgsueYPRTktCuoxuanTJsbiNjw",
                    "identity_ref": "keychain:chief.den.orch-token",
                    "entity_type": "chief",
                    "ai_models": [{"provider": "google", "model": "gemini-2.5-pro", "version": "001"}],
                },
            },
        },
        {
            "jsonrpc": "2.0",
            "id": 3,
            "method": "tools/call",
            "params": {
                "name": "heartbeat",
                "arguments": {
                    "ai_models": [{"provider": "openai", "model": "gpt-5.1", "version": "2026-11"}]
                },
            },
        },
        {
            "jsonrpc": "2.0",
            "id": 4,
            "method": "tools/call",
            "params": {"name": "list_chiefs", "arguments": {"family": "DEN", "include_ai_inventory": True}},
        },
    ]
    p = subprocess.run(
        [sys.executable, "-m", "orchestrator.chiefs.gateway"],
        input="".join(json.dumps(m) + "\n" for m in msgs),
        capture_output=True,
        text=True,
        env=env,
        timeout=60,
    )
    assert p.returncode == 0, p.stderr
    out = [json.loads(line) for line in p.stdout.splitlines() if line.strip()]
    inv = out[3]["result"]["structuredContent"]["ai_inventory"]
    assert inv["agents_with_ai_provider_and_model_listed_pct"] == 100.0
    assert inv["entries"][0]["ai_models"] == [{"provider": "openai", "model": "gpt-5.1", "version": "2026-11"}]

    # Also verify read-only registry CLI generator (`python -m orchestrator.chiefs.registry`)
    import io

    cli_out = io.StringIO()
    rc = R.main(["--family", "DEN"], env=env, out=cli_out)
    assert rc == 0
    cli_inv = json.loads(cli_out.getvalue())
    assert cli_inv["agents_with_ai_provider_and_model_listed_pct"] == 100.0
    assert cli_inv["entries"][0]["ai_models"] == [{"provider": "openai", "model": "gpt-5.1", "version": "2026-11"}]

    cli_proc = subprocess.run(
        [sys.executable, "-m", "orchestrator.chiefs.registry", "--family", "DEN"],
        capture_output=True,
        text=True,
        env=env,
        timeout=60,
    )
    assert cli_proc.returncode == 0, cli_proc.stderr
    assert json.loads(cli_proc.stdout)["entries"][0]["ai_models"] == [
        {"provider": "openai", "model": "gpt-5.1", "version": "2026-11"}
    ]


def test_ai_inventory_io_and_latency_budget_from_config(tmp_path, monkeypatch):
    from orchestrator import config as C

    cfg = C.load(path=ROOT / "config/orchestrator.yaml", env={})
    ai_cfg = cfg["chiefs"]["ai_inventory"]
    budget = ai_cfg["io_budget"]
    assert ai_cfg["enabled"] is True and budget["max_reads"] == 1 and budget["max_audit_writes"] == 1

    clk = Clock()
    metrics = []
    reg = R.ChiefRegistry(
        tmp_path / "chiefs",
        ttl_s=60,
        clock=clk,
        default_limit=ai_cfg["default_limit"],
        max_limit=ai_cfg["max_limit"],
        ai_inventory_enabled=ai_cfg["enabled"],
        on_metric=metrics.append,
    )
    tok_den, e1 = T.mint("den-chief-000", "DEN", ["chief.self"])
    tokens = G.TokenRegistry({"chiefs": e1})
    ident_den = tokens.authenticate(tok_den)
    cfg_run = {
        **cfg,
        "repos": [{"chief": "DEN", "slug": "den", "queue": "chief-den", "enabled": True}],
    }
    gw = G.ChiefGateway(cfg_run, reg, audit=lambda **kw: None)

    for i in range(150):
        reg.register(
            f"den-chief-{i:03d}",
            "DEN",
            "chief-den",
            ["tdd"],
            "FP3XXQXgsueYPRTktCuoxuanTJsbiNjw",
            "keychain:chief.den.orch-token",
            by="ops",
            ai_models=[{"provider": "google", "model": "gemini-2.5-pro", "version": "001"}],
        )

    read_calls = 0
    orig_read = reg._read

    def count_read():
        nonlocal read_calls
        read_calls += 1
        return orig_read()

    audit_calls = 0
    orig_audit = R.append_audit

    def count_audit(*a, **kw):
        nonlocal audit_calls
        audit_calls += 1
        return orig_audit(*a, **kw)

    monkeypatch.setattr(reg, "_read", count_read)
    monkeypatch.setattr(R, "append_audit", count_audit)

    import time

    t0 = time.perf_counter()
    resp = ok(call(gw, ident_den, "list_chiefs", family="DEN", include_ai_inventory=True, limit=50, offset=0))
    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    assert read_calls <= budget["max_reads"]
    assert elapsed_ms <= budget["max_latency_ms"]
    assert resp["total"] == 150 and len(resp["chiefs"]) == 50 and resp["has_more"] is True
    inv = resp["ai_inventory"]
    assert inv["enabled"] is True
    assert inv["total_registered"] == 150
    assert inv["returned"] == 50 and inv["limit"] == 50 and inv["offset"] == 0
    assert inv["has_more"] is True and inv["next_offset"] == 50
    assert inv["agents_with_ai_provider_and_model_listed_pct"] == 100.0

    read_calls = 0
    audit_calls = 0
    ok(
        call(
            gw,
            ident_den,
            "heartbeat",
            ai_models=[{"provider": "anthropic", "model": "claude-opus-4-1", "version": "20250805"}],
        )
    )
    assert read_calls <= budget["max_reads"]
    assert audit_calls <= budget["max_audit_writes"]
    assert any(m["op"] == "list_and_inventory" and m["io_reads"] == 1 for m in metrics)

    # Kill switch off: zero chiefs.json reads for inventory
    reg_off = R.ChiefRegistry(tmp_path / "chiefs", ttl_s=60, clock=clk, ai_inventory_enabled=False)
    gw_off = G.ChiefGateway(cfg_run, reg_off, audit=lambda **kw: None)
    off_reads = 0
    orig_off_read = reg_off._read

    def count_off_read():
        nonlocal off_reads
        off_reads += 1
        return orig_off_read()

    monkeypatch.setattr(reg_off, "_read", count_off_read)
    off_inv = reg_off.ai_inventory(family="DEN")
    assert off_inv["enabled"] is False and off_inv["entries"] == [] and off_reads == 0
    gw_off_resp = ok(call(gw_off, ident_den, "list_chiefs", family="DEN", include_ai_inventory=True))
    assert gw_off_resp["ai_inventory"]["enabled"] is False
    assert gw_off_resp["ai_inventory"]["entries"] == []
