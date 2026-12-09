"""Unit: the artifact-steward service worker (queue choice, one watch, service-slot shim)."""
import asyncio, pathlib, sys
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[2] / "src"))
import pytest
from orchestrator import config as C
from orchestrator.steward import worker as SWK, workflows as SW


def cfg():
    return {"steward": {"queue": "chief-den", "version": "0.1.0"}}


@pytest.mark.parametrize("env,expect", [
    ({}, "chief-den"),
    ({"CHIEF_QUEUE": "ops-janitor"}, "chief-den"),                                   # CHIEF_QUEUE of another service is ignored
    ({"CHIEF_QUEUE": "ops-janitor", "CHIEF_SERVICE": "janitor"}, "ops-janitor"),     # platform-services slot
    ({"CHIEF_QUEUE": "steward", "CHIEF_SERVICE": "artifact-steward"}, "steward"),
    ({"CHIEF_STEWARD_QUEUE": "x", "CHIEF_QUEUE": "y", "CHIEF_SERVICE": "janitor"}, "x")])
def test_queue_choice(env, expect):
    assert SWK.queue_for(cfg(), env) == expect


def test_main_ensures_one_watch_and_builds_the_worker(monkeypatch):
    calls = {}

    async def ensure(cl, c, q):
        calls["ensure"] = (cl, q, c["steward"]["queue"]); return {"started": True}

    class FakeWorker:
        def __init__(self, cl, **kw):
            calls["worker"] = kw

        async def run(self):
            calls["ran"] = True

    async def connect():
        return "client"
    monkeypatch.setattr(SW, "ensure_watch", ensure)
    monkeypatch.delenv("CHIEF_STEWARD_QUEUE", raising=False); monkeypatch.setenv("CHIEF_SERVICE", "janitor"); monkeypatch.setenv("CHIEF_QUEUE", "ops-janitor")
    out = asyncio.run(SWK.main(c=cfg(), connect=connect, worker_cls=FakeWorker))
    assert out["queue"] == "ops-janitor" and calls["ensure"] == ("client", "ops-janitor", "ops-janitor") and calls["ran"]
    assert calls["worker"]["workflows"] == SW.WORKFLOWS and calls["worker"]["activities"] == SW.ACTIVITIES
    assert calls["worker"]["task_queue"] == "ops-janitor" and calls["worker"]["max_concurrent_activities"] == 1
    calls.clear()
    asyncio.run(SWK.main(c=cfg(), connect=connect, worker_cls=FakeWorker, run=False))
    assert "ran" not in calls


def test_main_defaults_to_the_single_config_loader(monkeypatch):
    seen = {}
    monkeypatch.setattr(C, "cfg", lambda: seen.setdefault("c", cfg()))

    async def ensure(cl, c, q):
        return {}

    async def connect():
        return "client"
    monkeypatch.setattr(SW, "ensure_watch", ensure)
    for k in ("CHIEF_STEWARD_QUEUE", "CHIEF_SERVICE", "CHIEF_QUEUE"):
        monkeypatch.delenv(k, raising=False)
    import orchestrator.client as CL
    monkeypatch.setattr(CL, "connect", connect)
    assert asyncio.run(SWK.main(worker_cls=lambda cl, **kw: None, run=False))["queue"] == "chief-den" and "c" in seen


def test_service_slot_shim_points_at_the_steward_worker():
    from orchestrator import janitor_worker as J
    assert J.main is SWK.main
