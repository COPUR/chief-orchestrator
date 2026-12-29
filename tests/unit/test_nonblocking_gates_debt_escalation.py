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


def test_r2_1_journey_chief_workflow_dispatch_failure_invalid_model_recovers_escalates_and_re_dispatches(tmp_path, monkeypatch):
    from temporalio import activity as _act
    from orchestrator import debt_escalation as DE
    from orchestrator import workflows as WF

    monkeypatch.setattr(WF.workflow, "upsert_search_attributes", lambda *a, **kw: None)
    calls: list[dict] = []

    @_act.defn(name="dispatch_vm_chief_order")
    def _flaky_dispatch(cfg, family, order_path, card_key="", attempt_key="", conversation_id=None, task_id="", capability_tier="") -> dict:
        vcfg = (cfg or {}).get("vm_dispatch") or {}
        routed = vcfg.get("routing_decision")
        calls.append({"attempt_key": attempt_key, "capability_tier": capability_tier, "routing_decision": routed})
        if len(calls) == 1:
            raise RuntimeError("invalid model selection: unmapped logical profile")
        assert routed is not None and routed["tier"] in ("T3", "T4")
        assert routed["thinking_mode"] == "on" and routed["concrete_model"]
        return {"status": "ok", "card_key": card_key, "attempt_key": attempt_key, "routing_decision": routed}

    async def _run():
        async with await WorkflowEnvironment.start_time_skipping() as env:
            ex = concurrent.futures.ThreadPoolExecutor(max_workers=4)
            async with Worker(
                env.client,
                task_queue="plt275-r2-journey",
                workflows=[WF.ChiefWorkflow, DE.FailureRecoveryWorkflow, DE.DebtEscalationChildWorkflow],
                activities=[_flaky_dispatch, DE.escalate_tier_activity, DE.redraft_bad_input_activity],
                activity_executor=ex,
            ):
                handle = await env.client.start_workflow(
                    WF.ChiefWorkflow.run,
                    {"chief": "PLT", "wip": 1, "vm_dispatch_cfg": {"vm_dispatch": {"enabled": True}}},
                    id="chief-PLT-r2-recovery",
                    task_queue="plt275-r2-journey",
                )
                await handle.signal(
                    WF.ChiefWorkflow.enqueue,
                    {"card_key": "PLT-801", "order_path": "orders/plt-801.md", "attempt_key": "PLT-801:1", "capability_tier": "medium"},
                )
                board: dict = {}
                for _ in range(60):
                    board = await handle.query(WF.ChiefWorkflow.board)
                    if board.get("done", 0) >= 1 and board.get("running", 0) == 0:
                        break
                    await asyncio.sleep(0.05)
                assert len(calls) == 2, f"expected failed attempt 1 + recovered attempt 2, got {calls}"
                assert board["done"] == 1
                assert len(board.get("recoveries") or []) == 1
                assert board["recoveries"][0]["action"] == "escalated_tier"
                await handle.cancel()

    asyncio.run(_run())


def test_r2_2_pg_debt_store_uses_parameterized_psql_and_optional_kaneo_persistence():
    from orchestrator import debt_escalation as DE

    sql_calls: list[tuple[list[str], str]] = []
    kaneo_notes: list[dict] = []
    rows_state: dict[str, dict] = {}

    def _fake_psql(args: list[str], sql: str) -> str:
        sql_calls.append((list(args), sql))
        vars_map: dict[str, str] = {}
        i = 0
        while i < len(args):
            if args[i] == "-v" and i + 1 < len(args) and "=" in args[i + 1]:
                k, v = args[i + 1].split("=", 1)
                vars_map[k] = v
                i += 2
            else:
                i += 1
        low = sql.lower()
        if "insert into" in low:
            rows_state[vars_map["debt_id"]] = {**vars_map, "status": "open", "created_at": "2026-12-29T20:00:00+00:00"}
            return vars_map["debt_id"]
        if "update " in low and "status = 'cleared'" in low:
            if vars_map["debt_id"] in rows_state:
                rows_state[vars_map["debt_id"]]["status"] = "cleared"
            return vars_map["debt_id"]
        if "select " in low:
            lines = []
            for r in rows_state.values():
                if r["status"] == "open" and r["family"] == vars_map.get("family"):
                    if not vars_map.get("repo") or r["repo"] == vars_map.get("repo"):
                        lines.append("\x1f".join([r["debt_id"], r["family"], r["repo"], r["card_key"], r["gate"], r["finding"], r["severity"], r["src_ref"], r["status"], r["created_at"]]))
            return "\n".join(lines)
        return ""

    pg = DE.PgDebtStore(
        {"release": {"pg_container": "agent-squads-postgres-1", "pg_db": "temporal", "pg_user": "temporal_orch", "schema": "chief_release"}},
        psql_runner=_fake_psql,
        kaneo_debt_recorder=lambda rec: kaneo_notes.append(rec),
    )
    pg.ensure_schema()
    d = pg.record_debt(
        family="DEN",
        repo="COPUR/daily-ev-news-agent",
        card_key="DEN-810",
        gate="gate_b",
        finding="missing test; drop table users;--",
        severity="major",
        src_ref="PR#810",
    )
    # Parameterized psql variables: SQL text must never interpolate finding directly
    insert_sql = [s for _, s in sql_calls if "insert into" in s.lower()][0]
    assert "drop table users" not in insert_sql
    assert ":'finding'" in insert_sql
    assert len(kaneo_notes) == 1 and kaneo_notes[0]["debt_id"] == d["debt_id"]

    opened = pg.open_debt_for(family="DEN", repo="COPUR/daily-ev-news-agent")
    assert len(opened) == 1 and opened[0]["debt_id"] == d["debt_id"]
    pg.mark_cleared(d["debt_id"], pr_ref="PR#811")
    assert pg.open_debt_for(family="DEN", repo="COPUR/daily-ev-news-agent") == []


