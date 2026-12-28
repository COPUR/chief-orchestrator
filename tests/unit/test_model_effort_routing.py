"""RED-first TDD tests for PLT-274: RULE-GOV-05 autonomous fail-closed model & effort routing."""

from __future__ import annotations

import asyncio
import concurrent.futures
import json
import pathlib
import subprocess

import pytest
import yaml
from gherkin.parser import Parser
from gherkin.token_scanner import TokenScanner
from temporalio.testing import WorkflowEnvironment
from temporalio.worker import Worker

ROOT = pathlib.Path(__file__).resolve().parents[2]
FEATURE = ROOT / "tests/acceptance/features/plt/207_model_effort_routing_golden_rule.feature"


class _FakeRedis:
    def __init__(self, *, down: bool = False):
        self.store: dict[str, str] = {}
        self.down = down

    def get(self, key: str) -> str | None:
        if self.down:
            raise ConnectionError("redis unreachable")
        return self.store.get(key)

    def set(self, key: str, value: str, ex: int | None = None) -> None:
        if self.down:
            raise ConnectionError("redis unreachable")
        self.store[key] = value

    def delete(self, key: str) -> None:
        if self.down:
            raise ConnectionError("redis unreachable")
        self.store.pop(key, None)

    def keys(self, pattern: str = "routing:*") -> list[str]:
        if self.down:
            raise ConnectionError("redis unreachable")
        prefix = pattern.rstrip("*")
        return [k for k in sorted(self.store.keys()) if k.startswith(prefix)]


def test_feature_207_routing_parses_all_ten_scenarios():
    doc = Parser().parse(TokenScanner(FEATURE.read_text(encoding="utf-8")))
    scenarios = [ch["scenario"] for ch in doc["feature"]["children"] if ch.get("scenario")]
    assert len(scenarios) == 10


def test_s4_security_receives_higher_tier_than_s1_with_full_attributes_redis_and_ledger(tmp_path):
    from orchestrator import model_routing as MR

    redis = _FakeRedis()
    ledger = MR.AgentEconomicsLedger(tmp_path / "agent_economics.jsonl")

    d_s1 = MR.compute_routing_decision(
        card_key="PLT-901",
        family="PLT",
        role="docs",
        band="S1",
        risk_flags=[],
        prompt_text="secret-free docs prompt",
        redis_client=redis,
        ledger=ledger,
    )
    d_s4 = MR.compute_routing_decision(
        card_key="PLT-902",
        family="PLT",
        role="reviewer",
        band="S4",
        risk_flags=["security"],
        prompt_text="security review prompt",
        redis_client=redis,
        ledger=ledger,
    )
    assert MR.tier_rank(d_s4["tier"]) > MR.tier_rank(d_s1["tier"])
    for key in ("routing:PLT-901", "routing:PLT-902"):
        stored = json.loads(redis.get(key))
        for attr in (
            "thinking_mode", "thinking_budget", "temperature", "max_output_tokens",
            "context_window", "latency_ms", "rate_limit_remaining", "tool_use",
            "provider_available", "Q", "floor", "estimated_cost_per_step", "rationale",
        ):
            assert attr in stored

    records = ledger.read_all()
    assert len(records) == 2
    assert all(len(r["prompt_sha256"]) == 64 for r in records)
    assert "secret-free docs prompt" not in (tmp_path / "agent_economics.jsonl").read_text(encoding="utf-8")


def test_fail_closed_when_missing_routing_decision_invalid_attribute_or_redis_down(tmp_path):
    from orchestrator import model_routing as MR

    # 1. Missing routing decision in Redis -> fail closed
    redis_ok = _FakeRedis()
    with pytest.raises(MR.MissingRoutingDecisionError):
        MR.require_routing_decision("PLT-903", redis_client=redis_ok)

    # 2. Invalid/missing attribute -> fail closed
    bad = {"card_key": "PLT-904", "model": "m1", "effort": "medium", "max_output_tokens": 0}
    with pytest.raises(MR.InvalidRoutingAttributeError):
        MR.validate_routing_decision(bad)

    # 3. Redis unreachable -> fail closed (no silent low fallback)
    redis_down = _FakeRedis(down=True)
    with pytest.raises(MR.RoutingRedisUnavailableError):
        MR.compute_routing_decision(
            card_key="PLT-905",
            family="PLT",
            role="implementer",
            band="S2",
            risk_flags=[],
            redis_client=redis_down,
            ledger=MR.AgentEconomicsLedger(tmp_path / "econ.jsonl"),
        )


