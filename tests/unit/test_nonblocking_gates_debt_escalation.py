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
        card_key="DEN-821",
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
    # Non-security gate findings record DEBT and DO NOT idle family. With CI green and the PR
    # mergeable, the PR merges; the findings stay as debt (owner rules 28-29 Dec 2026, EL-203).
    assert by_pr[301]["status"] == "merged"
    assert any(n == 301 for _, n, _ in merges)
    assert len(by_pr[301]["debt_recorded"]) >= 1
    assert by_pr[301]["family_blocked"] is False
    assert len(debt_store.open_debt_for(family="DEN", repo="COPUR/daily-ev-news-agent")) >= 1

    # Security BLOCKER refuses merge to main and routes P0 fix while family stays unblocked
    assert by_pr[302]["status"] == "security_blocked"
    assert by_pr[302]["allow_main_merge"] is False
    assert by_pr[302]["family_blocked"] is False
    assert by_pr[302]["p0_routed"] is True and len(p0s) == 1
    assert all(n != 302 for _, n, _ in merges)


def _write_vm_chief_config(path: pathlib.Path, *, pg_container: str = "vm-live-postgres", pg_db: str = "chief_vm_db", pg_user: str = "vm_orch", schema: str = "chief_release_vm", store: str = "pg", var_dir: str = "var/release") -> pathlib.Path:
    base = (ROOT / "config/orchestrator.yaml").read_text(encoding="utf-8")
    import yaml

    doc = yaml.safe_load(base)
    doc["release"]["store"] = store
    doc["release"]["pg_container"] = pg_container
    doc["release"]["pg_db"] = pg_db
    doc["release"]["pg_user"] = pg_user
    doc["release"]["schema"] = schema
    doc["release"]["var_dir"] = var_dir
    path.write_text(yaml.safe_dump(doc, sort_keys=False), encoding="utf-8")
    return path


def test_r3_1_pg_debt_store_and_open_debt_store_load_vm_postgres_from_chief_config_never_hardcoded_missing_container(tmp_path, monkeypatch):
    from orchestrator import debt_escalation as DE

    cfg_path = _write_vm_chief_config(
        tmp_path / "vm-orchestrator.yaml",
        pg_container="vm-live-postgres",
        pg_db="chief_vm_db",
        pg_user="vm_orch",
        schema="chief_release_vm",
    )
    monkeypatch.setenv("CHIEF_CONFIG", str(cfg_path))

    # open_debt_store() with NO config arg must load CHIEF_CONFIG (not default to agent-squads-postgres-1)
    store = DE.open_debt_store()
    assert isinstance(store, DE.PgDebtStore)
    assert store.container == "vm-live-postgres"
    assert store.db == "chief_vm_db"
    assert store.user == "vm_orch"
    assert store.schema == "chief_release_vm"

    # PgDebtStore({}) with missing release Postgres settings must fail closed (never invent agent-squads-postgres-1)
    with pytest.raises(ValueError, match="pg_container"):
        DE.PgDebtStore({})


def test_r3_2_worker_boot_installs_configured_debt_store_and_feed_activity_constructs_from_config(tmp_path, monkeypatch):
    import subprocess
    from orchestrator import chief_feed as CF
    from orchestrator import config as CFG
    from orchestrator import debt_escalation as DE
    from orchestrator import gate_b_prod as GBP
    from orchestrator import worker as W

    cfg_path = _write_vm_chief_config(tmp_path / "vm-orchestrator.yaml", pg_container="vm-live-postgres")
    monkeypatch.setenv("CHIEF_CONFIG", str(cfg_path))
    CF.clear_chief_feed_runtime_hooks()
    try:
        # 1. Worker boot helper installs configured PgDebtStore onto chief_feed and gate_b_prod
        installed = W.install_runtime_debt_store(CFG.load())
        assert isinstance(installed, DE.PgDebtStore)
        assert installed.container == "vm-live-postgres"
        assert CF.get_chief_feed_runtime_hooks().get("debt_store") is installed
        assert GBP.get_gate_b_runtime_hooks().get("debt_store") is installed

        # 2. Even with hooks cleared, feed activity constructs debt store from CHIEF_CONFIG and queries vm-live-postgres
        CF.clear_chief_feed_runtime_hooks()
        orders_dir = tmp_path / "orders"
        orders_dir.mkdir()
        approvals = tmp_path / "approvals.json"
        approvals.write_text("{}", encoding="utf-8")
        den_repo = tmp_path / "den-repo"
        (den_repo / "docs").mkdir(parents=True)
        (den_repo / "docs/README.md").write_text("# DEN\nUC-NEWS-02\n", encoding="utf-8")
        monkeypatch.setenv("CHIEF_FEED_ORDERS_DIR", str(orders_dir))
        monkeypatch.setenv("CHIEF_FEED_APPROVALS_PATH", str(approvals))
        monkeypatch.setenv("CHIEF_FEED_FAMILY_REPO_ROOTS", f"DEN={den_repo}")

        psql_cmds: list[list[str]] = []

        def _fake_subproc(cmd, **kw):
            psql_cmds.append(list(cmd))
            sql = kw.get("input") or ""
            if "select " in sql.lower():
                row = "\x1f".join([
                    "DEBT-DEN-AA11BB22", "DEN", "COPUR/daily-ev-news-agent", "DEN-905",
                    "gate_b", "missing regression test", "major", "PR#900", "open", "2026-12-29T20:00:00+00:00",
                ])
                return subprocess.CompletedProcess(cmd, 0, stdout=row + "\n", stderr="")
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

        monkeypatch.setattr(DE.subprocess, "run", _fake_subproc)
        CF.set_chief_feed_runtime_hooks(kaneo_creator=lambda **kw: {"card_key": "DEN-905", "task_id": "t-den-905"})

        res = CF.ba_mvp_iteration_generate({"family": "DEN"})
        assert res["status"] == "submitted_to_gate_a", res
        assert any("vm-live-postgres" in cmd for cmd in psql_cmds), f"expected vm-live-postgres psql call, got {psql_cmds}"
        assert res["debt_ids"] == ["DEBT-DEN-AA11BB22"]
        assert "Debt to clear: DEBT-DEN-AA11BB22" in pathlib.Path(res["order_path"]).read_text(encoding="utf-8")
    finally:
        CF.clear_chief_feed_runtime_hooks()
        if hasattr(GBP, "clear_gate_b_runtime_hooks"):
            GBP.clear_gate_b_runtime_hooks()


