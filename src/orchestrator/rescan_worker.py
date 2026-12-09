"""Worker for the security-cve task queue (nightly cve-rescan). Separate from the chief-den worker so the two never block
each other. Runs under launchd (bin/launchd.sh, label ...security-cve); bin/rescan-worker.sh is the manual nohup fallback."""
import asyncio, concurrent.futures, logging, os
from temporalio.worker import Worker
from . import workerboot as WB
from . import activities as A, cverescan as C
from .rescan_workflows import CveRescanWorkflow

WORKFLOWS = [CveRescanWorkflow]
ACTS = [A.mac_guard, A.dispatch, A.escalate, C.rescan_targets, C.rescan_repo, C.rescan_images, C.rescan_diff,
        C.write_fix_spec, C.record_rescan]


async def main():
    rot = WB.boot()   # masked logging, capped launchd log, wait-and-retry for Temporal (same boot as the chief worker)
    try:
        q = os.environ.get("CVE_RESCAN_QUEUE") or C.load_targets()["schedule"]["task_queue"]
        c = await WB.connect_with_retry()
        logging.getLogger("orchestrator.rescan_worker").info("rescan worker polling task queue %s", q)
        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as ex:
            await Worker(c, task_queue=q, workflows=WORKFLOWS, activities=ACTS, activity_executor=ex,
                         max_concurrent_activities=1).run()
    finally:
        if rot:
            rot.stop()


if __name__ == "__main__":
    asyncio.run(main())
