"""TDD unit + Temporal time-skipping tests for PLT-164 / UC-PLT-60 / PLT-FS-11 / PLT-F93."""
from __future__ import annotations

import asyncio
import concurrent.futures
import pathlib
from unittest.mock import AsyncMock, MagicMock

import pytest

from orchestrator import telegram_digest as TD

ROOT = pathlib.Path(__file__).resolve().parents[2]


def test_scenario1_schedule_dubai_timezone_and_paused_default():
    client = MagicMock()
    client.create_schedule = AsyncMock(return_value=None)
    res = asyncio.run(TD.ensure_telegram_digest_schedule(client))
    assert res == "created"
    sid, sched = client.create_schedule.call_args[0]
    assert sid == "telegram-daily-digest"
    assert sched.spec.cron_expressions == ["0 9,14,22 * * *"]
    assert sched.spec.time_zone_name == "Asia/Dubai"
    assert sched.state.paused is True


def test_scenario3_and_6_model_command_and_4096_split():
    cmd = TD.build_digest_command("prompt")
    assert "--model" in cmd and "gemini-3.5-flash-lite" in cmd
    assert "--effort" in cmd and "low" in cmd

    long_text = "Yönetici Özeti: Kısa özet.\n\n" + ("Detay satırı. " * 400)
    chunks = TD.split_telegram_message(long_text, limit=4096)
    assert len(chunks) >= 2
    assert all(len(c) <= 4096 for c in chunks)
    assert chunks[0].startswith("Yönetici Özeti:")


def test_scenarios_2_4_5_7_8_digest_masking_quiet_idempotency_and_failure(tmp_path):
    store = TD.DigestWatermarkStore(tmp_path / "digest-state.json")
    tg_msgs, kaneo_recs, llm_prompts = [], [], []
    secret = "ghp_1234567890abcdefghijklmnopqrstuvwxyz"

    # Scenario 2 & 4: active window with secret -> masked everywhere
    r1 = TD.run_telegram_digest(
        slot_key="2026-12-25T09:00+04:00",
        new_watermark="2026-12-25T09:00+04:00",
        activity={"merged_prs": [f"PR #48 token={secret}"], "opened_prs": ["PR #49"], "blockers": []},
        store=store,
        summarizer=lambda prompt: (llm_prompts.append(prompt) or f"Yönetici Özeti: PR #48 birleşti ({prompt[:30]})."),
        telegram_sender=lambda chunk: tg_msgs.append(chunk),
        kaneo_recorder=lambda rec: kaneo_recs.append(rec),
    )
    assert r1["status"] == "delivered"
    assert secret not in llm_prompts[0]
    assert secret not in tg_msgs[0]
    assert secret not in str(kaneo_recs[0])
    assert store.watermark() == "2026-12-25T09:00+04:00"

    # Scenario 7: idempotent replay on same slot
    r2 = TD.run_telegram_digest(
        slot_key="2026-12-25T09:00+04:00",
        new_watermark="2026-12-25T09:00+04:00",
        activity={"merged_prs": ["PR #48"]},
        store=store,
        summarizer=lambda p: "should not run",
        telegram_sender=lambda c: tg_msgs.append(c),
        kaneo_recorder=lambda rec: kaneo_recs.append(rec),
    )
    assert r2["status"] == "idempotent_replay"
    assert len(tg_msgs) == 1 and len(kaneo_recs) == 1

    # Scenario 5: quiet window -> concise Turkish no-activity summary
    r_quiet = TD.run_telegram_digest(
        slot_key="2026-12-25T14:00+04:00",
        new_watermark="2026-12-25T14:00+04:00",
        activity={},
        store=store,
        telegram_sender=lambda c: tg_msgs.append(c),
        kaneo_recorder=lambda rec: kaneo_recs.append(rec),
    )
    assert r_quiet["status"] == "delivered"
    assert "Yönetici Özeti:" in tg_msgs[-1]
    assert store.watermark() == "2026-12-25T14:00+04:00"

    # Scenario 3b: model_unavailable fails closed without advancing watermark
    r_unavail = TD.run_telegram_digest(
        slot_key="2026-12-25T22:00+04:00",
        new_watermark="2026-12-25T22:00+04:00",
        activity={"opened_prs": ["PR #50"]},
        store=store,
        summarizer=lambda p: (_ for _ in ()).throw(TD.ModelUnavailableError("gemini-3.5-flash-lite rejected")),
        telegram_sender=lambda c: tg_msgs.append(c),
        kaneo_recorder=lambda rec: kaneo_recs.append(rec),
    )
    assert r_unavail["status"] == "model_unavailable"
    assert store.watermark() == "2026-12-25T14:00+04:00"

    # Scenario 8: Telegram delivery failure -> watermark NOT advanced, Kaneo NOT marked delivered
    kaneo_before = len(kaneo_recs)
    r_fail = TD.run_telegram_digest(
        slot_key="2026-12-25T22:00+04:00",
        new_watermark="2026-12-25T22:00+04:00",
        activity={"opened_prs": ["PR #50"]},
        store=store,
        summarizer=lambda p: "Yönetici Özeti: PR #50 açıldı.",
        telegram_sender=lambda c: (_ for _ in ()).throw(RuntimeError("telegram down")),
        kaneo_recorder=lambda rec: kaneo_recs.append(rec),
    )
    assert r_fail["status"] == "delivery_failed"
    assert store.watermark() == "2026-12-25T14:00+04:00"
    assert len(kaneo_recs) == kaneo_before


def test_scenario9_temporal_workflow_time_skipping():
    from temporalio.testing import WorkflowEnvironment
    from temporalio.worker import Worker

    async def go():
        async with await WorkflowEnvironment.start_time_skipping() as env:
            ex = concurrent.futures.ThreadPoolExecutor(max_workers=2)
            async with Worker(
                env.client,
                task_queue="chief-plt",
                workflows=[TD.TelegramDigestWorkflow],
                activities=[TD.run_telegram_digest_activity],
                activity_executor=ex,
            ):
                res = await env.client.execute_workflow(
                    TD.TelegramDigestWorkflow.run,
                    {"slot_key": "2026-12-25T09:00+04:00", "new_watermark": "2026-12-25T09:00+04:00", "activity": {}},
                    id="telegram-digest-test-1",
                    task_queue="chief-plt",
                )
                assert res["status"] == "delivered"
            ex.shutdown(wait=False)

    asyncio.run(go())


def test_scenario10_portability_no_mac_dependencies():
    text = (ROOT / "src" / "orchestrator" / "telegram_digest.py").read_text(encoding="utf-8")
    for forbidden in ("limactl", "/Users/", "keychain"):
        assert forbidden not in text