def test_r3_3_chief_feed_next_approved_order_attaches_open_debt_and_routes_with_debt_escalation(tmp_path, monkeypatch):
    import hashlib
    import json
    from orchestrator import chief_feed as CF
    from orchestrator import debt_escalation as DE

    var_dir = tmp_path / "release-var"
    cfg_path = _write_vm_chief_config(tmp_path / "vm-file.yaml", store="file", var_dir=str(var_dir))
    monkeypatch.setenv("CHIEF_CONFIG", str(cfg_path))
    CF.clear_chief_feed_runtime_hooks()

    # Seed open debt in configured store (no manual hook installed)
    store = DE.open_debt_store()
    d1 = store.record_debt(
        family="DEN",
        repo="COPUR/daily-ev-news-agent",
        card_key="DEN-912",
        gate="gate_b",
        finding="missing branch coverage on parser",
        severity="major",
        src_ref="PR#910",
    )
    d2 = store.record_debt(
        family="DEN",
        repo="COPUR/daily-ev-news-agent",
        card_key="DEN-911",
        gate="gate_a",
        finding="oversized gap " + ("z" * 1600),
        severity="minor",
        src_ref="order-den-911.md",
    )

    orders_dir = tmp_path / "orders"
    orders_dir.mkdir()
    hold_dir = tmp_path / "locks"
    hold_dir.mkdir()
    order_file = orders_dir / "01-den-912.md"
    orig_body = (
        "ORDERS v2\n"
        "Card: DEN-912\n"
        "Family: DEN\n"
        "Repository: COPUR/daily-ev-news-agent\n"
        "CapabilityTier: medium\n"
        "TaskId: task-den-912\n"
        "Scope: next approved increment\n"
    )
    order_file.write_text(orig_body, encoding="utf-8")
    orig_sha = hashlib.sha256(order_file.read_bytes()).hexdigest()
    approvals_path = tmp_path / "approvals.json"
    approvals_path.write_text(json.dumps({"DEN-912": {"order_sha256": orig_sha}}), encoding="utf-8")

    monkeypatch.setenv("CHIEF_FEED_ORDERS_DIR", str(orders_dir))
    monkeypatch.setenv("CHIEF_FEED_APPROVALS_PATH", str(approvals_path))
    monkeypatch.setenv("CHIEF_FEED_HOLD_DIR", str(hold_dir))

    nxt = asyncio.run(CF.chief_feed_next_approved_order("DEN", [], []))
    assert nxt is not None and nxt["card_key"] == "DEN-912"
    assert nxt.get("debt_ids") == [d1["debt_id"], d2["debt_id"]]

    dispatched_text = pathlib.Path(nxt["order_path"]).read_text(encoding="utf-8")
    assert "Debt to clear:" in dispatched_text
    assert d1["debt_id"] in dispatched_text and d2["debt_id"] in dispatched_text
    debt_section = dispatched_text.split("Debt to clear:", 1)[1]
    assert len("Debt to clear:" + debt_section.strip()) <= 1500
    # Original approved order remains untouched so its SHA stays valid
    assert hashlib.sha256(order_file.read_bytes()).hexdigest() == orig_sha

    routed = nxt.get("routing_decision")
    assert isinstance(routed, dict)
    assert routed["debt_escalation"] is True
    assert routed["tier_uplift"] >= 1
    assert routed["tier"] in ("T3", "T4")
    assert routed["thinking_mode"] == "on" and int(routed["thinking_budget"]) > 0
    assert routed["effort"] != "low"
    assert routed["concrete_model"]

    # Enqueue payload forwards routing_decision and debt_ids to ChiefWorkflow
    enq_payload = CF._build_enqueue_payload(nxt)
    assert enq_payload.get("debt_ids") == [d1["debt_id"], d2["debt_id"]]
    assert enq_payload.get("routing_decision", {}).get("tier") == routed["tier"]


