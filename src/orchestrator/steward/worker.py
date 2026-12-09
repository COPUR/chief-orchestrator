"""artifact-steward service worker: a Temporal worker on the steward queue (StewardWatch + StewardRun + steward activities).
Platform independent: run it as the `janitor` / `artifact-steward` service (python -m orchestrator.service run janitor on the
platform-services branch), in a container, or as a plain process. It keeps exactly one StewardWatch alive (fixed workflow id),
so it never duplicates the watch the chief-den worker may already be running."""
from __future__ import annotations
import asyncio, concurrent.futures, logging, os
from .. import config as C


def queue_for(c, env=None):
    env = os.environ if env is None else env
    return env.get("CHIEF_STEWARD_QUEUE") or (env.get("CHIEF_QUEUE") if env.get("CHIEF_SERVICE") in ("janitor", "artifact-steward") else None) \
        or c["steward"]["queue"]


async def main(c=None, connect=None, worker_cls=None, run=True):
    from temporalio.worker import Worker
    from ..client import connect as _connect
    from . import workflows as SW
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    c = c or C.cfg()
    q = SW.check_queue(queue_for(c))
    c["steward"]["queue"] = q
    cl = await (connect or _connect)()
    log = logging.getLogger("chief.steward")
    log.info("artifact-steward %s on queue %s: watch %s", c["steward"]["version"], q, await SW.ensure_watch(cl, c, q))
    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as ex:
        w = (worker_cls or Worker)(cl, task_queue=q, workflows=SW.WORKFLOWS, activities=SW.ACTIVITIES, activity_executor=ex,
                                   max_concurrent_activities=1)
        if run:
            await w.run()
    return {"queue": q, "worker": w}


if __name__ == "__main__":
    asyncio.run(main())
