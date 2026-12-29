"""RED-first TDD tests for PLT-275: Non-blocking Gate A/B debt carry-forward, Temporal-native escalation, and Gate A offloading."""

from __future__ import annotations

import asyncio
import concurrent.futures
import pathlib
import threading

import pytest
from gherkin.parser import Parser
from gherkin.token_scanner import TokenScanner
from temporalio.testing import WorkflowEnvironment
from temporalio.worker import Worker

ROOT = pathlib.Path(__file__).resolve().parents[2]
FEATURE = ROOT / "tests/acceptance/features/plt/208_nonblocking_gates_debt_escalation.feature"


def test_feature_208_nonblocking_debt_parses_all_five_scenarios():
    doc = Parser().parse(TokenScanner(FEATURE.read_text(encoding="utf-8")))
    scenarios = [ch["scenario"] for ch in doc["feature"]["children"] if ch.get("scenario")]
    assert len(scenarios) == 5


def test_req1_nonblocking_gates_debt_store_attach_1500c_clear_and_security_blocker_p0_route(tmp_path):
    from orchestrator import debt_escalation as DE

    store = DE.DebtLedgerStore(tmp_path / "debt.jsonl")
    d1 = store.record_debt(
        family="DEN",
        repo="COPUR/daily-ev-news-agent",
        card_key="DEN-401",
        gate="gate_b",
        finding="missing negative scenario coverage",
        severity="major",
        src_ref="PR#401",
    )
    d2 = store.record_debt(
        family="DEN",
        repo="COPUR/daily-ev-news-agent",
        card_key="DEN-402",
        gate="gate_a",
        finding="sizing breakdown incomplete " + ("x" * 1600),
        severity="minor",
        src_ref="order-den-402.md",
    )
    assert d1["debt_id"] and d1["status"] == "open"

    # Attach open debt as "Debt to clear" capped <= 1500 chars
    section = DE.format_debt_to_clear_section(store.open_debt_for(family="DEN", repo="COPUR/daily-ev-news-agent"))
    assert section.startswith("Debt to clear:")
    assert d1["debt_id"] in section and d2["debt_id"] in section
    assert len(section) <= 1500

    base_order = "ORDERS v2\nCard: DEN-403\nFamily: DEN\nScope: next increment\n"
    enriched = DE.attach_debt_to_order(base_order, store.open_debt_for(family="DEN", repo="COPUR/daily-ev-news-agent"))
    assert "Debt to clear:" in enriched and d1["debt_id"] in enriched

    # Gate B verifies debt clearance and marks open debt cleared
    v_fail = DE.verify_and_clear_debt(store=store, family="DEN", repo="COPUR/daily-ev-news-agent", cleared_ids=[d1["debt_id"]], pr_ref="PR#403")
    assert v_fail["all_cleared"] is False and d2["debt_id"] in v_fail["remaining_ids"]
    v_ok = DE.verify_and_clear_debt(store=store, family="DEN", repo="COPUR/daily-ev-news-agent", cleared_ids=[d1["debt_id"], d2["debt_id"]], pr_ref="PR#403")
    assert v_ok["all_cleared"] is True and store.open_debt_for(family="DEN", repo="COPUR/daily-ev-news-agent") == []

    # Security BLOCKER (secrets/critical CVE): refuses main merge, routes P0 fix, family stays non-idle
    p0_routed: list[dict] = []
    sec_res = DE.evaluate_nonblocking_gate_b_decision(
        family="DEN",
        repo="COPUR/daily-ev-news-agent",
        card_key="DEN-404",
        pr_ref="PR#404",
        findings=[{"code": "secrets_detected", "severity": "BLOCKER", "security": True}],
        debt_store=store,
        p0_router=lambda item: p0_routed.append(item),
    )
    assert sec_res["allow_main_merge"] is False
    assert sec_res["family_blocked"] is False
    assert sec_res["p0_routed"] is True and len(p0_routed) == 1

    # Non-security finding: records DEBT, family stays non-idle
    ns_res = DE.evaluate_nonblocking_gate_b_decision(
        family="DEN",
        repo="COPUR/daily-ev-news-agent",
        card_key="DEN-405",
        pr_ref="PR#405",
        findings=[{"code": "style_warning", "severity": "minor", "security": False}],
        debt_store=store,
        p0_router=lambda item: p0_routed.append(item),
    )
    assert ns_res["family_blocked"] is False
    assert len(ns_res["debt_recorded"]) == 1