def test_r3_4_gate_b_activity_uses_configured_pg_debt_store_and_real_gh_app_merger_fails_closed(tmp_path, monkeypatch):
    import json
    import subprocess
    from orchestrator import debt_escalation as DE
    from orchestrator import gate_b_prod as GBP

    cfg_path = _write_vm_chief_config(tmp_path / "vm-orchestrator.yaml", pg_container="vm-live-postgres")
    monkeypatch.setenv("CHIEF_CONFIG", str(cfg_path))
    monkeypatch.setenv("GATE_B_DECISION_STORE_PATH", str(tmp_path / "decisions.json"))
    monkeypatch.setenv("GATE_B_LEDGER_PATH", str(tmp_path / "ledger.jsonl"))
    monkeypatch.setenv("GATE_B_GH_APP_BIN", "/opt/agent-host/bin/gh-app")
    GBP._GATE_B_HOOKS.clear()

    psql_calls: list[tuple[list[str], str]] = []
    gh_calls: list[list[str]] = []

    def _fake_subproc_ok(cmd, **kw):
        if "psql" in cmd:
            psql_calls.append((list(cmd), kw.get("input") or ""))
            return subprocess.CompletedProcess(cmd, 0, stdout="DEBT-DEN-12345678\n", stderr="")
        gh_calls.append(list(cmd))
        if "graphql" in cmd:
            head = next(arg.split("=", 1)[1] for arg in cmd if arg.startswith("head="))
            data = {"data": {"repository": {
                "pullRequest": {
                    "headRefOid": head, "baseRefName": "main", "mergeable": "MERGEABLE",
                    "baseRef": {
                        "branchProtectionRule": None, "refUpdateRule": None,
                        "rules": {"pageInfo": {"hasNextPage": False}, "nodes": []},
                        "comparison": {"behindBy": 0},
                    },
                },
                "object": {"oid": head, "statusCheckRollup": None},
            }}}
            return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps(data), stderr="")
        if "view" in cmd:
            return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps({"headRefOid": "sha501"}), stderr="")
        if "merge" in cmd:
            return subprocess.CompletedProcess(cmd, 0, stdout="merged sha501", stderr="")
        return subprocess.CompletedProcess(cmd, 0, stdout="[]", stderr="")

    monkeypatch.setattr(subprocess, "run", _fake_subproc_ok)

    pr_nonsec = {
        "repo": "COPUR/daily-ev-news-agent",
        "repo_language": "typescript",
        "pr_number": 501,
        "head_sha": "sha501",
        "card_key": "DEN-501",
        "owning_chief": "DEN",
        "author": "chief-den",
        "ci_status": "green",
        "audit": {"marker": False, "sha": "", "verdict": "", "auditor": "", "coverage_ok": False, "integrity_ok": False},
        "coverage_bundle_pct": 82.0,
        "coverage_modules": {"m": 80.0},
        "manifest_intact": True,
        "gherkin_ok": True,
        "java_25_ok": True,
        "dep_adoption_ok": True,
        "open_blockers": 0,
        "mergeable": True,
    }
    pr_green = {
        **pr_nonsec,
        "pr_number": 503,
        "head_sha": "sha501",
        "card_key": "DEN-503",
        "audit": {"marker": True, "sha": "sha501", "verdict": "PASS", "auditor": "independent-auditor", "coverage_ok": True, "integrity_ok": True},
        "coverage_bundle_pct": 91.0,
        "coverage_modules": {"m": 91.0},
    }
    out = GBP.gate_b_production_sweep_activity({"paused": False, "prs": [pr_nonsec, pr_green]})
    assert out["mode"] == "production"
    by_n = {r["pr_number"]: r for r in out["results"]}
    assert by_n[501]["status"] == "merged"
    assert len(by_n[501]["debt_recorded"]) >= 1
    assert by_n[503]["status"] == "merged"
    assert any("vm-live-postgres" in cmd and "insert into" in sql.lower() for cmd, sql in psql_calls), f"expected Postgres DEBT insert on vm-live-postgres, got {psql_calls}"
    assert any("/opt/agent-host/bin/gh-app" in cmd and "merge" in cmd and "--match-head-commit" in cmd for cmd in gh_calls), f"expected real GitHub App merge call, got {gh_calls}"

    # Scheduled tick with no explicit 'prs' lists live open PRs from configured repos via GitHub App
    out_sched = GBP.gate_b_production_sweep_activity({"paused": False})
    assert out_sched["mode"] == "production" and out_sched["results"] == []
    assert any("/opt/agent-host/bin/gh-app" in cmd and "list" in cmd for cmd in gh_calls)

    # Fail closed when GitHub App merge fails transiently: must raise and NEVER record merged in store or ledger
    def _fake_subproc_merge_fails(cmd, **kw):
        if "psql" in cmd:
            return subprocess.CompletedProcess(cmd, 0, stdout="DEBT-DEN-12345678\n", stderr="")
        if "graphql" in cmd:
            head = next(arg.split("=", 1)[1] for arg in cmd if arg.startswith("head="))
            data = {"data": {"repository": {
                "pullRequest": {
                    "headRefOid": head, "baseRefName": "main", "mergeable": "MERGEABLE",
                    "baseRef": {
                        "branchProtectionRule": None, "refUpdateRule": None,
                        "rules": {"pageInfo": {"hasNextPage": False}, "nodes": []},
                        "comparison": {"behindBy": 0},
                    },
                },
                "object": {"oid": head, "statusCheckRollup": None},
            }}}
            return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps(data), stderr="")
        if "view" in cmd:
            return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps({"headRefOid": "sha502"}), stderr="")
        if "merge" in cmd:
            return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="HTTP 500 Internal Server Error")
        return subprocess.CompletedProcess(cmd, 0, stdout="[]", stderr="")

    monkeypatch.setattr(subprocess, "run", _fake_subproc_merge_fails)
    pr_fail = {
        **pr_green,
        "pr_number": 502,
        "head_sha": "sha502",
        "card_key": "DEN-502",
        "audit": {**pr_green["audit"], "sha": "sha502"},
    }
    with pytest.raises(RuntimeError, match="gh_squash_merge failed"):
        GBP.gate_b_production_sweep_activity({"paused": False, "prs": [pr_fail]})
    store_after = GBP.GateBDecisionStore(tmp_path / "decisions.json")
    assert store_after.get("COPUR/daily-ev-news-agent", 502, "sha502") is None
    ledger_after = GBP.GateBProductionLedger(tmp_path / "ledger.jsonl").read_all()
    assert not any(r.get("pr_number") == 502 and r.get("status") == "merged" for r in ledger_after)


