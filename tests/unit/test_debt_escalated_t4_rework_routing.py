"""RED-first TDD unit & Temporal journey tests for PLT-278: Debt-escalated T4 rework routing with Gemini neon xhigh verification."""

from __future__ import annotations

import asyncio
import concurrent.futures
import hashlib
import json
import pathlib
import subprocess

import pytest
from gherkin.parser import Parser
from gherkin.token_scanner import TokenScanner
from temporalio.testing import WorkflowEnvironment
from temporalio.worker import Worker

ROOT = pathlib.Path(__file__).resolve().parents[2]
FEATURE = ROOT / "tests/acceptance/features/plt/debt_escalated_t4_rework_routing.feature"


def test_feature_debt_escalated_t4_rework_routing_parses_all_six_scenarios_with_plt_278_traceability():
    raw = FEATURE.read_text(encoding="utf-8")
    doc = Parser().parse(TokenScanner(raw))
    feat = doc["feature"]
    tags = {t["name"] for t in (feat.get("tags") or [])}
    for req_tag in ("@PLT-278", "@UC-PLT-139", "@PLT-FS-90", "@PLT-F189", "@mvp-v2.0", "@regression"):
        assert req_tag in tags, f"missing required feature tag {req_tag}"
    assert "@PLT-280" not in raw and '"PLT-280"' not in raw
    assert "valid domain request" not in raw.lower()
    assert "docs/architecture/README.md" not in raw
    scenarios = [ch["scenario"] for ch in feat["children"] if ch.get("scenario")]
    assert len(scenarios) == 6


def test_t4_debt_section_strictly_capped_at_1500_chars_with_many_ids_and_replaces_existing_block_idempotently():
    from orchestrator import debt_escalation as DE

    # 150 open debt records (mirrors live PLT backlog where raw ID list exceeds 2700 chars)
    many_debts = [
        {
            "debt_id": f"DEBT-PLT-{i:08X}",
            "family": "PLT",
            "repo": "COPUR/chief-orchestrator",
            "gate": "gate_b",
            "severity": "major",
            "src_ref": f"PR#{100 + i}",
            "finding": f"gate_b:coverage_below_85 on module_{i}",
        }
        for i in range(150)
    ]
    section = DE.format_debt_to_clear_section(many_debts, max_chars=1500)
    assert section.startswith("Debt to clear:")
    assert len(section) <= 1500, f"Debt to clear section exceeded 1500 chars: len={len(section)}"
    assert "DEBT-PLT-00000000" in section
    assert "more)" in section

    # Idempotent replacement: re-attaching debt to an order that already has a Debt to clear block
    # must replace it cleanly (never appending a duplicate second Debt to clear section).
    base_order = (
        "ORDERS v2\n"
        "Card: PLT-278\n"
        "Family: PLT\n"
        "Band: S3\n"
        "Scope: Debt-escalated T4 rework routing\n"
    )
    once = DE.attach_debt_to_order(base_order, many_debts[:3], max_chars=1500)
    twice = DE.attach_debt_to_order(once, many_debts[:5], max_chars=1500)
    assert twice.count("Debt to clear:") == 1, f"duplicate Debt to clear sections:\n{twice}"
    assert "DEBT-PLT-00000004" in twice
    debt_part = twice.split("Debt to clear:", 1)[1]
    assert len("Debt to clear:" + debt_part.strip()) <= 1500


