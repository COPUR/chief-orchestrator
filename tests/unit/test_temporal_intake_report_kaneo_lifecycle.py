"""RED-first TDD tests for PLT-276: Temporal-native owner intake, truthful status report, and Kaneo lifecycle."""

from __future__ import annotations

import asyncio
import concurrent.futures
import importlib.util
import pathlib
import sys

import pytest
from gherkin.parser import Parser
from gherkin.token_scanner import TokenScanner
from temporalio.testing import WorkflowEnvironment
from temporalio.worker import Worker

ROOT = pathlib.Path(__file__).resolve().parents[2]
FEATURE = ROOT / "tests/acceptance/features/plt/209_temporal_intake_truthful_report_kaneo_lifecycle.feature"


def _load_module(name: str, rel_path: str):
    p = ROOT / rel_path
    spec = importlib.util.spec_from_file_location(name, p)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


def test_feature_209_parses_all_six_scenarios():
    doc = Parser().parse(TokenScanner(FEATURE.read_text(encoding="utf-8")))
    scenarios = [ch["scenario"] for ch in doc["feature"]["children"] if ch.get("scenario")]
    assert len(scenarios) == 6


def test_part_a_owner_plain_text_signal_with_start_reply_classify_anonymize_keep_llm_and_systemd(tmp_path, monkeypatch):
    from orchestrator import temporal_intake_lifecycle as TIL

    # 1. Systemd unit has docker.service ordering + restart backoff
    unit_txt = (ROOT / "deploy/vm/telegram_bridge/telegram-bridge.service").read_text(encoding="utf-8")
    assert "docker.service" in unit_txt
    assert "RestartSteps=" in unit_txt or "RestartMaxDelaySec=" in unit_txt

    # 2. Telegram bridge plain owner text -> signal-with-start + immediate "Alındı, #<id>" + /llm preserved
    bridge = _load_module("tb_plt276", "deploy/vm/telegram_bridge/telegram_bridge.py")
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "fake-token")
    monkeypatch.setenv("TELEGRAM_ALLOWED_CHAT_ID", "4242")
    monkeypatch.setenv("BRIDGE_STATE_DIR", str(tmp_path / "state"))

    sent_msgs: list[str] = []

    class _FakeTG:
        def send(self, text: str) -> None:
            sent_msgs.append(text)

        def send_llm(self, text: str) -> None:
            sent_msgs.append(f"LLM:{text}")

        def call(self, *a, **kw):
            return {"ok": True}

    submitted: list[tuple[str, str, str]] = []
    llm_cmds: list[tuple[str, str]] = []

    class _FakeLLM:
        def handle_command(self, cid: str, txt: str) -> None:
            llm_cmds.append((cid, txt))

    bridge.handle_update(
        _FakeTG(),
        {"update_id": 77, "message": {"message_id": 77, "chat": {"id": 4242}, "text": "DEN news scraper dedup bug fix"}},
        llm_controller=_FakeLLM(),
        intake_submitter=lambda mid, txt, cid: submitted.append((mid, txt, cid)),
    )
    assert submitted == [("77", "DEN news scraper dedup bug fix", "4242")]
    assert any("Alındı, #77" in m for m in sent_msgs)
    # No local intake message file created
    assert not list((tmp_path / "state").rglob("*intake*"))

    # /llm still routes to llm_controller
    bridge.handle_update(
        _FakeTG(),
        {"update_id": 78, "message": {"message_id": 78, "chat": {"id": 4242}, "text": "/llm hello"}},
        llm_controller=_FakeLLM(),
        intake_submitter=lambda mid, txt, cid: submitted.append((mid, txt, cid)),
    )
    assert llm_cmds == [("4242", "/llm hello")]

    # 3. Temporal OwnerMessageIntakeWorkflow (signal-with-start, history only, local classify, anon Kaneo card, reply)
    created_cards: list[dict] = []
    replies: list[str] = []
    TIL.set_plt276_runtime_hooks(
        kaneo_creator=lambda **kw: (created_cards.append(kw) or {"card_key": "DEN-501", "task_id": "t-501"}),
        reply_sender=lambda cid, txt: replies.append(txt),
    )
    try:
        async def _run():
            async with await WorkflowEnvironment.start_time_skipping() as env:
                ex = concurrent.futures.ThreadPoolExecutor(max_workers=2)
                async with Worker(
                    env.client,
                    task_queue="plt276-intake",
                    workflows=[TIL.OwnerMessageIntakeWorkflow],
                    activities=[TIL.classify_and_route_owner_message],
                    activity_executor=ex,
                ):
                    synth_name = "A" + "li " + "C" + "opur"
                    synth_city = "I" + "stanbul"
                    synth_path = "/opt/" + "private/secret"
                    handle = await TIL.signal_with_start_owner_intake(
                        env.client,
                        msg_id="77",
                        text=f"DEN daily ev news bug for {synth_name} in {synth_city} {synth_path}",
                        chat_id="4242",
                        task_queue="plt276-intake",
                    )
                    res = await handle.result()
                    state = await handle.query(TIL.OwnerMessageIntakeWorkflow.intake_state)
                    assert res["family"] == "DEN" and res["card_key"] == "DEN-501"
                    assert state["status"] == "routed"
                    assert created_cards and synth_name.lower() not in created_cards[0]["description"].lower()
                    assert synth_path not in created_cards[0]["description"]
                    assert replies and "DEN-501" in replies[0]

        asyncio.run(_run())
    finally:
        TIL.clear_plt276_runtime_hooks()