def test_rework_escalation_and_green_de_escalation_with_redis_cleanup(tmp_path):
    from orchestrator import model_routing as MR

    redis = _FakeRedis()
    ledger = MR.AgentEconomicsLedger(tmp_path / "econ.jsonl")
    d0 = MR.compute_routing_decision(
        card_key="PLT-906",
        family="PLT",
        role="implementer",
        band="S2",
        risk_flags=[],
        redis_client=redis,
        ledger=ledger,
    )
    assert redis.get("routing:PLT-906") is not None

    d1 = MR.compute_routing_decision(
        card_key="PLT-906",
        family="PLT",
        role="implementer",
        band="S2",
        risk_flags=[],
        failed_rounds=2,
        input_spec_sound=True,
        redis_client=redis,
        ledger=ledger,
    )
    assert MR.tier_rank(d1["tier"]) > MR.tier_rank(d0["tier"])

    # Green completion de-escalates and cleans up Redis key
    MR.complete_routing_lifecycle("PLT-906", redis_client=redis)
    assert redis.get("routing:PLT-906") is None


def test_temporal_routing_workflow_and_reconcile_schedule_idempotent(tmp_path, monkeypatch):
    from orchestrator import model_routing as MR

    monkeypatch.setattr(MR.workflow, "upsert_search_attributes", lambda *a, **kw: None)
    redis = _FakeRedis()
    ledger = MR.AgentEconomicsLedger(tmp_path / "econ.jsonl")

    # Schedule reconciliation (15m, SKIP, agentops)
    created_scheds: list[str] = []

    class _FakeClient:
        async def create_schedule(self, sid: str, sched: object):
            created_scheds.append(sid)

    sres = asyncio.run(MR.ensure_routing_reconcile_schedule(_FakeClient()))
    assert sres["schedule_id"] == "routing-reconcile"
    assert sres["interval_s"] == 900
    assert sres["overlap_policy"] == "SKIP"
    assert created_scheds == ["routing-reconcile"]

    # Reconcile queued PLT-908 (no decision) and running PLT-909 (2 REQUEST_CHANGES -> escalate once)
    MR.compute_routing_decision(card_key="PLT-909", family="PLT", role="implementer", band="S2", risk_flags=[], redis_client=redis, ledger=ledger)
    tier_before = json.loads(redis.get("routing:PLT-909"))["tier"]

    tasks = [
        {"card_key": "PLT-908", "family": "PLT", "role": "implementer", "band": "S2", "state": "queued"},
        {"card_key": "PLT-909", "family": "PLT", "role": "implementer", "band": "S2", "state": "running", "request_changes": 2},
    ]
    r1 = MR.reconcile_routing_tasks(tasks, redis_client=redis, ledger=ledger)
    tier_after_1 = json.loads(redis.get("routing:PLT-909"))["tier"]
    r2 = MR.reconcile_routing_tasks(tasks, redis_client=redis, ledger=ledger)
    tier_after_2 = json.loads(redis.get("routing:PLT-909"))["tier"]

    assert redis.get("routing:PLT-908") is not None
    assert MR.tier_rank(tier_after_1) > MR.tier_rank(tier_before)
    assert tier_after_2 == tier_after_1
    assert r1["assigned"] == 1 and r2["assigned"] == 0

    # Temporal time-skipping RoutingDecisionWorkflow
    MR.set_routing_runtime_hooks(redis_client=redis, ledger=ledger)
    try:
        async def _run():
            async with await WorkflowEnvironment.start_time_skipping() as env:
                ex = concurrent.futures.ThreadPoolExecutor(max_workers=2)
                async with Worker(
                    env.client,
                    task_queue="routing-test",
                    workflows=[MR.RoutingDecisionWorkflow],
                    activities=[MR.routing_compute_decision],
                    activity_executor=ex,
                ):
                    out = await env.client.execute_workflow(
                        MR.RoutingDecisionWorkflow.run,
                        {"card_key": "PLT-910", "family": "PLT", "role": "implementer", "band": "S2", "risk_flags": []},
                        id="/plt/orchestrator/routing-decision/v01/PLT-910",
                        task_queue="routing-test",
                    )
                    assert out["card_key"] == "PLT-910" and out["effort"] in ("low", "medium", "high")

        asyncio.run(_run())
    finally:
        MR.clear_routing_runtime_hooks()


