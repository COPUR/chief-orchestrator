import asyncio, concurrent.futures, logging
from temporalio.worker import Worker
from . import workerboot as WB
from . import activities as A, release_wf as RW
from .workflows import CardWorkflow, ChiefWorkflow, TddGateProgram, SecurityProgram, PolicyProgram, SweepWorkflow, PrGateWorkflow

ACTS = [A.mac_guard, A.kaneo_card, A.render_spec, A.dispatch, A.pr_snapshot, A.evaluate_ci, A.evaluate_approvals,
        A.tdd_gate, A.policy_gate, A.security_scan, A.zerosec_scan, A.merge_decision, A.kaneo_done, A.nudge, A.escalate, A.list_open_prs, A.record_sweep] + RW.ACTIVITIES + A.LIVE_ACTIVITIES


WORKFLOWS = [CardWorkflow, ChiefWorkflow, TddGateProgram, SecurityProgram, PolicyProgram, SweepWorkflow, PrGateWorkflow] + RW.WORKFLOWS


def build_workers(client, c, ex=None):
    """The queue's worker plus, when intake.colocate_on names this queue, the intake worker in the same process (an
    approved launchd worker; Ali 9 Dec 2026 15:31: no new launchd jobs)."""
    ex = ex or concurrent.futures.ThreadPoolExecutor(max_workers=4)
    q = c["worker"]["queue"]
    ws = [Worker(client, task_queue=q, workflows=WORKFLOWS, activities=ACTS, activity_executor=ex, max_concurrent_activities=3,
                 max_task_queue_activities_per_second=2.0, max_concurrent_workflow_tasks=10)]
    if c["intake"].get("colocate_on") and c["intake"]["colocate_on"] == q:
        from .intake import worker as IW
        ws.append(IW.build_worker(client, c)[0])
    return ws


async def main():
    rot = WB.boot()   # masked logging + size-capped launchd log; waits for Temporal instead of crashing when it is not up yet
    try:
        from . import config
        c_ = config.load()
        q = c_["worker"]["queue"]
        c = await WB.connect_with_retry()
        logging.getLogger("orchestrator.worker").info("worker polling task queue %s (namespace %s, code %s, profile %s, intake colocated %s)", q,
                                                      c_["temporal"]["namespace"], c_["root"], c_.get("profile"),
                                                      c_["intake"].get("colocate_on") == q)
        with concurrent.futures.ThreadPoolExecutor(max_workers=4) as ex:
            await asyncio.gather(*(w.run() for w in build_workers(c, c_, ex)))
    finally:
        if rot:
            rot.stop()


if __name__ == "__main__":
    asyncio.run(main())
