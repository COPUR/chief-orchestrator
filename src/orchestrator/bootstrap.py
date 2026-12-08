"""Idempotent bootstrap: paused Schedule for the DEN sweep (no cron loops) + the long-lived ChiefWorkflow."""
import asyncio
from datetime import timedelta
from temporalio.client import (Schedule, ScheduleActionStartWorkflow, ScheduleSpec, ScheduleIntervalSpec, ScheduleState,
                               ScheduleAlreadyRunningError)
from temporalio.service import RPCError
from .client import connect


async def main():
    c = await connect()
    try:
        await c.create_schedule("den-sweep", Schedule(
            action=ScheduleActionStartWorkflow("SweepWorkflow", {"chief": "DEN"}, id="den-sweep-run", task_queue="chief-den"),
            spec=ScheduleSpec(intervals=[ScheduleIntervalSpec(every=timedelta(minutes=30))]),
            state=ScheduleState(paused=True, note="Phase 0: created paused; Ali unpauses in Phase 1")))
        print("schedule den-sweep created (paused)")
    except (ScheduleAlreadyRunningError, RPCError) as e:
        print("schedule den-sweep exists:", type(e).__name__)
    try:
        await c.start_workflow("ChiefWorkflow", {"chief": "DEN", "wip": 2, "queue": []}, id="chief-DEN", task_queue="chief-den")
        print("ChiefWorkflow chief-DEN started (idle, WIP=2)")
    except Exception as e:
        print("chief-DEN:", type(e).__name__)

if __name__ == "__main__":
    asyncio.run(main())