def test_r3_5_chief_workflow_recovery_uses_card_tier_or_routing_decision_and_refuses_without_band(tmp_path, monkeypatch):
    from temporalio import activity as _act
    from orchestrator import debt_escalation as DE
    from orchestrator import workflows as WF

    monkeypatch.setattr(WF.workflow, "upsert_search_attributes", lambda *a, **kw: None)

    # Direct escalate_tier_activity with no band, capability_tier, or routing_decision must refuse (never invent S2)
    with pytest.raises(ValueError, match="band"):
        DE.escalate_tier_activity({"card_key": "PLT-950", "family": "PLT", "role": "implementer"})

    calls_by_card: dict[str, list[dict]] = {"PLT-951": [], "PLT-952": [], "PLT-953": []}

    @_act.defn(name="dispatch_vm_chief_order")
    def _flaky_dispatch(cfg, family, order_path, card_key="", attempt_key="", conversation_id=None, task_id="", capability_tier="") -> dict:
        vcfg = (cfg or {}).get("vm_dispatch") or {}
        routed = vcfg.get("routing_decision")
        calls_by_card.setdefault(card_key, []).append({"attempt_key": attempt_key, "capability_tier": capability_tier, "routing_decision": routed})
        if len(calls_by_card[card_key]) == 1:
            raise RuntimeError("transient dispatch failure")
        return {"status": "ok", "card_key": card_key, "attempt_key": attempt_key, "routing_decision": routed}

    async def _run():
        async with await WorkflowEnvironment.start_time_skipping() as env:
            ex = concurrent.futures.ThreadPoolExecutor(max_workers=4)
            async with Worker(
                env.client,
                task_queue="plt275-r3-band",
                workflows=[WF.ChiefWorkflow, DE.FailureRecoveryWorkflow, DE.DebtEscalationChildWorkflow],
                activities=[_flaky_dispatch, DE.escalate_tier_activity, DE.redraft_bad_input_activity],
                activity_executor=ex,
            ):
                handle = await env.client.start_workflow(
                    WF.ChiefWorkflow.run,
                    {"chief": "PLT", "wip": 1, "vm_dispatch_cfg": {"vm_dispatch": {"enabled": True}}},
                    id="chief-PLT-r3-band",
                    task_queue="plt275-r3-band",
                )
                # 1. Card with NO band, NO capability_tier, NO routing_decision -> must REFUSE (no S2 default, no re-dispatch)
                await handle.signal(
                    WF.ChiefWorkflow.enqueue,
                    {"card_key": "PLT-951", "order_path": "orders/plt-951.md", "attempt_key": "PLT-951:1"},
                )
                # 2. Card with capability_tier="high" (no band) -> resolves S3 and escalates to T4
                await handle.signal(
                    WF.ChiefWorkflow.enqueue,
                    {"card_key": "PLT-952", "order_path": "orders/plt-952.md", "attempt_key": "PLT-952:1", "capability_tier": "high"},
                )
                # 3. Card with routing_decision band="S3" (no explicit band/capability_tier) -> resolves S3 and escalates to T4
                await handle.signal(
                    WF.ChiefWorkflow.enqueue,
                    {
                        "card_key": "PLT-953",
                        "order_path": "orders/plt-953.md",
                        "attempt_key": "PLT-953:1",
                        "routing_decision": {"band": "S3", "tier": "T3"},
                    },
                )

                board: dict = {}
                for _ in range(400):  # routing ledger step adds activity round-trips before each dispatch
                    board = await handle.query(WF.ChiefWorkflow.board)
                    if board.get("done", 0) >= 2 and board.get("running", 0) == 0 and not board.get("queued"):
                        break
                    await asyncio.sleep(0.05)

                assert len(calls_by_card["PLT-951"]) == 1, f"unscored card must NOT re-dispatch with invented S2: {calls_by_card['PLT-951']}"
                assert len(calls_by_card["PLT-952"]) == 2
                assert calls_by_card["PLT-952"][1]["routing_decision"]["band"] == "S3"
                assert calls_by_card["PLT-952"][1]["routing_decision"]["tier"] == "T4"
                assert len(calls_by_card["PLT-953"]) == 2
                assert calls_by_card["PLT-953"][1]["routing_decision"]["band"] == "S3"
                assert calls_by_card["PLT-953"][1]["routing_decision"]["tier"] == "T4"
                assert board["done"] == 2
                recs_by_card = {r["card_key"]: r for r in (board.get("recoveries") or [])}
                assert recs_by_card["PLT-951"]["action"] == "refused_missing_band"
                assert recs_by_card["PLT-952"]["action"] == "escalated_tier"
                assert recs_by_card["PLT-953"]["action"] == "escalated_tier"
                await handle.cancel()

    asyncio.run(_run())


