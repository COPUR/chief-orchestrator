"""Unit: the Artifact Steward has its own task queue (default `janitor`, from the single loader) and can never target a live
chief-* / security-cve / release queue: not from config, not from the GUI, not from the worker, not from tests or demos."""
import asyncio, pathlib, re, sys
ROOT = pathlib.Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))
import pytest
from orchestrator import config as C, worker as W
from orchestrator.steward import workflows as SW, worker as SWK

LIVE = ["chief-den", "chief-con", "chief-anything", "security-cve", "release"]


def test_default_steward_queue_is_its_own_janitor_queue():
    c = C.load(env={})
    assert c["steward"]["queue"] == "janitor"
    assert c["steward"]["queue"] not in {r["queue"] for r in c["repos"]} | {c["worker"]["queue"]}


@pytest.mark.parametrize("q", LIVE)
def test_config_rejects_a_live_queue_for_the_steward(q):
    with pytest.raises(C.ConfigError, match="steward.queue"):
        C.load(env={"CHIEF_STEWARD_QUEUE": q})


def test_config_accepts_a_dedicated_queue():
    assert C.load(env={"CHIEF_STEWARD_QUEUE": "ops-janitor"})["steward"]["queue"] == "ops-janitor"


@pytest.mark.parametrize("q", LIVE)
def test_check_queue_refuses_live_queues(q):
    with pytest.raises(ValueError, match="live queue"):
        SW.check_queue(q)


@pytest.mark.parametrize("q", ["janitor", "ops-janitor", "steward-it-1a2b", "steward-test"])
def test_check_queue_allows_steward_queues(q):
    assert SW.check_queue(q) == q


@pytest.mark.parametrize("q", LIVE)
def test_ensure_watch_and_schedule_never_start_on_a_live_queue(q):
    c = {"steward": {"queue": q, "watch_workflow_id": "w", "nightly_schedule_id": "s", "mode": "enforce", "watch_interval_s": 300,
                     "watch_iterations": 1},
         "lifecycle": {"triggers": {"nightly_safety_net": {"cron": "30 3 * * *", "tz": "Asia/Dubai"}, "inventory_tick_s": 60}}}

    class Boom:
        def __getattr__(self, n):
            raise AssertionError("must not reach Temporal")
    with pytest.raises(ValueError):
        asyncio.run(SW.ensure_watch(Boom(), c, q))
    with pytest.raises(ValueError):
        asyncio.run(SW.ensure_schedule(Boom(), c))


@pytest.mark.parametrize("q", LIVE)
def test_gui_starter_and_service_worker_refuse_live_queues(q, monkeypatch):
    from orchestrator import web as WEB, client as CL

    async def no_temporal(*a, **k):   # a unit test must never reach the real server, even while red
        raise AssertionError("unit test reached Temporal")
    monkeypatch.setattr(CL, "connect", no_temporal)
    with pytest.raises(ValueError):
        WEB.steward_start({"steward": {"queue": q}}, {"dry_run": True})
    monkeypatch.setenv("CHIEF_STEWARD_QUEUE", q)

    async def connect():
        raise AssertionError("must not connect")
    with pytest.raises(ValueError):
        asyncio.run(SWK.main(c={"steward": {"queue": "janitor", "version": "0.1.0"}}, connect=connect, worker_cls=None, run=False))


def test_the_chief_worker_does_not_register_steward_workflows_on_its_queue():
    assert not set(SW.WORKFLOWS) & set(W.WORKFLOWS)
    assert not set(SW.ACTIVITIES) & set(W.ACTS)


def test_no_test_or_demo_starts_workflows_on_a_live_queue():
    """Static: unit/functional/integration tests, demos and bins never name a live queue as a task queue (integration uses it-* /
    steward-it-* queues). tests/acceptance is the Phase 0 acceptance suite, locked by acceptance.sha256, which targets chief-den
    on purpose; it only runs when Ali asks for it."""
    bad = re.compile(r"task_queue\s*=\s*[\"'](chief-[a-z0-9-]+|security-cve|release)[\"']")
    hits = []
    for base in ("tests/unit", "tests/functional", "tests/integration", "bin", "src/orchestrator/steward"):
        for f in (ROOT / base).rglob("*"):
            if f.is_file() and f.suffix in (".py", ".sh", "") and f.name != pathlib.Path(__file__).name:
                try:
                    txt = f.read_text()
                except (UnicodeDecodeError, OSError):
                    continue
                hits += [f"{f.relative_to(ROOT)}: {m.group(0)}" for m in bad.finditer(txt)]
    assert hits == []


def test_chief_worker_hosts_the_steward_only_when_told_and_only_on_its_own_queue(monkeypatch):
    built, ensured = [], []

    async def ensure(cl, c, q):
        ensured.append(q); return {"started": True}
    monkeypatch.setattr(SW, "ensure_watch", ensure)
    wk = lambda cl, **kw: built.append(kw) or "steward-worker"
    off = C.load(env={})
    assert off["steward"]["host_in_chief_worker"] is False
    assert asyncio.run(W.steward_side("client", off, None, worker_cls=wk)) is None and built == [] and ensured == []
    on = C.load(env={"CHIEF_STEWARD_HOST": "1"})
    assert asyncio.run(W.steward_side("client", on, None, worker_cls=wk)) == "steward-worker"
    assert ensured == ["janitor"] and built[0]["task_queue"] == "janitor" and built[0]["workflows"] == SW.WORKFLOWS
    on["steward"]["queue"] = "chief-den"                       # even a hand-edited dict cannot put it on a live queue
    with pytest.raises(ValueError):
        asyncio.run(W.steward_side("client", on, None, worker_cls=wk))
    assert C.load(env={"CHIEF_STEWARD_HOST": "0"})["steward"]["host_in_chief_worker"] is False


def test_steward_side_survives_temporal_errors_on_ensure(monkeypatch):
    async def ensure(cl, c, q):
        raise ConnectionError("down")
    monkeypatch.setattr(SW, "ensure_watch", ensure)
    on = C.load(env={"CHIEF_STEWARD_HOST": "1"})
    assert asyncio.run(W.steward_side("client", on, None, worker_cls=lambda cl, **kw: "w")) == "w"


def test_unit_suite_cannot_connect_to_real_temporal():
    from orchestrator import client as CL
    with pytest.raises(AssertionError, match="real Temporal"):
        asyncio.run(CL.connect())