def test_verify_t4_gemini_xhigh_routing_passes_valid_and_rejects_or_quarantines_non_compliant():
    from orchestrator import model_routing as MR

    valid_t4 = MR.compute_routing_decision(
        card_key="PLT-278",
        family="PLT",
        role="implementer",
        band="S3",
        debt_ids=["DEBT-PLT-0466A6D4"],
    )
    assert valid_t4["tier"] == "T4"
    assert valid_t4["concrete_model"] == "gemini-4-neon-xhigh"
    assert valid_t4["effort"] == "xhigh"

    v_ok = MR.verify_t4_gemini_xhigh_routing(valid_t4)
    assert v_ok["verified"] is True
    assert v_ok["quarantined"] is False
    assert v_ok["concrete_model"] == "gemini-4-neon-xhigh"
    assert v_ok["effort"] == "xhigh"

    # Non-Gemini concrete model fails closed; attempt 1 < max_retries=2 -> rework (not quarantined yet)
    bad_model = {**valid_t4, "concrete_model": "claude-opus-5-5-high"}
    v_bad1 = MR.verify_t4_gemini_xhigh_routing(bad_model, attempt=1, max_retries=2)
    assert v_bad1["verified"] is False
    assert v_bad1["quarantined"] is False
    assert "gemini-4-neon-xhigh" in v_bad1["reason"]

    # Repeated failure at attempt >= max_retries -> quarantined fail-closed
    v_bad2 = MR.verify_t4_gemini_xhigh_routing(bad_model, attempt=2, max_retries=2)
    assert v_bad2["verified"] is False
    assert v_bad2["quarantined"] is True

    # Mismatched effort or disabled thinking fails closed
    bad_eff = {**valid_t4, "effort": "high"}
    assert MR.verify_t4_gemini_xhigh_routing(bad_eff)["verified"] is False
    bad_think = {**valid_t4, "thinking_mode": "off", "thinking_budget": 0}
    assert MR.verify_t4_gemini_xhigh_routing(bad_think)["verified"] is False


def test_intake_bridge_validate_effort_accepts_xhigh_and_rejects_unset_or_invalid():
    from orchestrator.intake import bridge as IB

    assert IB.validate_effort("xhigh") == "xhigh"
    assert IB.validate_effort("XHIGH") == "xhigh"
    with pytest.raises(ValueError, match="effort is required"):
        IB.validate_effort(None)
    with pytest.raises(ValueError, match="effort is required"):
        IB.validate_effort("")
    with pytest.raises(ValueError, match="invalid agy effort"):
        IB.validate_effort("ultra")


def test_durable_feed_ledger_records_skipped_unscored_legacy_order_idempotently_across_ticks(tmp_path, monkeypatch):
    from orchestrator import chief_feed as CF
    from orchestrator import debt_escalation as DE

    orders_dir = tmp_path / "orders"
    orders_dir.mkdir()
    hold_dir = tmp_path / "locks"
    hold_dir.mkdir()
    ledger_path = hold_dir / "chief-feed-ledger.json"

    legacy_file = orders_dir / "01-plt-187-legacy.md"
    legacy_file.write_text(
        "ORDERS v2\nCard: PLT-187\nFamily: PLT\nRepository: COPUR/chief-orchestrator\nScope: unscored legacy\n",
        encoding="utf-8",
    )
    scored_file = orders_dir / "02-plt-278-scored.md"
    scored_file.write_text(
        "ORDERS v2\n"
        "Card: PLT-278\n"
        "Family: PLT\n"
        "Repository: COPUR/chief-orchestrator\n"
        "Band: S3\n"
        "TaskId: task-plt-278\n"
        "Scope: Debt-escalated T4 rework routing\n\n"
        "Debt to clear: DEBT-PLT-OLD1\n",
        encoding="utf-8",
    )
    sha_leg = hashlib.sha256(legacy_file.read_bytes()).hexdigest()
    sha_sc = hashlib.sha256(scored_file.read_bytes()).hexdigest()
    approvals_path = tmp_path / "approvals.json"
    approvals_path.write_text(
        json.dumps(
            {
                "PLT-187": {"order_sha256": sha_leg},
                "PLT-278": {"order_sha256": sha_sc},
            }
        ),
        encoding="utf-8",
    )

    debt_store = DE.DebtLedgerStore(tmp_path / "debt.jsonl")
    d1 = debt_store.record_debt(
        family="PLT",
        repo="COPUR/chief-orchestrator",
        card_key="PLT-278",
        gate="gate_b",
        finding="gate_b:coverage_below_85",
        severity="major",
        src_ref="PR#178",
    )
    from orchestrator import debt_scope
    monkeypatch.setattr(debt_scope, "known_links", lambda: {
        ("copur/chief-orchestrator", 178): {"PLT-187", "PLT-278"}
    })
    CF.clear_chief_feed_runtime_hooks()
    CF.set_chief_feed_runtime_hooks(debt_store=debt_store)
    monkeypatch.setenv("CHIEF_FEED_ORDERS_DIR", str(orders_dir))
    monkeypatch.setenv("CHIEF_FEED_APPROVALS_PATH", str(approvals_path))
    monkeypatch.setenv("CHIEF_FEED_HOLD_DIR", str(hold_dir))
    monkeypatch.setenv("CHIEF_FEED_LEDGER_PATH", str(ledger_path))

    try:
        # Tick 1: skips unscored PLT-187 fail-closed (persisting skip in ledger) and picks scored PLT-278 unblocked
        nxt = asyncio.run(CF.chief_feed_next_approved_order("PLT", [], []))
        assert nxt is not None and nxt["card_key"] == "PLT-278"
        assert nxt["routing_decision"]["tier"] == "T4"
        assert nxt["routing_decision"]["concrete_model"] == "gemini-4-neon-xhigh"
        assert nxt["routing_decision"]["effort"] == "xhigh"
        assert nxt["t4_verification"]["verified"] is True

        dispatched_txt = pathlib.Path(nxt["order_path"]).read_text(encoding="utf-8")
        assert dispatched_txt.count("Debt to clear:") == 1
        assert d1["debt_id"] in dispatched_txt

        # Verify durable ledger recorded PLT-187 skip once
        ledger1 = CF.DurableFeedLedger(ledger_path)
        skipped_map = ledger1.skipped_unscored_cards()
        leg_att = f"PLT-187:{sha_leg[:12]}"
        assert leg_att in skipped_map
        assert skipped_map[leg_att]["reason"] == "missing_scored_band"
        assert ledger1.record_skipped_unscored(card_key="PLT-187", attempt_key=leg_att, reason="missing_scored_band") is False

        # Mark PLT-278 dispatched; Tick 2 over remaining unscored PLT-187 returns None with 0 duplicate skip entries
        ledger1.record(card_key="PLT-278", attempt_key=nxt["attempt_key"])
        nxt2 = asyncio.run(CF.chief_feed_next_approved_order("PLT", [], []))
        assert nxt2 is None
        ledger2 = CF.DurableFeedLedger(ledger_path)
        assert list(ledger2.skipped_unscored_cards().keys()) == [leg_att]
    finally:
        CF.clear_chief_feed_runtime_hooks()


