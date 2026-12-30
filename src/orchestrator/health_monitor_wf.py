"""Temporal Schedule and workflow for independent VM health monitoring."""
from __future__ import annotations

import asyncio
import os
from datetime import timedelta
from pathlib import Path
from typing import Any

from temporalio import activity, workflow
from temporalio.client import (
    Schedule, ScheduleActionStartWorkflow, ScheduleIntervalSpec,
    ScheduleOverlapPolicy, SchedulePolicy, ScheduleSpec, ScheduleState,
)
from temporalio.common import RetryPolicy


def runtime_settings() -> dict[str, Any]:
    from . import config
    from . import health_monitor as hm

    cfg = hm.defaults()
    c = config.load()
    cfg["temporal_target"] = c["temporal"]["target"]
    cfg["temporal_namespace"] = c["temporal"]["namespace"]
    vm = c.get("vm_dispatch") or {}
    if vm.get("state_file"):
        p = Path(os.path.expanduser(str(vm["state_file"])))
        if not p.is_absolute():
            p = Path(cfg["runtime"]) / p
        cfg["vm_dispatch_state"] = str(p)
    local = config.health_monitor_settings()
    cfg.update(local)
    return cfg


@activity.defn(name="vm_health_monitor_activity")
async def vm_health_monitor_activity(payload: dict[str, Any]) -> dict[str, Any]:
    from . import health_monitor as hm

    cfg = runtime_settings()
    payload = payload or {}
    phase = payload.get("test")
    if phase:
        return await asyncio.to_thread(hm.run_test, cfg, str(phase))
    return await asyncio.to_thread(hm.execute, cfg, "full", bool(payload.get("dry_run", False)))


@workflow.defn(name="VmHealthMonitorWorkflow")
class VmHealthMonitorWorkflow:
    @workflow.run
    async def run(self, payload: dict[str, Any]) -> dict[str, Any]:
        # Delivery failures are retained in monitoring state; avoid immediate duplicate runs.
        return await workflow.execute_activity(
            "vm_health_monitor_activity",
            payload or {},
            start_to_close_timeout=timedelta(minutes=15),
            schedule_to_close_timeout=timedelta(minutes=20),
            retry_policy=RetryPolicy(maximum_attempts=1),
        )


async def ensure_health_monitor_schedule(client: Any) -> dict[str, Any]:
    from .health_monitor import SCHEDULE_ID

    sched = Schedule(
        action=ScheduleActionStartWorkflow(
            VmHealthMonitorWorkflow.run, {},
            id="/plt/orchestrator/vm-health-monitor/v01",
            task_queue="chief-plt",
        ),
        spec=ScheduleSpec(intervals=[ScheduleIntervalSpec(every=timedelta(hours=2))]),
        policy=SchedulePolicy(overlap=ScheduleOverlapPolicy.SKIP),
        state=ScheduleState(paused=False),
    )
    try:
        await client.create_schedule(SCHEDULE_ID, sched)
        return {"schedule_id": SCHEDULE_ID, "already_exists": False}
    except Exception as exc:
        if type(exc).__name__ == "ScheduleAlreadyRunningError" or "already exists" in str(exc).lower() \
                or "already running" in str(exc).lower():
            return {"schedule_id": SCHEDULE_ID, "already_exists": True}
        raise


async def startup(client: Any, c: dict) -> None:
    import logging
    import sys

    if sys.platform != "linux" or c.get("profile") != "live":
        return
    if str((c.get("worker") or {}).get("queue") or "") != "chief-plt":
        return
    try:
        await ensure_health_monitor_schedule(client)
    except Exception as exc:
        logging.getLogger("orchestrator.worker").warning(
            "health monitor schedule ensure failed: %s", type(exc).__name__)