def test_part_b_truthful_status_report_schedule_child_wf_config_mode_and_sorunlar_never_yok_when_tripped(tmp_path):
    from orchestrator import temporal_intake_lifecycle as TIL

    rep_mod = _load_module("status_report_plt276", "deploy/vm/status_report/report.py")

    # Schedule ensure idempotent (15m, SKIP, agentops)
    created_scheds: list[str] = []

    class _FakeClient:
        async def create_schedule(self, sid: str, sched: object):
            if sid in created_scheds:
                raise RuntimeError("already exists")
            created_scheds.append(sid)

    s1 = asyncio.run(TIL.ensure_truthful_report_schedule(_FakeClient()))
    s2 = asyncio.run(TIL.ensure_truthful_report_schedule(_FakeClient()))
    assert s1["schedule_id"] == "truthful-status-report-15m" and s2["already_exists"] is True

    # Tripped Sorunlar: idle > 30m, 0 merges 6h, stale in-progress > 24h, failing WF -> NEVER "Sorunlar: yok"
    snapshot_bad = {
        "config_merge_mode": "production",
        "merges_6h": 0,
        "stale_in_progress_24h": 2,
        "failing_workflows": 1,
        "families": [
            {
                "family": "DEN",
                "model": "role-tier-3-strong",
                "effort": "high",
                "thinking": "on:8192",
                "tier": "T3",
                "prs_open": 1,
                "prs_merged": 0,
                "done": 4,
                "idle": True,
                "idle_minutes": 45,
                "debt_count": 2,
                "debt_max_age_h": 30,
                "gate_a_fails": 1,
                "gate_b_fails": 2,
            }
        ],
    }
    txt_bad = rep_mod.render_truthful_status_report(snapshot_bad)
    assert "mod=production" in txt_bad
    assert "role-tier-3-strong" in txt_bad and "high" in txt_bad and "on:8192" in txt_bad and "T3" in txt_bad
    assert "Sorunlar: yok" not in txt_bad
    assert "boşta>30dk" in txt_bad and "6s birleştirme yok" in txt_bad
    assert "24s+ takılı in-progress" in txt_bad and "başarısız workflow" in txt_bad

    # Healthy snapshot -> "Sorunlar: yok"
    snapshot_ok = {
        "config_merge_mode": "paused",
        "merges_6h": 3,
        "stale_in_progress_24h": 0,
        "failing_workflows": 0,
        "families": [
            {
                "family": "PLT",
                "model": "role-tier-2-balanced",
                "effort": "medium",
                "thinking": "on:4096",
                "tier": "T2",
                "prs_open": 0,
                "prs_merged": 3,
                "done": 8,
                "idle": False,
                "idle_minutes": 5,
                "debt_count": 0,
                "debt_max_age_h": 0,
                "gate_a_fails": 0,
                "gate_b_fails": 0,
            }
        ],
    }
    txt_ok = rep_mod.render_truthful_status_report(snapshot_ok)
    assert "mod=paused" in txt_ok and "Sorunlar: yok" in txt_ok

    # Parent + Child Temporal workflow execution
    TIL.set_plt276_runtime_hooks(report_collector=lambda: snapshot_bad)
    try:
        async def _run():
            async with await WorkflowEnvironment.start_time_skipping() as env:
                ex = concurrent.futures.ThreadPoolExecutor(max_workers=2)
                async with Worker(
                    env.client,
                    task_queue="plt276-report",
                    workflows=[TIL.TruthfulStatusReportWorkflow, TIL.TruthfulStatusReportChildWorkflow],
                    activities=[TIL.collect_and_render_truthful_report],
                    activity_executor=ex,
                ):
                    out = await env.client.execute_workflow(
                        TIL.TruthfulStatusReportWorkflow.run,
                        {"window": "15m"},
                        id="/plt/orchestrator/truthful-status-report/v01/test",
                        task_queue="plt276-report",
                    )
                    assert "Sorunlar: yok" not in out["report"]
                    assert out["problems_count"] == 4

        asyncio.run(_run())
    finally:
        TIL.clear_plt276_runtime_hooks()


