"""Temporal release workflows. One RepoLane per repo on its own task queue (chief-<slug>); BuildPackage = build ->
cumulative cross-package regression -> differential verification. Heavy steps take a global heavy slot whose
capacity comes from mac_guard, so parallel repos never overload the Mac."""
from __future__ import annotations
import contextlib, datetime as dt
from temporalio import activity, workflow
from temporalio.common import RetryPolicy
from temporalio.exceptions import ApplicationError

with workflow.unsafe.imports_passed_through():
    from . import config as C, limiter as L


def package_wf_id(repo, mvp, suffix):
    return f"{repo}/pkg/{mvp}/{suffix}"


def lane_wf_id(repo, tag):
    return f"{repo}/lane/{tag}"


def _guard():
    from . import activities as A
    return A.mac_guard()


def _slots():
    lim = C.cfg()["limiter"]
    return L.HeavySlots(lim["lock_dir"], lim["stale_seconds"])


@contextlib.contextmanager
def heavy_slot(owner):
    cap = L.capacity(_guard(), C.cfg()["limiter"])
    if cap == 0:
        raise ApplicationError("heavy slot capacity 0: mac_guard defers heavy work, will retry")
    s = _slots(); i = s.acquire(cap, owner)
    if i is None:
        raise ApplicationError(f"no free heavy slot (capacity {cap}), will retry")
    try:
        yield i
    finally:
        s.release(i)


def _ctx():
    from . import events as E, release as R
    c = C.cfg()
    return c, E.store(c), R


@activity.defn
def rel_build(a: dict) -> dict:
    c, s, R = _ctx()
    p = R.build(c, s, a["repo"], a["mvp"], a["source_sha"], plan_id=a.get("plan_id"))
    return {"package_id": p["package_id"], "semver": p["semver"]}


@activity.defn
def rel_regress(a: dict) -> dict:
    c, s, R = _ctx()
    from . import config as CF
    name = a.get("runner") or CF.repo(c, a["repo"])["test_runner"]
    if name in R.HEAVY:       # the command runner takes (and waits for) its own slot; a second one here would deadlock
        return {**R.regress(c, s, a["repo"], a["package_id"], runner=a.get("runner")), "slot": None}
    with heavy_slot(f"{a['repo']}:regress") as slot:
        return {**R.regress(c, s, a["repo"], a["package_id"], runner=a.get("runner")), "slot": slot}


@activity.defn
def rel_verify(a: dict) -> dict:
    c, s, R = _ctx()
    with heavy_slot(f"{a['repo']}:verify"):
        return R.verify(c, s, a["repo"], a["package_id"], against=a.get("against"))


SLOT_RETRY = RetryPolicy(initial_interval=dt.timedelta(seconds=5), backoff_coefficient=1.5,
                         maximum_interval=dt.timedelta(seconds=60), maximum_attempts=40)
ONCE = RetryPolicy(maximum_attempts=2)


@workflow.defn
class BuildPackage:
    @workflow.run
    async def run(self, inp: dict) -> dict:
        b = await workflow.execute_activity(rel_build, {k: inp.get(k) for k in ("repo", "mvp", "source_sha", "plan_id")},
                                            start_to_close_timeout=dt.timedelta(minutes=5), retry_policy=ONCE)
        rg = await workflow.execute_activity(rel_regress, {"repo": inp["repo"], "package_id": b["package_id"], "runner": inp.get("runner")},
                                             start_to_close_timeout=dt.timedelta(hours=3), retry_policy=SLOT_RETRY)
        v = await workflow.execute_activity(rel_verify, {"repo": inp["repo"], "package_id": b["package_id"], "against": inp.get("against")},
                                            start_to_close_timeout=dt.timedelta(minutes=15), retry_policy=SLOT_RETRY)
        return {"package_id": b["package_id"], "semver": b["semver"], "regression": rg, "verdict": v["verdict"],
                "against": v.get("against"), "records": v.get("records", []), "rollback": v.get("rollback", False)}


def _msg(e):
    out = []
    while e is not None:
        out.append(str(e)); e = e.__cause__
    return " <- ".join(out)


@workflow.defn
class RepoLane:
    """Sequential packages for ONE repo; a failing item is recorded and the lane continues. Lanes for different
    repos run on different task queues and never block each other."""
    @workflow.run
    async def run(self, inp: dict) -> list:
        out = []
        for i, it in enumerate(inp["items"]):
            try:
                out.append(await workflow.execute_child_workflow(
                    BuildPackage.run, {"repo": inp["repo"], **it},
                    id=package_wf_id(inp["repo"], it["mvp"], f"{workflow.info().workflow_id.split('/')[-1]}-{i}")))
            except Exception as e:  # noqa: BLE001  (ChildWorkflowError; root cause kept in the message)
                out.append({"mvp": it["mvp"], "error": _msg(e)})
        return out


WORKFLOWS = [BuildPackage, RepoLane]
ACTIVITIES = [rel_build, rel_regress, rel_verify]
