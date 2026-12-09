from temporalio.client import Client
from . import config


async def connect() -> Client:
    t = config.load()["temporal"]   # the one config loader (env overrides applied there)
    return await Client.connect(t["target"], namespace=t["namespace"])