def test_req2_temporal_failure_recovery_sound_escalates_via_child_wf_and_bad_redrafts_never_idle(tmp_path):
    from orchestrator import debt_escalation as DE

    redrafts: list[dict] = []
    DE.set_debt_runtime_hooks(
        ba_redrafter=lambda payload: (redrafts.append(payload) or {"status": "submitted_to_gate_a", "card_key": payload["card_key"]}),
    )
    try:
        async def _run():
            async with await WorkflowEnvironment.start_time_skipping() as env:
                ex = concurrent.futures.ThreadPoolExecutor(max_workers=2)
                async with Worker(
                    env.client,
                    task_queue="plt275-recovery",
                    workflows=[DE.FailureRecoveryWorkflow, DE.DebtEscalationChildWorkflow],
                    activities=[DE.escalate_tier_activity, DE.redraft_bad_input_activity],
                    activity_executor=ex,
                ):
                    # 1. Sound failure/timeout -> child workflow escalates tier, family stays active
                    r_sound = await env.client.execute_workflow(
                        DE.FailureRecoveryWorkflow.run,
                        {
                            "card_key": "PLT-501",
                            "family": "PLT",
                            "role": "implementer",
                            "band": "S2",
                            "input_sound": True,
                            "failure_reason": "timeout",
                        },
                        id="/plt/orchestrator/failure-recovery/v01/PLT-501",
                        task_queue="plt275-recovery",
                    )
                    assert r_sound["action"] == "escalated_tier"
                    assert r_sound["family_idle"] is False
                    assert r_sound["routing"]["tier"] in ("T3", "T4")
                    assert r_sound["routing"]["thinking_mode"] == "on"

                    # 2. Bad/unmapped input -> BA redraft via refs+Kaneo, family stays active
                    r_bad = await env.client.execute_workflow(
                        DE.FailureRecoveryWorkflow.run,
                        {
                            "card_key": "PLT-502",
                            "family": "PLT",
                            "role": "implementer",
                            "band": "S2",
                            "input_sound": False,
                            "failure_reason": "unmapped_spec_id",
                        },
                        id="/plt/orchestrator/failure-recovery/v01/PLT-502",
                        task_queue="plt275-recovery",
                    )
                    assert r_bad["action"] == "ba_redraft"
                    assert r_bad["family_idle"] is False
                    assert len(redrafts) == 1

        asyncio.run(_run())
    finally:
        DE.clear_debt_runtime_hooks()


