"""The intake worker: intake workflows + CardWorkflow (for the opt-in child hand-off, Phase 0 dry run) on the guarded
`intake` queue. It refuses chief-*, security-cve, release and janitor queues (config.check_intake_queue)."""
from __future__ import annotations
import asyncio, concurrent.futures, logging
from temporalio.worker import Worker
from .. import config as C
from . import activities as IA
from .workflows import WORKFLOWS as INTAKE_WORKFLOWS


def build_worker(client, c, queue=None, extra_activities=()):
    from .. import worker as W
    q = C.check_intake_queue(queue or c["intake"]["queue"], c)
    ex = concurrent.futures.ThreadPoolExecutor(max_workers=4)
    w = Worker(client, task_queue=q, workflows=INTAKE_WORKFLOWS + W.WORKFLOWS,
               activities=IA.ACTIVITIES + (list(extra_activities) or W.ACTS), activity_executor=ex,
               max_concurrent_activities=4, max_concurrent_workflow_tasks=10)
    return w, ex


async def run(c=None, connect=None):
    c = c or C.cfg()
    if connect is None:
        from ..client import connect
    client = await connect()
    w, ex = build_worker(client, c)
    try:
        await w.run()
    finally:
        ex.shutdown(wait=False)


def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    asyncio.run(run())


if __name__ == "__main__":
    main()
