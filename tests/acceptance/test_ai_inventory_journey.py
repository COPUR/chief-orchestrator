"""BDD acceptance journey test for PLT-130 (tests/acceptance/features/ai_provider_inventory.feature).
Runs against real ChiefRegistry, ChiefGateway, TokenRegistry, config loader, and CLI registry.main() (no stubs)."""
from __future__ import annotations
import io
import json
import os
import pathlib
import re
import sys

import pytest
import yaml
from gherkin.parser import Parser
from gherkin.token_scanner import TokenScanner

ROOT = pathlib.Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

from orchestrator import config as C  # noqa: E402
from orchestrator.chiefs import gateway as G, registry as R, tokens as T  # noqa: E402

FEATURE = ROOT / "tests/acceptance/features/ai_provider_inventory.feature"


def scenarios():
    doc = Parser().parse(TokenScanner(FEATURE.read_text()))
    return [
        pytest.param(ch["scenario"], id=ch["scenario"]["name"])
        for ch in doc["feature"]["children"]
        if ch.get("scenario")
    ]


class Clock:
    t = 5000.0

    def __call__(self):
        return self.t


class World:
    def __init__(self, tmp_path):
        self.tmp = tmp_path
        self.clk = Clock()
        self.reads = 0
        self.cfg_path = tmp_path / "orchestrator.yaml"
        base = yaml.safe_load((ROOT / "config/orchestrator.yaml").read_text())
        sec = tmp_path / "secrets"
        sec.mkdir()
        base.setdefault("intake", {})["secrets"] = {"dir": str(sec), "keychain": False, "env_prefix": "CHIEF_SECRET_"}
        base["chiefs"] = {**base.get("chiefs", {}), "store_dir": str(tmp_path / "chiefs")}
        self.cfg_path.write_text(yaml.safe_dump(base))
        self.cfg = C.load(path=self.cfg_path, env={})
        self.reg = R.from_config(self.cfg, clock=self.clk)
        orig_read = self.reg._read

        def counting_read():
            self.reads += 1
            return orig_read()

        self.reg._read = counting_read

        tok_den, e1 = T.mint("den-chief", "DEN", ["chief.self"])
        tok_agent, e2 = T.mint("den-coder", "DEN", ["chief.self"])
        tok_adm, e3 = T.mint("ops-admin", "PLT", ["orchestrator.admin"])
        tokens = G.TokenRegistry({"chiefs": {**e1, **e2, **e3}})
        self.audit = []
        self.gw = G.ChiefGateway(self.cfg, self.reg, audit=lambda **kw: self.audit.append(kw))
        self.ids = {
            "den-chief": tokens.authenticate(tok_den),
            "den-coder": tokens.authenticate(tok_agent),
            "ops-admin": tokens.authenticate(tok_adm),
        }
        self.env = {
            "PATH": os.environ["PATH"],
            "PYTHONPATH": str(ROOT / "src"),
            "CHIEF_CONFIG": str(self.cfg_path),
            "HOME": str(tmp_path),
        }
        self.inv = None
        self.cli_inv = None

    def call(self, who, tool, **args):
        resp = self.gw.handle(
            {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": tool, "arguments": args}},
            self.ids[who],
        )
        assert "result" in resp and not resp["result"].get("isError"), resp
        return resp["result"]["structuredContent"]


STEPS = []


def step(rx):
    def deco(fn):
        STEPS.append((re.compile("^" + rx + "$"), fn))
        return fn
    return deco


@step(r"agents and chiefs call one or more AI providers and models")
def _register_entities(w):
    w.call(
        "den-chief",
        "register_chief",
        chief_id="den-chief",
        family="DEN",
        task_queue="chief-den",
        capabilities=["tdd", "bdd"],
        kaneo_user="FP3XXQXgsueYPRTktCuoxuanTJsbiNjw",
        identity_ref="keychain:chief.den.orch-token",
        entity_type="chief",
        ai_models=[{"provider": "google", "model": "gemini-4-neon", "version": "high"}],
    )
    w.call(
        "den-coder",
        "register_chief",
        chief_id="den-coder",
        family="DEN",
        task_queue="chief-den",
        capabilities=["tdd"],
        kaneo_user="FP3XXQXgsueYPRTktCuoxuanTJsbiNjw",
        identity_ref="keychain:chief.den.orch-token",
        entity_type="agent",
        ai_models=[
            {"provider": "anthropic", "model": "claude-opus-4-1", "version": "20250805"},
            {"provider": "openai", "model": "gpt-5.1", "version": "2026-11"},
        ],
    )


@step(r"the AI inventory is generated")
def _generate_inventory(w):
    w.reads = 0
    resp = w.call("ops-admin", "list_chiefs", include_ai_inventory=True, limit=10, offset=0)
    assert w.reads == 1, f"expected single chiefs.json read, got {w.reads}"
    assert resp["limit"] == 10 and resp["offset"] == 0 and resp["has_more"] is False
    w.inv = resp["ai_inventory"]

    cli_out = io.StringIO()
    assert R.main(["--limit", "10", "--offset", "0"], env=w.env, out=cli_out) == 0
    w.cli_inv = json.loads(cli_out.getvalue())


@step(r"every registered agent and chief is listed with its AI provider\(s\), model\(s\) and model version\(s\)")
def _assert_all_listed(w):
    for payload in (w.inv, w.cli_inv):
        assert payload["enabled"] is True
        assert payload["total_registered"] == 2
        assert payload["returned"] == 2
        by_id = {e["chief_id"]: e for e in payload["entries"]}
        assert by_id["den-chief"]["entity_type"] == "chief"
        assert by_id["den-chief"]["providers"] == ["google"]
        assert by_id["den-chief"]["ai_models"] == [
            {"provider": "google", "model": "gemini-4-neon", "version": "high"}
        ]
        assert by_id["den-coder"]["entity_type"] == "agent"
        assert by_id["den-coder"]["providers"] == ["anthropic", "openai"]


@step(r"a provider or model change is reflected in the inventory without a manual edit")
def _assert_live_update(w):
    w.clk.t += 10
    new_models = [{"provider": "anthropic", "model": "claude-sonnet-4-5", "version": "20261001"}]
    w.call("den-chief", "heartbeat", ai_models=new_models)
    w.reads = 0
    refreshed = w.call("den-chief", "list_chiefs", family="DEN", include_ai_inventory=True)["ai_inventory"]
    assert w.reads == 1
    by_id = {e["chief_id"]: e for e in refreshed["entries"]}
    assert by_id["den-chief"]["ai_models"] == new_models
    assert by_id["den-chief"]["providers"] == ["anthropic"]


@step(r"the KPI agents_with_ai_provider_and_model_listed_pct is at least 100")
def _assert_kpi(w):
    assert w.inv["agents_with_ai_provider_and_model_listed_pct"] >= 100.0


@pytest.mark.parametrize("sc", scenarios())
def test_ai_inventory_journey(tmp_path, sc):
    w = World(tmp_path)
    for st in sc["steps"]:
        for rx, fn in STEPS:
            m = rx.match(st["text"])
            if m:
                fn(w, *m.groups())
                break
        else:
            raise AssertionError(f"no step definition for: {st['keyword']}{st['text']}")
