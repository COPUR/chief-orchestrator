"""Idempotent bootstrap: paused Schedule for the DEN sweep (no cron loops) + the long-lived ChiefWorkflow."""
import asyncio
from datetime import timedelta
from temporalio.client import (Schedule, ScheduleActionStartWorkflow, ScheduleSpec, ScheduleIntervalSpec, ScheduleState,
                               ScheduleAlreadyRunningError)
from temporalio.service import RPCError
from .client import connect


async def main(schedule_id: str = "den-sweep", start_chief: bool = True):
    c = await connect()
    try:
        await c.create_schedule(schedule_id, Schedule(
            action=ScheduleActionStartWorkflow("SweepWorkflow", {"chief": "DEN"}, id="den-sweep-run", task_queue="chief-den"),
            spec=ScheduleSpec(intervals=[ScheduleIntervalSpec(every=timedelta(minutes=30))]),
            state=ScheduleState(paused=True, note="Phase 0: created paused; the owner unpauses in Phase 1")))
        print(f"schedule {schedule_id} created (paused)")
    except (ScheduleAlreadyRunningError, RPCError) as e:
        print(f"schedule {schedule_id} exists:", type(e).__name__)
    if not start_chief:
        return
    try:
        await c.start_workflow("ChiefWorkflow", {"chief": "DEN", "wip": 2, "queue": []}, id="chief-DEN", task_queue="chief-den")
        print("ChiefWorkflow chief-DEN started (idle, WIP=2)")
    except Exception as e:
        print("chief-DEN:", type(e).__name__)

if __name__ == "__main__":
    asyncio.run(main())
