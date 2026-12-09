"""The `cve-rescan` Temporal Schedule: created PAUSED; only an explicit `enable` unpauses it (Ali 9 Dec 2026).
python -m orchestrator.cve_schedule ensure|enable|pause|status [schedule-id]"""
from __future__ import annotations
import asyncio, json, sys
from temporalio.client import (Schedule, ScheduleActionStartWorkflow, ScheduleSpec, ScheduleState, SchedulePolicy,
                               ScheduleOverlapPolicy, ScheduleAlreadyRunningError)
from .client import connect
from .cverescan import load_targets


async def ensure(c, schedule_id: str | None = None) -> str:
    s = load_targets()["schedule"]
    sid = schedule_id or s["id"]
    try:
        await c.create_schedule(sid, Schedule(
            action=ScheduleActionStartWorkflow("CveRescanWorkflow", {}, id=f"{sid}-run", task_queue=s["task_queue"]),
            spec=ScheduleSpec(cron_expressions=[s["cron"]], time_zone_name=s["time_zone"]),
            policy=SchedulePolicy(overlap=ScheduleOverlapPolicy.SKIP),
            state=ScheduleState(paused=True, note="created paused; enable only after the cve-rescan tests pass")))
        return "created"
    except ScheduleAlreadyRunningError:
        return "exists"


async def set_paused(c, paused: bool, schedule_id: str, note: str) -> None:
    h = c.get_schedule_handle(schedule_id)
    await (h.pause(note=note) if paused else h.unpause(note=note))


def _field(ranges, lo, hi) -> str:
    parts = []
    for r in ranges:
        end = r.end if r.end >= r.start else r.start
        parts.append("*" if (r.start, end) == (lo, hi) else str(r.start) if end == r.start else f"{r.start}-{end}")
    return ",".join(parts) or "*"


def cron_of(spec) -> list:
    """Temporal stores cron as structured calendars; render them back to the 5-field cron we configured."""
    if spec.cron_expressions:
        return list(spec.cron_expressions)
    return [" ".join([_field(c.minute, 0, 59), _field(c.hour, 0, 23), _field(c.day_of_month, 1, 31), _field(c.month, 1, 12),
                      _field(c.day_of_week, 0, 6)]) for c in spec.calendars]


async def status(c, schedule_id: str) -> dict:
    d = await c.get_schedule_handle(schedule_id).describe()
    a = d.schedule.action
    return {"id": schedule_id, "paused": d.schedule.state.paused, "note": d.schedule.state.note,
            "cron": cron_of(d.schedule.spec), "time_zone": d.schedule.spec.time_zone_name,
            "task_queue": a.task_queue, "workflow": a.workflow,
            "next": [str(t) for t in d.info.next_action_times[:2]]}


async def main(argv):
    cmd, sid = argv[0], (argv[1] if len(argv) > 1 else load_targets()["schedule"]["id"])
    c = await connect()
    if cmd == "ensure":
        print(await ensure(c, sid))
    elif cmd in ("enable", "pause"):
        await set_paused(c, cmd == "pause", sid, f"{cmd}d by the Engineering Lead via cve_schedule CLI")
    elif cmd == "status":
        print(json.dumps(await status(c, sid), indent=1))
    else:
        raise SystemExit(f"unknown command {cmd}: ensure|enable|pause|status")


if __name__ == "__main__":
    asyncio.run(main(sys.argv[1:]))
