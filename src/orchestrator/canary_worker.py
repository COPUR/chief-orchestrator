import asyncio, concurrent.futures, os
from temporalio.worker import Worker, WorkerDeploymentConfig
from temporalio.common import WorkerDeploymentVersion
from .client import connect
from . import config
from .canary import CanaryProbeWorkflow, whoami, DEPLOYMENT, QUEUE


async def main():
    c = await connect()
    cfg = WorkerDeploymentConfig(version=WorkerDeploymentVersion(deployment_name=DEPLOYMENT, build_id=config.load()["canary"]["build_id"]),
                                 use_worker_versioning=True)
    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as ex:
        await Worker(c, task_queue=QUEUE, workflows=[CanaryProbeWorkflow], activities=[whoami],
                     activity_executor=ex, deployment_config=cfg).run()

if __name__ == "__main__":
    asyncio.run(main())