def test_nightly_recalibration_and_telegram_turkish_telemetry(tmp_path):
    from orchestrator import model_routing as MR

    ledger = MR.AgentEconomicsLedger(tmp_path / "econ.jsonl")
    for i in range(22):
        ledger.append({
            "card_key": f"PLT-{i}", "family": "PLT", "role": "implementer", "model": "model-a", "provider": "prov-a",
            "band": "S2", "effort": "medium", "tier": "T2", "thinking_mode": "on", "thinking_budget": 4096,
            "temperature": 0.2, "max_output_tokens": 4096, "context_window": 128000, "rework_round": 0,
            "duration_s": 12.0, "tokens": 1500, "estimated_cost_per_step": 0.0118, "baseline_cost_per_step": 0.0100,
            "status": "finished", "prompt_sha256": "a" * 64,
        })
    for i in range(7):
        ledger.append({
            "card_key": f"DEN-{i}", "family": "DEN", "role": "reviewer", "model": "model-b", "provider": "prov-b",
            "band": "S3", "effort": "high", "tier": "T3", "thinking_mode": "on", "thinking_budget": 8192,
            "temperature": 0.1, "max_output_tokens": 8192, "context_window": 200000, "rework_round": 1,
            "duration_s": 20.0, "tokens": 3000, "estimated_cost_per_step": 0.0200, "baseline_cost_per_step": 0.0200,
            "status": "finished", "prompt_sha256": "b" * 64,
        })

    recal = MR.run_nightly_recalibration(ledger, min_samples=20, drift_threshold_pct=15.0)
    assert recal["cells"]["model-a:S2"]["calibrated"] is True
    assert recal["cells"]["model-a:S2"]["drift_alarm"] is True
    assert recal["cells"]["model-b:S3"]["calibrated"] is False
    assert recal["cells"]["model-b:S3"]["status"] == "thin"

    redis = _FakeRedis()
    redis.set("routing:PLT-99", json.dumps({
        "card_key": "PLT-99", "family": "PLT", "role": "implementer", "model": "model-a", "provider": "prov-a",
        "effort": "medium", "thinking_mode": "on", "thinking_budget": 4096, "temperature": 0.2,
        "max_output_tokens": 4096, "context_window": 128000, "tier": "T2", "rework_round": 0,
        "estimated_cost_per_step": 0.01, "status": "running",
    }))
    report = MR.render_turkish_routing_telemetry(redis_client=redis, ledger=ledger, refused_count=1, slot="09:00 UTC+4")
    assert "09:00 UTC+4" in report
    assert "PLT-99" in report and "model-a" in report and "medium" in report
    assert "reddedilen: 1" in report.lower() or "red: 1" in report.lower()


def test_golden_principles_rule_gov_05_and_dec_16_present_add_only():
    mdc = (ROOT / "policy/golden-principles/sources/mdc/00-core-governance.mdc").read_text(encoding="utf-8")
    mod = (ROOT / "policy/golden-principles/modules/00-core-governance.md").read_text(encoding="utf-8")
    idx = yaml.safe_load((ROOT / "policy/golden-principles/rules-index.yaml").read_text(encoding="utf-8"))
    dec = (ROOT / "policy/golden-principles/DECISION-LOG.md").read_text(encoding="utf-8")
    pol = (ROOT / "policies/modules/model-effort-routing.md").read_text(encoding="utf-8")

    assert "RULE-GOV-05" in mdc and "RULE-GOV-05" in mod
    assert "DEC-16" in dec
    assert "RULE-GOV-05" in pol
    rules = idx.get("rules", idx) if isinstance(idx, dict) else idx
    found = [r for r in rules if isinstance(r, dict) and r.get("id") == "RULE-GOV-05"]
    assert len(found) == 1 and found[0]["severity"] == "BLOCKER"