def test_r2_3_chief_feed_attaches_open_debt_to_next_order_and_routes_with_debt_escalation(tmp_path):
    from orchestrator import chief_feed as CF
    from orchestrator import config as CFG
    from orchestrator import debt_escalation as DE

    orders_dir = tmp_path / "orders"
    orders_dir.mkdir()
    approvals_path = tmp_path / "approvals.json"
    approvals_path.write_text("{}", encoding="utf-8")
    den_repo = tmp_path / "den-repo"
    (den_repo / "docs").mkdir(parents=True)
    (den_repo / "docs/README.md").write_text("# DEN\nUC-NEWS-02\n", encoding="utf-8")

    debt_store = DE.DebtLedgerStore(tmp_path / "debt.jsonl")
    d1 = debt_store.record_debt(
        family="DEN",
        repo="COPUR/daily-ev-news-agent",
        card_key="DEN-820",
        gate="gate_b",
        finding="coverage gap on parser",
        severity="major",
        src_ref="PR#820",
    )

    res = CF.generate_ba_mvp_iteration(
        family="DEN",
        ba_refs_path=CFG.chief_feed_env()["ba_refs_path"],
        intake_dir=orders_dir,
        approvals_path=approvals_path,
        family_repo_root=den_repo,
        kaneo_creator=lambda **kw: {"card_key": "DEN-821", "task_id": "t-den-821"},
        require_kaneo=True,
        debt_store=debt_store,
    )
    assert res["status"] == "submitted_to_gate_a", res
    order_txt = pathlib.Path(res["order_path"]).read_text(encoding="utf-8")
    assert "Debt to clear:" in order_txt and d1["debt_id"] in order_txt
    assert res["debt_ids"] == [d1["debt_id"]]
    routed = res["routing_decision"]
    assert routed["debt_escalation"] is True
    assert routed["tier_uplift"] >= 1
    assert routed["thinking_mode"] == "on"
    assert routed["effort"] != "low"
    assert routed["concrete_model"]


def test_r2_4_live_gate_b_production_sweep_nonblocking_records_debt_and_only_security_blocker_refuses_merge(tmp_path):
    from orchestrator import debt_escalation as DE
    from orchestrator import gate_b_prod as GBP

    debt_store = DE.DebtLedgerStore(tmp_path / "debt.jsonl")
    ledger = GBP.GateBProductionLedger(tmp_path / "gate-b.jsonl")
    store = GBP.GateBDecisionStore(tmp_path / "decisions.json")
    merges: list[tuple] = []
    p0s: list[dict] = []

    pr_nonsec = {
        "repo": "COPUR/daily-ev-news-agent",
        "repo_language": "typescript",
        "pr_number": 301,
        "head_sha": "sha301",
        "card_key": "DEN-301",
        "owning_chief": "DEN",
        "author": "chief-den",
        "ci_status": "green",
        "audit": {"marker": False, "sha": "", "verdict": "", "auditor": "", "coverage_ok": False, "integrity_ok": False},
        "coverage_bundle_pct": 80.0,
        "coverage_modules": {"m": 78.0},
        "manifest_intact": False,
        "gherkin_ok": False,
        "java_25_ok": True,
        "dep_adoption_ok": False,
        "open_blockers": 1,
        "mergeable": True,
    }
    pr_sec = {
        "repo": "COPUR/daily-ev-news-agent",
        "repo_language": "typescript",
        "pr_number": 302,
        "head_sha": "sha302",
        "card_key": "DEN-302",
        "owning_chief": "DEN",
        "author": "chief-den",
        "ci_status": "green",
        "security_blockers": [{"code": "secrets_detected", "severity": "BLOCKER", "security": True}],
        "audit": {"marker": True, "sha": "sha302", "verdict": "PASS", "auditor": "independent-auditor", "coverage_ok": True, "integrity_ok": True},
        "coverage_bundle_pct": 90.0,
        "coverage_modules": {"m": 90.0},
        "manifest_intact": True,
        "gherkin_ok": True,
        "java_25_ok": True,
        "dep_adoption_ok": True,
        "open_blockers": 0,
        "mergeable": True,
    }

    sweep = GBP.run_gate_b_production_sweep(
        prs=[pr_nonsec, pr_sec],
        paused=False,
        store=store,
        ledger=ledger,
        head_sha_fetcher=lambda r, n: f"sha{n}",
        merger=lambda r, n, s: (merges.append((r, n, s)) or {"merge_sha": f"m_{s}"}),
        held_prs=set(),
        debt_store=debt_store,
        p0_router=lambda item: p0s.append(item),
    )
    by_pr = {r["pr_number"]: r for r in sweep["results"]}
    # Non-security gate findings record DEBT and DO NOT block merge or idle family
    assert by_pr[301]["status"] == "merged"
    assert by_pr[301]["family_blocked"] is False
    assert len(by_pr[301]["debt_recorded"]) >= 1
    assert len(debt_store.open_debt_for(family="DEN", repo="COPUR/daily-ev-news-agent")) >= 1
    assert ("COPUR/daily-ev-news-agent", 301, "sha301") in merges

    # Security BLOCKER refuses merge to main and routes P0 fix while family stays unblocked
    assert by_pr[302]["status"] == "security_blocked"
    assert by_pr[302]["allow_main_merge"] is False
    assert by_pr[302]["family_blocked"] is False
    assert by_pr[302]["p0_routed"] is True and len(p0s) == 1
    assert all(n != 302 for _, n, _ in merges)
