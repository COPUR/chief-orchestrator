import asyncio, concurrent.futures, os, logging
from temporalio.worker import Worker
from .client import connect
from . import activities as A, release_wf as RW
from .steward import workflows as SW
from .workflows import CardWorkflow, ChiefWorkflow, TddGateProgram, SecurityProgram, PolicyProgram, SweepWorkflow, PrGateWorkflow

ACTS = [A.mac_guard, A.kaneo_card, A.render_spec, A.dispatch, A.pr_snapshot, A.evaluate_ci, A.evaluate_approvals,
        A.tdd_gate, A.policy_gate, A.security_scan, A.zerosec_scan, A.merge_decision, A.kaneo_done, A.nudge, A.escalate, A.list_open_prs, A.record_sweep] + RW.ACTIVITIES


WORKFLOWS = [CardWorkflow, ChiefWorkflow, TddGateProgram, SecurityProgram, PolicyProgram, SweepWorkflow, PrGateWorkflow] + RW.WORKFLOWS


async def steward_side(c, cfg, ex, worker_cls=Worker):
    """Optional: host the Artifact Steward in this persistent process (no new launchd job), on the steward's OWN queue
    (never this chief queue). Off unless steward.host_in_chief_worker / CHIEF_STEWARD_HOST=1, so worktree, test and
    measurement workers never host it."""
    if not cfg["steward"].get("host_in_chief_worker"):
        return None
    sq = SW.check_queue(cfg["steward"]["queue"])
    try:
        logging.getLogger("chief.steward").info("steward watch: %s", await SW.ensure_watch(c, cfg, sq))
    except Exception as e:
        logging.getLogger("chief.steward").warning("steward watch not ensured: %s", type(e).__name__)
    return worker_cls(c, task_queue=sq, workflows=SW.WORKFLOWS, activities=SW.ACTIVITIES, activity_executor=ex, max_concurrent_activities=1)


async def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    from . import config
    cfg = config.load()
    q = cfg["worker"]["queue"]
    c = await connect()
    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as ex:
        w = Worker(c, task_queue=q, workflows=WORKFLOWS,
                   activities=ACTS, activity_executor=ex, max_concurrent_activities=3,
                   max_task_queue_activities_per_second=2.0, max_concurrent_workflow_tasks=10)
        side = await steward_side(c, cfg, ex)
        await asyncio.gather(*(x.run() for x in (w, side) if x is not None))


if __name__ == "__main__":
    asyncio.run(main())