def test_r4_1_e2e_escalated_routing_decision_t4_claude_opus_reaches_agy_model_winning_over_capability_tier_high(tmp_path, monkeypatch):
    import hashlib
    import json
    import subprocess
    from orchestrator import chief_feed as CF
    from orchestrator import debt_escalation as DE
    from orchestrator import model_routing as MR
    from orchestrator import vm_dispatch as VMD
    from orchestrator import workflows as WF

    monkeypatch.setattr(CF.workflow, "upsert_search_attributes", lambda *a, **kw: None)
    monkeypatch.setattr(WF.workflow, "upsert_search_attributes", lambda *a, **kw: None)

    var_dir = tmp_path / "release-var"
    cfg_path = _write_vm_chief_config(tmp_path / "vm-file.yaml", store="file", var_dir=str(var_dir))
    monkeypatch.setenv("CHIEF_CONFIG", str(cfg_path))
    CF.clear_chief_feed_runtime_hooks()

    debt_store = DE.open_debt_store()
    d1 = debt_store.record_debt(
        family="PLT",
        repo="COPUR/chief-orchestrator",
        card_key="PLT-961",
        gate="gate_b",
        finding="carry-forward test gap",
        severity="major",
        src_ref="PR#960",
    )

    orders_dir = tmp_path / "orders"
    orders_dir.mkdir()
    hold_dir = tmp_path / "locks"
    hold_dir.mkdir()
    order_file = orders_dir / "01-plt-961.md"
    order_file.write_text(
        "ORDERS v2\n"
        "Card: PLT-961\n"
        "Family: PLT\n"
        "Repository: COPUR/chief-orchestrator\n"
        "CapabilityTier: high\n"
        "Effort: high\n"
        "TaskId: task-plt-961\n"
        "Scope: escalated T4 live path test\n",
        encoding="utf-8",
    )
    sha1 = hashlib.sha256(order_file.read_bytes()).hexdigest()
    approvals_path = tmp_path / "approvals.json"
    approvals_path.write_text(json.dumps({"PLT-961": {"order_sha256": sha1}}), encoding="utf-8")

    monkeypatch.setenv("CHIEF_FEED_ORDERS_DIR", str(orders_dir))
    monkeypatch.setenv("CHIEF_FEED_APPROVALS_PATH", str(approvals_path))
    monkeypatch.setenv("CHIEF_FEED_HOLD_DIR", str(hold_dir))

    captured_runs: list[dict] = []
    result_dir = tmp_path / "agy-results"
    result_dir.mkdir()

    def _fake_runner(cmd: list[str], *, timeout: int, env: dict[str, str] | None = None):
        idx = len(captured_runs) + 1
        res_file = result_dir / f"res-{idx}.json"
        res_file.write_text(
            json.dumps(
                {
                    "family": cmd[1],
                    "order": cmd[2],
                    "exit_code": 0,
                    "conversation_id": f"conv-{idx}",
                    "status": "ok",
                    "result": {"ok": True},
                }
            ),
            encoding="utf-8",
        )
        captured_runs.append({"cmd": list(cmd), "env": dict(env or {})})
        return subprocess.CompletedProcess(cmd, 0, stdout=str(res_file) + "\n", stderr="")

    monkeypatch.setattr(VMD, "_default_runner", _fake_runner)

    vm_cfg = {
        "vm_dispatch": {
            "enabled": True,
            "script_path": "/opt/agent-host/bin/agy_dispatch.sh",
            "families": ["PLT"],
            "timeout_s": 60,
            "hold_dir": str(hold_dir),
            "state_file": str(tmp_path / "vmd-idem.json"),
            "kaneo_secret_file": "",
            "kaneo_base_url": "http://127.0.0.1:5173",
            "released_cards": [],
        },
        "locks": {"enabled": False},
    }

    # Build a memo-serialized T4 decision (as stored in Temporal memo/search attrs) paired with capability_tier="high"
    t4_full = MR.compute_routing_decision(
        card_key="PLT-962",
        family="PLT",
        role="implementer",
        band="S3",
        debt_ids=[d1["debt_id"]],
    )
    assert t4_full["tier"] == "T4" and t4_full["concrete_model"] == "gemini-4-neon-xhigh"
    t4_memo = MR.build_routing_memo(t4_full)

    order_file_2 = orders_dir / "02-plt-962.md"
    order_file_2.write_text("ORDERS v2\nCard: PLT-962\nFamily: PLT\nCapabilityTier: high\n", encoding="utf-8")

    async def _run():
        async with await WorkflowEnvironment.start_time_skipping() as env:
            async def _connect():
                return env.client

            monkeypatch.setattr(CF._client_mod, "connect", _connect)
            ex = concurrent.futures.ThreadPoolExecutor(max_workers=4)
            async with Worker(
                env.client,
                task_queue="plt275-r4-e2e",
                workflows=[WF.ChiefWorkflow, CF.ChiefFeedWorkflow, CF.BaMvpIterationWorkflow, DE.FailureRecoveryWorkflow, DE.DebtEscalationChildWorkflow],
                activities=[
                    CF.chief_feed_inspect_board,
                    CF.chief_feed_next_approved_order,
                    CF.chief_feed_enqueue_order,
                    CF.ba_mvp_iteration_generate,
                    VMD.dispatch_vm_chief_order,
                    DE.escalate_tier_activity,
                    DE.redraft_bad_input_activity,
                ],
                activity_executor=ex,
            ):
                chief_handle = await env.client.start_workflow(
                    WF.ChiefWorkflow.run,
                    {"chief": "PLT", "wip": 1, "vm_dispatch_cfg": vm_cfg},
                    id="chief-PLT",
                    task_queue="plt275-r4-e2e",
                )
                # 1. Full feed -> enqueue signal -> ChiefWorkflow -> real vm_dispatch path
                feed_res = await env.client.execute_workflow(
                    CF.ChiefFeedWorkflow.run,
                    {"family": "PLT", "paused": False},
                    id="/plt/orchestrator/chief-feed/v01/PLT-r4",
                    task_queue="plt275-r4-e2e",
                )
                assert feed_res["branch"] == "dispatch" and feed_res["next_card"] == "PLT-961"

                for _ in range(60):
                    board = await chief_handle.query(WF.ChiefWorkflow.board)
                    if board.get("done", 0) >= 1 and board.get("running", 0) == 0:
                        break
                    await asyncio.sleep(0.05)

                assert len(captured_runs) == 1
                assert captured_runs[0]["env"]["AGY_MODEL"] == "gemini-4-neon-xhigh"
                assert captured_runs[0]["env"]["AGY_EFFORT"] == "xhigh"
                assert captured_runs[0]["env"]["AGY_THINKING_MODE"] == "on"
                assert d1["debt_id"] in pathlib.Path(captured_runs[0]["cmd"][2]).read_text(encoding="utf-8")

                # 2. Direct enqueue with memo-form T4 routing_decision + capability_tier="high" must also win -> gemini-4-neon-xhigh
                await chief_handle.signal(
                    WF.ChiefWorkflow.enqueue,
                    {
                        "card_key": "PLT-962",
                        "order_path": str(order_file_2),
                        "attempt_key": "PLT-962:memo-1",
                        "capability_tier": "high",
                        "routing_decision": t4_memo,
                    },
                )
                for _ in range(60):
                    board = await chief_handle.query(WF.ChiefWorkflow.board)
                    if board.get("done", 0) >= 2 and board.get("running", 0) == 0:
                        break
                    await asyncio.sleep(0.05)

                assert len(captured_runs) == 2, f"expected memo routing_decision dispatch to succeed, board={board}"
                assert board.get("recoveries") == [], f"direct T4 routing_decision must succeed on attempt 1 without failing into recovery: {board}"
                assert captured_runs[1]["env"]["AGY_MODEL"] == "gemini-4-neon-xhigh"
                assert captured_runs[1]["env"]["AGY_EFFORT"] == "xhigh"
                await chief_handle.cancel()

    asyncio.run(_run())

    # 3. intake.bridge.bridge_card_to_chief must also preserve routing_decision + capability_tier on enqueue
    from orchestrator.intake import bridge as IB

    bridged: list[tuple] = []
    app_file = tmp_path / "bridge-approvals.json"
    sha2 = hashlib.sha256(order_file_2.read_bytes()).hexdigest()
    app_file.write_text(json.dumps({"PLT-962": {"order_sha256": sha2, "approved_by": "engineering-lead"}}), encoding="utf-8")
    app_file.chmod(0o444)
    b_res = IB.bridge_card_to_chief(
        card={
            "card_key": "PLT-962",
            "task_id": "t-962",
            "project": "PLT",
            "description": (
                "## Use-case mapping\n"
                "- UseCaseId: UC-PLT-145\n"
                "- FeatureSetId: PLT-FS-96\n"
                "- FeatureId: PLT-F195\n"
                "- Gherkin: tests/acceptance/features/plt/208_nonblocking_gates_debt_escalation.feature\n"
                "- WorkflowIdPattern: /plt/gate-b-merge/orchestrator/v01/{activity}\n"
            ),
            "capability_tier": "high",
            "routing_decision": t4_full,
        },
        order_path=order_file_2,
        approvals_file=app_file,
        dedupe_file=tmp_path / "bridge-dedupe.json",
        families={"PLT": {"chief_workflow_id": "chief-PLT", "queue": "chief-plt"}},
        signaller=lambda wf, sig, payload, q: bridged.append((wf, sig, payload, q)),
    )
    assert b_res["action"] == "enqueued" and len(bridged) == 1
    assert bridged[0][2].get("routing_decision", {}).get("concrete_model") == "gemini-4-neon-xhigh"


