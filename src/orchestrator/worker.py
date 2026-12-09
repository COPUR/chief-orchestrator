import asyncio, concurrent.futures, os, logging
from temporalio.worker import Worker
from .client import connect
from . import activities as A, release_wf as RW
from .steward import workflows as SW
from .workflows import CardWorkflow, ChiefWorkflow, TddGateProgram, SecurityProgram, PolicyProgram, SweepWorkflow, PrGateWorkflow

ACTS = [A.mac_guard, A.kaneo_card, A.render_spec, A.dispatch, A.pr_snapshot, A.evaluate_ci, A.evaluate_approvals,
        A.tdd_gate, A.policy_gate, A.security_scan, A.zerosec_scan, A.merge_decision, A.kaneo_done, A.nudge, A.escalate, A.list_open_prs, A.record_sweep] + RW.ACTIVITIES + SW.ACTIVITIES


WORKFLOWS = [CardWorkflow, ChiefWorkflow, TddGateProgram, SecurityProgram, PolicyProgram, SweepWorkflow, PrGateWorkflow] + RW.WORKFLOWS + SW.WORKFLOWS


async def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    from . import config
    cfg = config.load()
    q = cfg["worker"]["queue"]
    c = await connect()
    try:   # always-on Artifact Steward: the worker on the steward queue keeps its watch workflow running (no manual trigger)
        logging.getLogger("chief.steward").info("steward watch: %s", await SW.ensure_watch(c, cfg, q))
    except Exception as e:
        logging.getLogger("chief.steward").warning("steward watch not ensured: %s", type(e).__name__)
    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as ex:
        w = Worker(c, task_queue=q, workflows=WORKFLOWS,
                   activities=ACTS, activity_executor=ex, max_concurrent_activities=3,
                   max_task_queue_activities_per_second=2.0, max_concurrent_workflow_tasks=10)
        await w.run()


if __name__ == "__main__":
    asyncio.run(main())
