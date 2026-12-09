"""Artifact Steward on Temporal (choreography only). StewardWatch is the always-on loop the persistent chief-orch worker keeps
running (event sources -> handlers, free-space threshold safety net, periodic unknown-artifact inventory). StewardRun is a
one-shot run for the nightly safety-net Schedule and the GUI."""
from __future__ import annotations
import datetime as dt, json, pathlib, time
from temporalio import activity, workflow
from temporalio.common import RetryPolicy

with workflow.unsafe.imports_passed_through():
    from .. import config as C


def check_queue(q):
    """The steward runs only on its own queue. Live chief-* / security-cve / release queues are refused before any Temporal call."""
    from ..config import LIVE_QUEUE_RE
    if not q or LIVE_QUEUE_RE.match(str(q)):
        raise ValueError(f"steward refuses live queue {q!r}")
    return q


def _c():
    """The single config loader (one indirection so tests can point the activities at a fake machine)."""
    return C.cfg()


def _steward():
    from . import core as K
    return K.Steward(_c())


def _summary(rep):
    return {k: rep[k] for k in ("event", "dry_run", "free_gib_before", "free_gib_after", "deleted_bytes", "planned_bytes", "failures", "modules")} | {
        "refused": len(rep["refused"]), "awaiting_approval": len(rep["awaiting_approval"])}


def _state_file():
    return pathlib.Path(_c()["steward"]["var_dir"]) / "state.json"


@activity.defn
def steward_poll(a: dict) -> dict:
    from . import sources as S
    evs, errs = S.poll_all(S.default_sources(_c()))
    return {"events": [e.to_dict() for e in evs], "errors": errs}


@activity.defn
def steward_handle(a: dict) -> dict:
    from . import alerts as AL, core as K
    st = _steward()
    reps = st.handle_many([K.Event.from_dict(e) for e in a["events"]], dry_run=a.get("dry_run", True))
    for r in reps:
        AL.evaluate(st.c, st.audit, rep={**r, "free_gib_after": None})   # failures only; the threshold is judged once per loop
    return {"reports": [_summary(r) for r in reps]}


@activity.defn
def steward_threshold(a: dict) -> dict:
    st, c = _steward(), _c()
    tr = c["lifecycle"]["triggers"]
    f = _state_file(); s = json.loads(f.read_text()) if f.exists() else {}
    free = st.free_gib()
    below = free < tr["threshold_free_gib"]
    cool = time.time() - s.get("last_safety_sweep", 0) >= tr["cooldown_s"]
    return {"free_gib": free, "below": below, "cooldown_ok": cool, "threshold_gib": tr["threshold_free_gib"]}


@activity.defn
def steward_sweep(a: dict) -> dict:
    """Safety net (nightly or threshold): age-based rules + inventory + alerts. Records the sweep time for the cooldown."""
    from . import alerts as AL, core as K, inventory as I
    st = _steward()
    rep = st.handle(K.Event("safety_sweep", data={"trigger": a.get("trigger")}), dry_run=a.get("dry_run", True))
    inv = I.run(st.c, st.ctx, st.audit)
    al = AL.evaluate(st.c, st.audit, rep=rep, inv=inv)
    if not a.get("dry_run", True):
        f = _state_file(); s = json.loads(f.read_text()) if f.exists() else {}
        s["last_safety_sweep"] = time.time(); f.parent.mkdir(parents=True, exist_ok=True); f.write_text(json.dumps(s))
    return {"report": _summary(rep), "unknown": len(inv["unknown"]), "new_unknown": len(inv["new_unknown"]), "alerts": [a["kind"] for a in al]}


@activity.defn
def steward_inventory(a: dict) -> dict:
    from . import alerts as AL, inventory as I
    st = _steward()
    inv = I.run(st.c, st.ctx, st.audit)
    al = AL.evaluate(st.c, st.audit, inv=inv)
    return {"unknown": len(inv["unknown"]), "new_unknown": len(inv["new_unknown"]), "alerts": [x["kind"] for x in al]}


@activity.defn
def steward_approve(a: dict) -> dict:
    r = _steward().execute_approved(a["approve"], actor=a.get("actor", "gui"))
    return {"deleted_bytes": r["deleted_bytes"], "remaining": r["remaining"], "outcomes": [x["outcome"] for x in r["executed"]]}


ACTIVITIES = [steward_approve, steward_poll, steward_handle, steward_threshold, steward_sweep, steward_inventory]
RETRY = RetryPolicy(maximum_attempts=3, initial_interval=dt.timedelta(seconds=10))


async def _act(fn, arg, minutes=10):
    return await workflow.execute_activity(fn, arg, start_to_close_timeout=dt.timedelta(minutes=minutes), retry_policy=RETRY)


