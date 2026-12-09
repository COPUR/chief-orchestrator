from temporalio.client import Client
from . import config

_T = config.cfg()["temporal"]
NAMESPACE, TARGET = _T["namespace"], _T["target"]   # import-time view for callers that need the constants


async def connect() -> Client:
    t = config.load()["temporal"]   # the one config loader (env overrides applied there)
    return await Client.connect(t["target"], namespace=t["namespace"])