def test_req3_raised_coding_floor_and_debt_to_clear_uplifts_tier_thinking_memo_ledger_and_telegram(tmp_path):
    from orchestrator import model_routing as MR

    ledger = MR.AgentEconomicsLedger(tmp_path / "econ.jsonl")

    # 1. Coding role (implementer) even at S1 selects thinking/reasoning profile (thinking_mode='on', effort != 'low')
    d_code = MR.compute_routing_decision(
        card_key="PLT-601",
        family="PLT",
        role="implementer",
        band="S1",
        risk_flags=[],
        ledger=ledger,
    )
    assert d_code["thinking_mode"] == "on" and int(d_code["thinking_budget"]) > 0
    assert d_code["effort"] != "low"

    # 2. Non-empty debt_ids ("Debt to clear") uplifts tier >= +1, thinking='on', effort != 'low', rationale, debt_escalation=True
    d_base = MR.compute_routing_decision(
        card_key="PLT-602",
        family="PLT",
        role="implementer",
        band="S2",
        risk_flags=[],
    )
    d_debt = MR.compute_routing_decision(
        card_key="PLT-602",
        family="PLT",
        role="implementer",
        band="S2",
        risk_flags=[],
        debt_ids=["DEBT-001", "DEBT-002"],
        ledger=ledger,
    )
    assert MR.tier_rank(d_debt["tier"]) >= MR.tier_rank(d_base["tier"]) + 1
    assert d_debt["thinking_mode"] == "on" and int(d_debt["thinking_budget"]) > 0
    assert d_debt["effort"] != "low"
    assert d_debt["debt_escalation"] is True
    assert d_debt["debt_ids"] == ["DEBT-001", "DEBT-002"]
    assert d_debt["tier_uplift"] >= 1
    assert "debt_escalation=true" in d_debt["rationale"].lower()

    memo = MR.build_routing_memo(d_debt)
    assert memo["debt_escalation"] is True and memo["debt_ids"] == ["DEBT-001", "DEBT-002"] and memo["tier_uplift"] >= 1

    # Ledger recorded debt_escalation, debt_ids, uplift
    recs = [r for r in ledger.read_all() if r.get("card_key") == "PLT-602"]
    assert recs and recs[-1]["debt_escalation"] is True and recs[-1]["debt_ids"] == ["DEBT-001", "DEBT-002"]

    # Telegram telemetry surfaces debt_escalation=true, debt_ids, uplift, debt count & age
    report = MR.render_turkish_routing_telemetry(
        visibility_records=[d_debt],
        ledger=ledger,
        refused_count=0,
        slot="15m",
        open_debt_count=2,
        open_debt_max_age_h=14,
    )
    assert "debt_escalation=true" in report.lower()
    assert "DEBT-001" in report
    assert "borç:2(14s)" in report.lower() or "debt:2(14h)" in report.lower()


def test_req4_gate_a_offloads_sync_calls_via_asyncio_to_thread_and_emits_heartbeats(tmp_path, monkeypatch):
    from orchestrator import gate_a_automation as GA

    main_tid = threading.get_ident()
    checklist_tids: list[int] = []
    heartbeats: list[str] = []
    monkeypatch.setattr(GA.activity, "heartbeat", lambda *args: heartbeats.append(str(args[0] if args else "")))

    class _ThreadTrackingAdapter:
        def run_checklist(self, role_cfg, draft):
            checklist_tids.append(threading.get_ident())
            return []

        def remediate_gap(self, role_cfg, draft, gap):
            return False

    reg = GA.AdapterRegistry(allow_stub=False)
    adapter = _ThreadTrackingAdapter()
    reg.register("checker-p", adapter)
    reg.register("worker-p", adapter)
    roles = GA.RolesConfig(
        drafter=GA.RoleModelConfig(provider="drafter-p", model="m-d", effort="medium"),
        gate_a_checker=GA.RoleModelConfig(provider="checker-p", model="m-c", effort="high"),
        subagent_worker=GA.RoleModelConfig(provider="worker-p", model="m-w", effort="medium"),
    )
    draft = GA.CardDraft(
        card_key="PLT-701",
        family="PLT",
        target_repo="COPUR/chief-orchestrator",
        order_sha256="a" * 64,
        feature_path="tests/acceptance/features/plt/208_nonblocking_gates_debt_escalation.feature",
        aidlc_required=False,
        aidlc_evidence_present=False,
    )
    approvals = tmp_path / "approvals.json"
    approvals.write_text("{}", encoding="utf-8")
    out = asyncio.run(
        GA.execute_gate_a(
            GA.GateAChecklistInput(draft=draft, roles=roles, approvals_path=str(approvals)),
            registry=reg,
        )
    )
    assert out["status"] == "APPROVED"
    assert checklist_tids and checklist_tids[0] != main_tid, "run_checklist must run off event-loop thread via asyncio.to_thread"
    assert len(heartbeats) >= 2, f"expected activity.heartbeat calls, got {heartbeats}"
