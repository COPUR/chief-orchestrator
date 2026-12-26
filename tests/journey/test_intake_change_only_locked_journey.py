"""Locked journey tests for PLT-226 (UC-PLT-111 / PLT-FS-62 / PLT-F161).

Committed first (RED on unmodified main ec3881a), chmod 444, never edited, skipped, or weakened.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
import importlib
import inspect
from typing import Any

import pytest
from temporalio import activity
from temporalio.testing import WorkflowEnvironment
from temporalio.worker import Worker

from orchestrator import workflows as W


def _load_mod() -> Any:
    try:
        return importlib.import_module("orchestrator.intake_change_only")
    except ModuleNotFoundError as exc:
        pytest.fail(f"Expected orchestrator.intake_change_only module: {exc}")


def test_unchanged_kaneo_items_start_zero_new_executions() -> None:
    mod = _load_mod()
    items = [
        {"item_id": f"PLT-{i}", "state": "to-do", "mapping": f"UC-{i}", "order_rev": "rev-1"}
        for i in range(1, 16)
    ]
    poller = mod.ChangeOnlyIntakePoller()
    first = poller.select_changed_items(items)
    assert len(first) == 15

    second = poller.select_changed_items(items)
    assert second == []
    assert len(poller.fingerprints) == 15


def test_schedule_interval_decoupled_from_bridge_poll_and_only_deltas_spawn() -> None:
    mod = _load_mod()
    cfg = mod.IntakeScheduleConfig(schedule_interval_s=1800, bridge_poll_interval_s=120)
    updated_cfg = cfg.with_schedule_interval(3600)
    assert updated_cfg.schedule_interval_s == 3600
    assert updated_cfg.bridge_poll_interval_s == 120

    base_items = [
        {"item_id": f"PLT-{i}", "state": "to-do", "mapping": f"UC-{i}", "order_rev": "rev-1"}
        for i in range(1, 12)
    ]
    poller = mod.ChangeOnlyIntakePoller()
    assert len(poller.select_changed_items(base_items)) == 11

    next_batch = list(base_items[:10]) + [
        {"item_id": "PLT-11", "state": "to-do", "mapping": "UC-11", "order_rev": "rev-2"},
        {"item_id": "PLT-12", "state": "to-do", "mapping": "UC-12", "order_rev": "rev-1"},
    ]
    changed = poller.select_changed_items(next_batch)
    assert [c["item_id"] for c in changed] == ["PLT-11", "PLT-12"]


def test_execution_budget_alarm_trips_and_blocks_excess_spawns() -> None:
    mod = _load_mod()
    alarms: list[dict[str, Any]] = []
    now = datetime(2026, 12, 26, 9, 0, 0, tzinfo=timezone.utc)
    budget = mod.RollingExecutionBudget(
        max_per_window=50,
        window_seconds=3600,
        alarm_sink=lambda a: alarms.append(a),
    )

    items = [
        {"item_id": f"PLT-{i}", "state": "to-do", "mapping": f"UC-{i}", "order_rev": "rev-1"}
        for i in range(1, 56)
    ]
    allowed, blocked = budget.admit(items, now=now)
    assert len(allowed) == 50
    assert len(blocked) == 5
    assert len(alarms) == 1
    assert alarms[0]["threshold"] == 50
    assert alarms[0]["attempted"] == 55


def test_card_workflow_bounded_no_chief_wait_and_patched_guard() -> None:
    mod = _load_mod()
    src = inspect.getsource(W.CardWorkflow._live_dispatch)
    assert "plt-226-bounded-chief-wait-v1" in src, "CardWorkflow._live_dispatch must guard bounded wait with workflow.patched"

    notices: list[str] = []
    waiter = mod.BoundedNoChiefBackoff(max_wait_s=1800, initial_s=60, multiplier=2.0)
    waits = list(waiter.schedule_delays())
    assert sum(waits) == 1800
    assert waits[0] == 60
    assert waits[1] == 120
    notice = waiter.format_timeout_notice("PLT-999", "PLT")
    notices.append(notice)
    assert "no healthy chief" in notice.lower() and "PLT-999" in notice


def test_intake_change_only_workflow_patched_runs_in_time_skipping_env() -> None:
    mod = _load_mod()

    @activity.defn(name="kaneo_bridge_poll_activity")
    async def stub_poll() -> list[dict[str, Any]]:
        return [{"item_id": "PLT-501", "state": "to-do", "mapping": "UC-501", "order_rev": "rev-1"}]

    @activity.defn(name="execution_budget_alarm_activity")
    async def stub_alarm(payload: dict[str, Any]) -> dict[str, Any]:
        return {"alarmed": True, **payload}

    async def _run() -> dict[str, Any]:
        async with await WorkflowEnvironment.start_time_skipping() as env:
            async with Worker(
                env.client,
                task_queue="plt-226-test",
                workflows=[mod.IntakeChangeOnlyWorkflow],
                activities=[stub_poll, stub_alarm],
            ):
                return await env.client.execute_workflow(
                    mod.IntakeChangeOnlyWorkflow.run,
                    {"max_per_window": 50},
                    id="plt-intake-poll-test",
                    task_queue="plt-226-test",
                )

    out = asyncio.run(_run())
    assert out["spawned"] == ["PLT-501"]
    assert out["alarm_fired"] is False