def test_e2e_plt_278_debt_escalated_t4_gemini_xhigh_dispatch_and_non_debt_boundary_journey(tmp_path, monkeypatch):
    from orchestrator import chief_feed as CF
    from orchestrator import debt_escalation as DE
    from orchestrator import model_routing as MR
    from orchestrator import vm_dispatch as VMD
    from orchestrator import workflows as WF

    monkeypatch.setattr(CF.workflow, "upsert_search_attributes", lambda *a, **kw: None)
    monkeypatch.setattr(WF.workflow, "upsert_search_attributes", lambda *a, **kw: None)

    # 1. Non-debt boundary: S3 work item with 0 open Gate B debt stays at T3 gemini-4-neon-high / high
    econ_ledger = MR.AgentEconomicsLedger(tmp_path / "econ.jsonl")
    no_debt_dec = MR.compute_routing_decision(
        card_key="PLT-278",
        family="PLT",
        role="implementer",
        band="S3",
        debt_ids=[],
        ledger=econ_ledger,
    )
    assert no_debt_dec["tier"] == "T3"
    assert no_debt_dec["concrete_model"] == "gemini-4-neon-high"
    assert no_debt_dec["effort"] == "high"
    assert no_debt_dec["debt_escalation"] is False

    # 2. Happy path: S3 work item carrying open Gate B debt + pre-existing Debt to clear section
    #    flows through ChiefFeedWorkflow -> ChiefWorkflow -> real vm_dispatch -> AGY_MODEL=gemini-4-neon-xhigh
    orders_dir = tmp_path / "orders"
    orders_dir.mkdir()
    hold_dir = tmp_path / "locks"
    hold_dir.mkdir()
    order_file = orders_dir / "ba-mvp-plt-plt_278.md"
    order_file.write_text(
        "ORDERS v2\n"
        "Card: PLT-278\n"
        "Family: PLT\n"
        "Repository: COPUR/chief-orchestrator\n"
        "Band: S3\n"
        "CapabilityTier: xhigh\n"
        "Effort: xhigh\n"
        "TaskId: task-plt-278\n"
        "Scope: Debt-escalated T4 rework routing\n\n"
        "Debt to clear: DEBT-PLT-STALE001\n",
        encoding="utf-8",
    )
    sha = hashlib.sha256(order_file.read_bytes()).hexdigest()
    approvals_path = tmp_path / "approvals.json"
    approvals_path.write_text(json.dumps({"PLT-278": {"order_sha256": sha}}), encoding="utf-8")

    debt_store = DE.DebtLedgerStore(tmp_path / "debt.jsonl")
    d1 = debt_store.record_debt(
        family="PLT",
        repo="COPUR/chief-orchestrator",
        card_key="PLT-278",
        gate="gate_b",
        finding="gate_b:independent_audit_missing",
        severity="major",
        src_ref="PR#178",
    )
    CF.clear_chief_feed_runtime_hooks()
    CF.set_chief_feed_runtime_hooks(debt_store=debt_store)
    monkeypatch.setenv("CHIEF_FEED_ORDERS_DIR", str(orders_dir))
    monkeypatch.setenv("CHIEF_FEED_APPROVALS_PATH", str(approvals_path))
    monkeypatch.setenv("CHIEF_FEED_HOLD_DIR", str(hold_dir))
    monkeypatch.setenv("CHIEF_FEED_LEDGER_PATH", str(hold_dir / "ledger.json"))
    monkeypatch.setenv("AGENT_ECONOMICS_LEDGER_PATH", str(tmp_path / "econ-live.jsonl"))

    captured: list[dict] = []
    result_dir = tmp_path / "agy-results"
    result_dir.mkdir()

    def _fake_runner(cmd: list[str], *, timeout: int, env: dict[str, str] | None = None):
        res_file = result_dir / f"res-{len(captured) + 1}.json"
        res_file.write_text(
            json.dumps(
                {
                    "family": cmd[1],
                    "order": cmd[2],
                    "exit_code": 0,
                    "conversation_id": "conv-plt-278",
                    "status": "ok",
                    "result": {"ok": True},
                }
            ),
            encoding="utf-8",
        )
        captured.append({"cmd": list(cmd), "env": dict(env or {})})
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

    try:
        async def _run():
            async with await WorkflowEnvironment.start_time_skipping() as env:
                async def _connect():
                    return env.client

                monkeypatch.setattr(CF._client_mod, "connect", _connect)
                ex = concurrent.futures.ThreadPoolExecutor(max_workers=4)
                async with Worker(
                    env.client,
                    task_queue="plt-278-e2e",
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
                        task_queue="plt-278-e2e",
                    )
                    feed_res = await env.client.execute_workflow(
                        CF.ChiefFeedWorkflow.run,
                        {"family": "PLT", "paused": False},
                        id="/plt/orchestrator/chief-feed/v01/PLT-278",
                        task_queue="plt-278-e2e",
                    )
                    assert feed_res["branch"] == "dispatch" and feed_res["next_card"] == "PLT-278"

                    board: dict = {}
                    for _ in range(60):
                        board = await chief_handle.query(WF.ChiefWorkflow.board)
                        if board.get("done", 0) >= 1 and board.get("running", 0) == 0:
                            break
                        await asyncio.sleep(0.05)

                    assert len(captured) == 1
                    assert board.get("recoveries") == []
                    assert captured[0]["env"]["AGY_MODEL"] == "gemini-4-neon-xhigh"
                    assert captured[0]["env"]["AGY_EFFORT"] == "xhigh"
                    assert captured[0]["env"]["AGY_THINKING_MODE"] == "on"
                    dispatched_txt = pathlib.Path(captured[0]["cmd"][2]).read_text(encoding="utf-8")
                    assert dispatched_txt.count("Debt to clear:") == 1
                    assert d1["debt_id"] in dispatched_txt
                    assert len("Debt to clear:" + dispatched_txt.split("Debt to clear:", 1)[1].strip()) <= 1500
                    # Routing memo persisted on board vm_dispatches
                    vm_d = board["vm_dispatches"][0]["routing_decision"]
                    assert vm_d["tier"] == "T4" and vm_d["concrete_model"] == "gemini-4-neon-xhigh" and vm_d["debt_escalation"] is True
                    await chief_handle.cancel()

        asyncio.run(_run())
    finally:
        CF.clear_chief_feed_runtime_hooks()
