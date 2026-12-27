"""TDD unit & Temporal workflow tests for PLT-259 (UC-PLT-141 / PLT-FS-92 / PLT-F191)."""

from __future__ import annotations

import asyncio
import hashlib
import pathlib

import pytest

from orchestrator.rework_escalation import (
    CAPABILITY_TIERS,
    RULE_ID,
    ReworkEscalationWorkflow,
    build_dispatch_invocation_env,
    enforce_rework_escalation_rule,
    evaluate_rework_decision,
    extract_enqueue_tier,
    resolve_dispatch_tier,
    run_refine_order_activity,
    run_route_up_activity,
)

ROOT = pathlib.Path(__file__).resolve().parents[2]


def test_per_dispatch_tier_default_plumbing_and_provider_agnostic_adapter():
    # Absent tier/effort keeps default behavior
    assert extract_enqueue_tier({"card_key": "PLT-259"}) is None
    env_default = build_dispatch_invocation_env(base_env={"EXISTING": "1"}, tier=None)
    assert "CHIEF_CAPABILITY_TIER" not in env_default
    assert env_default["EXISTING"] == "1"

    # Explicit tier carried through to per-invocation env without mutating base_env
    base = {"EXISTING": "1"}
    tier = extract_enqueue_tier({"card_key": "PLT-259", "capability_tier": "elevated"})
    assert tier == "elevated"
    env_run = build_dispatch_invocation_env(base_env=base, tier=tier)
    assert env_run["CHIEF_CAPABILITY_TIER"] == "elevated"
    assert env_run["CHIEF_EFFORT"] == "high"
    assert "CHIEF_CAPABILITY_TIER" not in base

    # Role-to-tier resolution is provider-agnostic
    assert resolve_dispatch_tier("chief", provider="alpha") == resolve_dispatch_tier("chief", provider="beta")
    assert CAPABILITY_TIERS == ("standard", "elevated", "expert")


def test_rework_escalation_route_up_vs_refine_order():
    # Sound input + gate failure -> route up to next tier (never same tier)
    d1 = evaluate_rework_decision(gate_failed=True, input_sound=True, current_tier="standard")
    assert d1["branch"] == "route_up"
    assert d1["next_tier"] == "elevated"

    d2 = evaluate_rework_decision(gate_failed=True, input_sound=True, current_tier="elevated")
    assert d2["branch"] == "route_up"
    assert d2["next_tier"] == "expert"

    # Unsound input + gate failure -> refine_order before any re-dispatch
    d3 = evaluate_rework_decision(gate_failed=True, input_sound=False, current_tier="standard")
    assert d3["branch"] == "refine_order"
    assert d3["next_tier"] == "standard"


def test_temporal_rework_escalation_workflow_branches_state_and_idempotency():
    from temporalio.testing import WorkflowEnvironment
    from temporalio.worker import Worker

    async def _run():
        async with await WorkflowEnvironment.start_time_skipping() as env:
            async with Worker(
                env.client,
                task_queue="rework-escalation-test",
                workflows=[ReworkEscalationWorkflow],
                activities=[run_route_up_activity, run_refine_order_activity],
            ):
                handle = await env.client.start_workflow(
                    ReworkEscalationWorkflow.run,
                    {"card_key": "PLT-259", "initial_tier": "standard"},
                    id="/plt/orchestrator/rework-escalation/v01/PLT-259",
                    task_queue="rework-escalation-test",
                )
                # 1. Sound-input gate failure -> route_up to elevated
                await handle.signal(
                    ReworkEscalationWorkflow.record_rework,
                    {"attempt_key": "att-1", "gate_failed": True, "input_sound": True},
                )
                # 2. Duplicate attempt_key -> idempotent replay (no second increment)
                await handle.signal(
                    ReworkEscalationWorkflow.record_rework,
                    {"attempt_key": "att-1", "gate_failed": True, "input_sound": True},
                )
                # 3. Unsound-input gate failure -> refine_order
                await handle.signal(
                    ReworkEscalationWorkflow.record_rework,
                    {"attempt_key": "att-2", "gate_failed": True, "input_sound": False},
                )
                await handle.signal(ReworkEscalationWorkflow.complete)
                result = await handle.result()
                assert result["rework_round"] == 2
                assert result["capability_tier"] == "elevated"
                assert result["input_soundness"] == "unsound"
                assert [h["branch"] for h in result["history"]] == ["route_up", "refine_order"]

    asyncio.run(_run())


def test_golden_rule_index_module_enforcement_and_traceability():
    assert RULE_ID == "RULE-GOV-04"
    # Violation: retrying same tier on sound-input gate failure -> BLOCKER
    bad = enforce_rework_escalation_rule(gate_failed=True, input_sound=True, previous_tier="standard", next_tier="standard")
    assert bad["ok"] is False and bad["severity"] == "BLOCKER" and bad["rule_id"] == RULE_ID

    # Conforming route-up passes
    ok = enforce_rework_escalation_rule(gate_failed=True, input_sound=True, previous_tier="standard", next_tier="elevated")
    assert ok["ok"] is True

    # Artifacts exist and SOURCES.sha256 matches
    idx = ROOT / "policies" / "rules-index.yaml"
    mod = ROOT / "policies" / "modules" / "rework-escalation.md"
    csv_p = ROOT / "policies" / "traceability.csv"
    sha_p = ROOT / "policies" / "SOURCES.sha256"
    for p in (idx, mod, csv_p, sha_p):
        assert p.is_file(), f"missing policy artifact: {p}"
    assert RULE_ID in idx.read_text(encoding="utf-8")
    assert RULE_ID in mod.read_text(encoding="utf-8")
    assert RULE_ID in csv_p.read_text(encoding="utf-8")
    for line in sha_p.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        expected_sha, rel = line.split(None, 1)
        actual_sha = hashlib.sha256((ROOT / rel.strip()).read_bytes()).hexdigest()
        assert actual_sha == expected_sha
