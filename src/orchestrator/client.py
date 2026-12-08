import os
from temporalio.client import Client

NAMESPACE = os.environ.get("CHIEF_ORCH_NAMESPACE", "agentops")
TARGET = os.environ.get("CHIEF_ORCH_TARGET", "127.0.0.1:7233")


async def connect() -> Client:
    return await Client.connect(TARGET, namespace=NAMESPACE)