def test_r4_2_non_den_worker_resolves_live_vm_postgres_container_and_fails_closed_when_absent_no_jsonl_fallback(tmp_path, monkeypatch):
    import hashlib
    import json
    import subprocess
    import yaml
    from orchestrator import chief_feed as CF
    from orchestrator import config as CFG
    from orchestrator import debt_escalation as DE

    # Replicate live VM config shape: base has agent-squads-postgres-1, only den profile sets ah-postgres
    doc = yaml.safe_load((ROOT / "config/orchestrator.yaml").read_text(encoding="utf-8"))
    doc["release"]["store"] = "pg"
    doc["release"]["pg_container"] = "agent-squads-postgres-1"
    doc["profile_by_queue"] = {"chief-den": "den"}
    doc["profiles"] = {
        "live": {"kaneo": {"writes_enabled": True}},
        "den": {"release": {"pg_container": "ah-postgres"}, "kaneo": {"writes_enabled": True}},
    }
    vm_cfg_path = tmp_path / "orchestrator.vm.yaml"
    vm_cfg_path.write_text(yaml.safe_dump(doc, sort_keys=False), encoding="utf-8")

    monkeypatch.setenv("CHIEF_CONFIG", str(vm_cfg_path))
    monkeypatch.setenv("CHIEF_QUEUE", "chief-plt")
    monkeypatch.delenv("CHIEF_PG_CONTAINER", raising=False)
    monkeypatch.delenv("CHIEF_PROFILE", raising=False)
    CF.clear_chief_feed_runtime_hooks()

    loaded = CFG.load()
    assert loaded["release"]["pg_container"] == "ah-postgres"

    store = DE.open_debt_store()
    assert isinstance(store, DE.PgDebtStore)
    assert store.container == "ah-postgres"

    # When configured Postgres container is absent, fail closed with clear error (never silently fall back to JSONL)
    def _absent_container(cmd, **kw):
        return subprocess.CompletedProcess(
            cmd, 1, stdout="", stderr="Error response from daemon: No such container: ah-postgres"
        )

    monkeypatch.setattr(subprocess, "run", _absent_container)
    with pytest.raises(RuntimeError, match=r"ah-postgres.*absent|absent.*ah-postgres"):
        store.record_debt(
            family="PLT",
            repo="COPUR/chief-orchestrator",
            card_key="PLT-970",
            gate="gate_b",
            finding="missing check",
            severity="major",
            src_ref="PR#970",
        )

    orders_dir = tmp_path / "orders"
    orders_dir.mkdir()
    hold_dir = tmp_path / "locks"
    hold_dir.mkdir()
    order_file = orders_dir / "01-plt-971.md"
    order_file.write_text("ORDERS v2\nCard: PLT-971\nFamily: PLT\nCapabilityTier: medium\n", encoding="utf-8")
    sha = hashlib.sha256(order_file.read_bytes()).hexdigest()
    approvals_path = tmp_path / "approvals.json"
    approvals_path.write_text(json.dumps({"PLT-971": {"order_sha256": sha}}), encoding="utf-8")
    monkeypatch.setenv("CHIEF_FEED_ORDERS_DIR", str(orders_dir))
    monkeypatch.setenv("CHIEF_FEED_APPROVALS_PATH", str(approvals_path))
    monkeypatch.setenv("CHIEF_FEED_HOLD_DIR", str(hold_dir))

    with pytest.raises(RuntimeError, match="ah-postgres"):
        asyncio.run(CF.chief_feed_next_approved_order("PLT", [], []))


