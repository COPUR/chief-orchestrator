"""TDD unit + Temporal time-skipping workflow tests for PLT-163 / UC-PLT-61 / PLT-FS-12 / PLT-F94."""
from __future__ import annotations

import asyncio
import concurrent.futures
import pathlib
from unittest.mock import AsyncMock, MagicMock

import pytest

from orchestrator import daily_pr_management as DPM

ROOT = pathlib.Path(__file__).resolve().parents[2]


def test_scenario1_and_2_schedule_and_eight_repos():
    assert set(DPM.EIGHT_REPOS.keys()) == {"den", "con", "opf", "msf", "lend", "cbdc", "plt", "chief-orchestrator"}
    assert DPM.EIGHT_REPOS["den"]["repo"] == "COPUR/daily-ev-news-agent"
    assert DPM.EIGHT_REPOS["con"]["repo"] == "COPUR/EV_PnC_Consent_decision"
    assert DPM.EIGHT_REPOS["opf"]["repo"] == "COPUR/OPF_Agentive_Platform_V4"
    assert DPM.EIGHT_REPOS["msf"]["repo"] == "COPUR/MasruFi_Framework"
    assert DPM.EIGHT_REPOS["lend"]["repo"] == "COPUR/enhanced-loan-management"
    assert DPM.EIGHT_REPOS["cbdc"]["repo"] == "COPUR/enterprise-loan-management-system"
    assert DPM.EIGHT_REPOS["plt"]["repo"] == "COPUR/n8n-mcp"
    assert DPM.EIGHT_REPOS["chief-orchestrator"]["repo"] == "COPUR/chief-orchestrator"

    client = MagicMock()
    client.create_schedule = AsyncMock(return_value=None)
    res = asyncio.run(DPM.ensure_daily_pr_schedule(client))
    assert res == "created"
    sid, sched = client.create_schedule.call_args[0]
    assert sid == "daily-cross-repo-pr-management"
    assert sched.state.paused is True
    assert sched.spec.time_zone_name == "Asia/Dubai"


def test_scenario3_and_4_triage_command_model_effort_validation():
    cmd = DPM.build_triage_command("triage prompt")
    assert "--model" in cmd and "gemini-4-carbon-high" in cmd
    assert "--effort" in cmd and "high" in cmd
    with pytest.raises(ValueError):
        DPM.build_triage_command("p", effort="extreme")
    with pytest.raises(ValueError):
        DPM.build_triage_command("p", model="")


