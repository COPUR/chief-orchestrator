"""Worker for the security-cve task queue (nightly cve-rescan). Separate from the chief-den worker so the two never block
each other. Start with bin/rescan-worker.sh (nohup, never launchd)."""
import asyncio, concurrent.futures, logging, os
from temporalio.worker import Worker
from .client import connect
from . import activities as A, cverescan as C
from .rescan_workflows import CveRescanWorkflow

WORKFLOWS = [CveRescanWorkflow]
ACTS = [A.mac_guard, A.dispatch, A.escalate, C.rescan_targets, C.rescan_repo, C.rescan_images, C.rescan_diff,
        C.write_fix_spec, C.record_rescan]


async def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    q = os.environ.get("CVE_RESCAN_QUEUE") or C.load_targets()["schedule"]["task_queue"]
    c = await connect()
    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as ex:
        await Worker(c, task_queue=q, workflows=WORKFLOWS, activities=ACTS, activity_executor=ex,
                     max_concurrent_activities=1).run()


if __name__ == "__main__":
    asyncio.run(main())