def test_part_c_kaneo_lifecycle_transitions_stale_sweep_escalated_debt_and_archive_dupes_no_delete(tmp_path):
    from orchestrator import temporal_intake_lifecycle as TIL

    # Schedule ensure idempotent
    scheds: list[str] = []

    class _FakeClient:
        async def create_schedule(self, sid: str, sched: object):
            scheds.append(sid)

    sres = asyncio.run(TIL.ensure_kaneo_lifecycle_schedule(_FakeClient()))
    assert sres["schedule_id"] == "kaneo-lifecycle-sweep"

    # 1. Event-driven transitions: dispatch -> in-progress, pr_opened -> in-review, pr_merged -> done
    moves: list[tuple[str, str]] = []
    comments: list[tuple[str, str]] = []
    archived: list[str] = []
    deleted: list[str] = []
    debts: list[dict] = []

    for ev, expected in (("dispatch", "in-progress"), ("pr_opened", "in-review"), ("pr_merged", "done")):
        st = TIL.apply_kaneo_lifecycle_transition(
            card_key="PLT-276",
            event=ev,
            mover=lambda ck, status: moves.append((ck, status)),
            commenter=lambda ck, body: comments.append((ck, body)),
        )
        assert st["new_status"] == expected
    assert moves == [("PLT-276", "in-progress"), ("PLT-276", "in-review"), ("PLT-276", "done")]

    # 2. Sweep child workflow: merged stale -> done; orphan > 24h -> to-do + comment + debt + higher tier + thinking (no default); dupes -> archive (0 delete)
    cards = [
        {"card_key": "DEN-10", "title": "Fix scraper", "status": "in-progress", "age_hours": 30, "pr_merged": True, "merge_sha": "abc123", "active_workflow": False, "current_tier": "T2"},
        {"card_key": "MSF-20", "title": "Murabaha gate", "status": "in-progress", "age_hours": 28, "pr_merged": False, "active_workflow": False, "current_tier": "T2"},
        {"card_key": "OPF-30", "title": "Consent check", "status": "to-do", "age_hours": 40, "created_order": 1},
        {"card_key": "OPF-31", "title": "Consent check", "status": "to-do", "age_hours": 5, "created_order": 2},
    ]

    TIL.set_plt276_runtime_hooks(
        kaneo_cards_lister=lambda: cards,
        kaneo_mover=lambda ck, st: moves.append((ck, st)),
        kaneo_commenter=lambda ck, body: comments.append((ck, body)),
        kaneo_archiver=lambda ck: archived.append(ck),
        debt_recorder=lambda rec: debts.append(rec),
    )
    try:
        async def _run():
            async with await WorkflowEnvironment.start_time_skipping() as env:
                ex = concurrent.futures.ThreadPoolExecutor(max_workers=2)
                async with Worker(
                    env.client,
                    task_queue="plt276-kaneo",
                    workflows=[TIL.KaneoLifecycleWorkflow, TIL.KaneoLifecycleSweepChildWorkflow],
                    activities=[TIL.sweep_kaneo_lifecycle_activity],
                    activity_executor=ex,
                ):
                    out = await env.client.execute_workflow(
                        TIL.KaneoLifecycleWorkflow.run,
                        {"stale_hours": 24},
                        id="/plt/orchestrator/kaneo-lifecycle/v01/test",
                        task_queue="plt276-kaneo",
                    )
                    assert out["moved_done"] == ["DEN-10"]
                    assert out["returned_todo"] == ["MSF-20"]
                    assert out["archived_dupes"] == ["OPF-31"]
                    assert out["deleted"] == 0

        asyncio.run(_run())
    finally:
        TIL.clear_plt276_runtime_hooks()

    assert deleted == []
    assert archived == ["OPF-31"]
    assert len(debts) == 1
    assert debts[0]["card_key"] == "MSF-20"
    assert debts[0]["escalated_tier"] == "T3"
    assert debts[0]["thinking_mode"] == "on" and int(debts[0]["thinking_budget"]) > 0
    assert debts[0]["effort"] == "high"
    # Fail closed on missing/unknown current_tier (zero silent default effort)
    with pytest.raises(ValueError):
        TIL.compute_escalated_debt_routing(card_key="MSF-21", current_tier="")