@workflow.defn
class StewardWatch:
    @workflow.run
    async def run(self, a: dict) -> dict:
        interval, iters = int(a.get("interval_s", 300)), int(a.get("iterations", 48))
        dry = a.get("dry_run", False)
        tick, since_inv = int(a.get("inventory_tick_s", 21600)), int(a.get("since_inventory_s", 10 ** 9))
        handled = 0
        for _ in range(iters):
            p = await _act(steward_poll, {}, 5)
            if p["events"]:
                await _act(steward_handle, {"events": p["events"], "dry_run": dry}, 30)
                handled += len(p["events"])
            th = await _act(steward_threshold, {}, 2)
            if th["below"] and th["cooldown_ok"]:
                await _act(steward_sweep, {"trigger": "threshold", "dry_run": dry}, 60)
                since_inv = 0
            elif since_inv >= tick:
                await _act(steward_inventory, {}, 30)
                since_inv = 0
            await workflow.sleep(dt.timedelta(seconds=interval))
            since_inv += interval
        if a.get("once"):          # one bounded pass (operators, tests); the persistent watch never sets it
            return {"handled": handled, "since_inventory_s": since_inv}
        workflow.continue_as_new({**a, "since_inventory_s": since_inv})


@workflow.defn
class StewardRun:
    @workflow.run
    async def run(self, a: dict) -> dict:
        if a.get("approve"):
            return {"trigger": "approval", **(await _act(steward_approve, {"approve": a["approve"], "actor": a.get("actor")}, 30))}
        if a.get("event"):
            r = await _act(steward_handle, {"events": [a["event"]], "dry_run": a.get("dry_run", True)}, 30)
            return {"trigger": a.get("trigger", "event"), **r}
        return {"trigger": a.get("trigger", "manual"), **(await _act(steward_sweep, {"trigger": a.get("trigger"), "dry_run": a.get("dry_run", True)}, 60))}


WORKFLOWS = [StewardWatch, StewardRun]


def watch_args(c):
    st, tr = c["steward"], c["lifecycle"]["triggers"]
    return {"interval_s": st["watch_interval_s"], "iterations": st["watch_iterations"], "dry_run": st["mode"] != "enforce",
            "inventory_tick_s": tr.get("inventory_tick_s", 21600)}


async def ensure_watch(client, c, queue):
    """Called by the persistent worker at start-up: keep exactly one StewardWatch running (fixed id) on the steward queue."""
    from temporalio.common import WorkflowIDReusePolicy
    from temporalio.exceptions import WorkflowAlreadyStartedError
    st = c["steward"]
    check_queue(queue)
    if queue != st["queue"]:
        return {"started": False, "reason": f"queue {queue} is not the steward queue {st['queue']}"}
    try:
        await client.start_workflow(StewardWatch.run, watch_args(c), id=st["watch_workflow_id"], task_queue=queue,
                                    id_reuse_policy=WorkflowIDReusePolicy.ALLOW_DUPLICATE)
        return {"started": True}
    except WorkflowAlreadyStartedError:
        return {"started": False, "reason": "already running"}


async def ensure_schedule(client, c, queue=None, paused=False):
    """Nightly safety net (03:30 Asia/Dubai by default, from the lifecycle triggers). paused=True registers it without firing
    (until the workers on its queue run this code); calling it again with paused=False unpauses it."""
    from temporalio.client import (Schedule, ScheduleActionStartWorkflow, ScheduleSpec, ScheduleCalendarSpec, ScheduleRange,
                                   ScheduleState, ScheduleUpdate)
    from temporalio.client import ScheduleAlreadyRunningError
    st, n = c["steward"], c["lifecycle"]["triggers"]["nightly_safety_net"]
    queue = check_queue(queue or st["queue"])
    minute, hour = (int(x) for x in n["cron"].split()[:2])
    sched = Schedule(action=ScheduleActionStartWorkflow(StewardRun.run, {"trigger": "nightly", "dry_run": st["mode"] != "enforce"},
                                                        id=f"{st['nightly_schedule_id']}-run", task_queue=queue),
                     spec=ScheduleSpec(calendars=[ScheduleCalendarSpec(hour=[ScheduleRange(hour)], minute=[ScheduleRange(minute)])],
                                       time_zone_name=n["tz"]),
                     state=ScheduleState(paused=paused, note="paused until the steward queue's workers run artifact-steward" if paused else "active"))
    try:
        await client.create_schedule(st["nightly_schedule_id"], sched)
        return {"schedule": st["nightly_schedule_id"], "created": True, "paused": paused}
    except ScheduleAlreadyRunningError:
        h = client.get_schedule_handle(st["nightly_schedule_id"])
        await h.update(lambda inp: ScheduleUpdate(schedule=sched))
        return {"schedule": st["nightly_schedule_id"], "created": False, "updated": True, "paused": paused}
