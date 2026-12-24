import asyncio, concurrent.futures, os, logging
from temporalio.worker import Worker
from .client import connect
from . import activities as A, release_wf as RW, vm_dispatch as VMD
from .workflows import CardWorkflow, ChiefWorkflow, TddGateProgram, SecurityProgram, PolicyProgram, SweepWorkflow, PrGateWorkflow

ACTS = [A.mac_guard, A.kaneo_card, A.render_spec, A.dispatch, VMD.dispatch_vm_chief_order, A.pr_snapshot, A.evaluate_ci, A.evaluate_approvals,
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
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    from . import config
    c = await connect()
    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as ex:
        await asyncio.gather(*(w.run() for w in build_workers(c, config.load(), ex)))


if __name__ == "__main__":
    asyncio.run(main())