def test_plt_742_rebase_preserves_main_routing_debt_and_parses_feature():
    from orchestrator import agent_economics_ledger as AEL
    from orchestrator import config as cfg_mod
    from orchestrator import debt_reconcile as DRC
    from orchestrator import missing_tier_recovery as MTR
    from orchestrator import temporal_intake_lifecycle as TIL
    from orchestrator import worker as W

    feat = ROOT / "features" / "temporal_intake_report_kaneo_lifecycle.feature"
    assert feat.is_file()
    txt = feat.read_text(encoding="utf-8")
    for tag in ("@PLT-742", "@UC-PLT-742", "@PLT-FS-742", "@PLT-F-742"):
        assert tag in txt
    scenarios = [ln.strip() for ln in txt.splitlines() if ln.strip().startswith("Scenario:")]
    assert scenarios == [
        "Scenario: Clean rebase onto current main",
        "Scenario: All tests and coverage pass",
        "Scenario: No duplicate PR created",
    ]

    # Recent main routing/debt/Temporal fixes and PLT-276 registrations both stay intact
    assert hasattr(cfg_mod, "agent_economics_pg_env")
    assert hasattr(cfg_mod, "plt276_env")
    for act in (
        AEL.routing_record_dispatch,
        AEL.routing_record_refusal_debt,
        MTR.rescore_unrouted_card_activity,
        MTR.reconcile_missing_tier_refusals_activity,
        DRC.debt_reconcile_activity,
        TIL.classify_and_route_owner_message,
        TIL.collect_and_render_truthful_report,
        TIL.sweep_kaneo_lifecycle_activity,
    ):
        assert act in W.ACTS
    for wf in (
        DRC.DebtReconcileWorkflow,
        TIL.OwnerMessageIntakeWorkflow,
        TIL.TruthfulStatusReportWorkflow,
        TIL.KaneoLifecycleWorkflow,
    ):
        assert wf in W.WORKFLOWS