def test_scenarios_5_through_12_full_sweep_routing_gateb_idempotency_and_quiet_day(tmp_path):
    store = DPM.DailyPrActionStore(tmp_path / "daily-actions.json")
    routed, answered, closed, handed_off, kaneo_updates, orch_summaries, tg = [], [], [], [], [], [], []
    secret_tok = "ghp_1234567890abcdefghijklmnopqrstuvwxyz"

    prs = [
        # Scenario 5 & 10: red CI / low min-module coverage -> route to owning chief, never Gate B
        {"slug": "con", "repo": "COPUR/EV_PnC_Consent_decision", "pr_number": 10, "head_sha": "s1", "card_key": "CON-10",
         "ci_ok": False, "bundle_cov": 90.0, "min_mod_cov": 84.0, "manifest_ok": True, "mergeable": True},
        # Scenario 6: informational review comment -> masked reply
        {"slug": "opf", "repo": "COPUR/OPF_Agentive_Platform_V4", "pr_number": 20, "head_sha": "s2", "card_key": "OPF-20",
         "ci_ok": True, "bundle_cov": 90.0, "min_mod_cov": 88.0, "manifest_ok": True, "mergeable": True,
         "info_comment": f"status check token={secret_tok}"},
        # Scenario 7: code-change review -> route to owning chief
        {"slug": "msf", "repo": "COPUR/MasruFi_Framework", "pr_number": 30, "head_sha": "s3", "card_key": "MSF-30",
         "ci_ok": True, "bundle_cov": 90.0, "min_mod_cov": 88.0, "manifest_ok": True, "mergeable": True,
         "code_change_requested": True},
        # Scenario 8: duplicate/stale -> close with audit comment, never merge
        {"slug": "lend", "repo": "COPUR/enhanced-loan-management", "pr_number": 40, "head_sha": "s4", "card_key": "ELMS-40",
         "duplicate_or_stale": True, "close_reason": "superseded by PR #41"},
        # Scenario 9: all gates green -> hand off to GateBAutoMergeWorkflow
        {"slug": "chief-orchestrator", "repo": "COPUR/chief-orchestrator", "pr_number": 50, "head_sha": "s5", "card_key": "PLT-163",
         "ci_ok": True, "bundle_cov": 94.6, "min_mod_cov": 85.0, "manifest_ok": True, "mergeable": True},
    ]

    r1 = DPM.run_daily_pr_sweep(
        run_date="2026-12-25",
        prs=prs,
        store=store,
        chief_router=lambda fam, order: routed.append((fam, order)),
        pr_replier=lambda repo, pr, msg: answered.append((repo, pr, msg)),
        pr_closer=lambda repo, pr, msg: closed.append((repo, pr, msg)),
        gate_b_handoff=lambda pr_rec: handed_off.append(pr_rec),
        kaneo_updater=lambda card, msg: kaneo_updates.append((card, msg)),
        orch_summarizer=lambda msg: orch_summaries.append(msg),
        telegram_sender=lambda msg: tg.append(msg),
    )
    assert len(routed) == 2
    assert len(answered) == 1 and secret_tok not in answered[0][2]
    assert len(closed) == 1 and closed[0][1] == 40
    assert len(handed_off) == 1 and handed_off[0]["pr_number"] == 50
    assert len(kaneo_updates) >= 5
    assert len(orch_summaries) == 1
    assert len(tg) == 1 and secret_tok not in tg[0]

    # Scenario 11: idempotent replay on same date + head SHA -> zero new actions, quiet on Telegram!
    r2 = DPM.run_daily_pr_sweep(
        run_date="2026-12-25",
        prs=prs,
        store=store,
        chief_router=lambda fam, order: routed.append((fam, order)),
        pr_replier=lambda repo, pr, msg: answered.append((repo, pr, msg)),
        pr_closer=lambda repo, pr, msg: closed.append((repo, pr, msg)),
        gate_b_handoff=lambda pr_rec: handed_off.append(pr_rec),
        kaneo_updater=lambda card, msg: kaneo_updates.append((card, msg)),
        orch_summarizer=lambda msg: orch_summaries.append(msg),
        telegram_sender=lambda msg: tg.append(msg),
    )
    assert r2["actions_taken"] == 0
    assert len(orch_summaries) == 2  # ORCH summary written even on quiet day
    assert len(tg) == 1  # Telegram stayed quiet when nothing changed!


def test_temporal_workflow_time_skipping():
    from temporalio.testing import WorkflowEnvironment
    from temporalio.worker import Worker

    async def go():
        async with await WorkflowEnvironment.start_time_skipping() as env:
            ex = concurrent.futures.ThreadPoolExecutor(max_workers=2)
            async with Worker(
                env.client,
                task_queue="chief-plt",
                workflows=[DPM.DailyCrossRepoPrManagementWorkflow],
                activities=[DPM.run_daily_pr_sweep_activity],
                activity_executor=ex,
            ):
                res = await env.client.execute_workflow(
                    DPM.DailyCrossRepoPrManagementWorkflow.run,
                    {"run_date": "2026-12-25", "prs": []},
                    id="daily-pr-test-1",
                    task_queue="chief-plt",
                )
                assert res["actions_taken"] == 0
                assert res["repos_configured"] == 8
            ex.shutdown(wait=False)

    asyncio.run(go())


def test_scenario13_portability_no_mac_dependencies():
    text = (ROOT / "src" / "orchestrator" / "daily_pr_management.py").read_text(encoding="utf-8")
    for forbidden in ("limactl", "/Users/", "keychain"):
        assert forbidden not in text