def test_r4_3_debt_routing_refuses_without_scored_band_in_approved_order_and_ba_generation(tmp_path, monkeypatch):
    import yaml
    from orchestrator import chief_feed as CF
    from orchestrator import debt_escalation as DE
    from orchestrator import model_routing as MR

    debt_store = DE.DebtLedgerStore(tmp_path / "debt.jsonl")
    d1 = debt_store.record_debt(
        family="DEN",
        repo="COPUR/daily-ev-news-agent",
        card_key="DEN-981",
        gate="gate_b",
        finding="missing test",
        severity="major",
        src_ref="PR#980",
    )

    from orchestrator import debt_scope as DS
    monkeypatch.setattr(DS, "known_links", lambda: {
        ("copur/daily-ev-news-agent", 980): {"DEN-981", "DEN-982", "DEN-983"}
    })

    # 1. Approved order with open debt and NO band/capability_tier/routing_decision must REFUSE (no S2 default)
    order_file = tmp_path / "unscored-den-981.md"
    order_file.write_text("ORDERS v2\nCard: DEN-981\nFamily: DEN\nRepository: COPUR/daily-ev-news-agent\n", encoding="utf-8")
    unscored_order = {
        "card_key": "DEN-981",
        "repo": "COPUR/daily-ev-news-agent",
        "order_path": str(order_file),
        "attempt_key": "DEN-981:abc",
    }
    with pytest.raises(MR.MissingRoutingDecisionError, match="band"):
        CF.attach_open_debt_to_approved_order("DEN", unscored_order, debt_store=debt_store)

    # 2. BA generation with unscored increment (no band/capability_tier/routing_decision) + open debt must REFUSE (no S2/S3 invention)
    refs_unscored = tmp_path / "ba-refs-unscored.yaml"
    refs_unscored.write_text(
        yaml.safe_dump(
            {
                "version": 1,
                "families": {
                    "DEN": {
                        "repo": "COPUR/daily-ev-news-agent",
                        "kaneo_project": "DEN",
                        "feature_dir": "features/den",
                        "increments": [
                            {
                                "slug": "unscored_inc",
                                "title": "Unscored increment",
                                "use_case_id": "UC-NEWS-02",
                                "feature_set_id": "DEN-FS-02",
                                "feature_id": "DEN-F02",
                                "story_points": 3,
                            }
                        ],
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    den_repo = tmp_path / "den-repo"
    (den_repo / "docs").mkdir(parents=True)
    (den_repo / "docs/README.md").write_text("UC-NEWS-02\n", encoding="utf-8")
    intake_dir = tmp_path / "intake"
    intake_dir.mkdir()
    approvals_path = tmp_path / "approvals.json"
    approvals_path.write_text("{}", encoding="utf-8")

    with pytest.raises(MR.MissingRoutingDecisionError, match="band"):
        CF.generate_ba_mvp_iteration(
            family="DEN",
            ba_refs_path=refs_unscored,
            intake_dir=intake_dir,
            approvals_path=approvals_path,
            family_repo_root=den_repo,
            kaneo_creator=lambda **kw: {"card_key": "DEN-982", "task_id": "t-den-982"},
            require_kaneo=True,
            debt_store=debt_store,
        )

    # 3. BA generation WITH scored band S3 + open debt uses S3 and escalates to T4 gemini-4-neon-xhigh
    refs_scored = tmp_path / "ba-refs-scored.yaml"
    refs_scored.write_text(
        yaml.safe_dump(
            {
                "version": 1,
                "families": {
                    "DEN": {
                        "repo": "COPUR/daily-ev-news-agent",
                        "kaneo_project": "DEN",
                        "feature_dir": "features/den",
                        "increments": [
                            {
                                "slug": "scored_inc",
                                "title": "Scored S3 increment",
                                "use_case_id": "UC-NEWS-02",
                                "feature_set_id": "DEN-FS-02",
                                "feature_id": "DEN-F02",
                                "band": "S3",
                                "story_points": 5,
                            }
                        ],
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    res_ok = CF.generate_ba_mvp_iteration(
        family="DEN",
        ba_refs_path=refs_scored,
        intake_dir=intake_dir,
        approvals_path=approvals_path,
        family_repo_root=den_repo,
        kaneo_creator=lambda **kw: {"card_key": "DEN-983", "task_id": "t-den-983"},
        require_kaneo=True,
        debt_store=debt_store,
    )
    assert res_ok["status"] == "submitted_to_gate_a"
    assert res_ok["routing_decision"]["band"] == "S3"
    assert res_ok["routing_decision"]["tier"] == "T4"
    assert res_ok["routing_decision"]["concrete_model"] == "gemini-4-neon-xhigh"
    assert d1["debt_id"] in pathlib.Path(res_ok["order_path"]).read_text(encoding="utf-8")
