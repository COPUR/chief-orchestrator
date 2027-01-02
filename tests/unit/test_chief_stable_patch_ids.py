"""Stable chief patch ids, with replay of real histories exported from the runtime."""
from __future__ import annotations

import asyncio
import gzip
import json
import pathlib
import re

import pytest
from temporalio import activity
from temporalio.client import WorkflowHistory
from temporalio.testing import WorkflowEnvironment
from temporalio.worker import Replayer, UnsandboxedWorkflowRunner, Worker

ROOT = pathlib.Path(__file__).resolve().parents[2]
FIXTURES = ROOT / "tests" / "fixtures" / "temporal_replay"
PREFIXES = (
    "chief-card-failure-recovery-v2",
    "chief-dispatch-routing-ledger-v1",
    "chief-predispatch-missing-tier-v1",
    "chief-quota-wait-release-v2",
    "chief-missing-tier-reauthor-v2",
)
PER_CARD = re.compile("^(?:" + "|".join(re.escape(p) for p in PREFIXES) + r")-\d+$")


def _patches(history):
    out = []
    for e in history.events:
        if e.HasField("marker_recorded_event_attributes"):
            a = e.marker_recorded_event_attributes
            if a.marker_name == "core_patch":
                out.append(json.loads(a.details["patch-data"].payloads[0].data)["id"])
    return out


@pytest.mark.parametrize("family,min_events", [("PLT", 155), ("CON", 1665)])
def test_exported_plt_and_con_histories_keep_legacy_patches_on_replay(family, min_events, monkeypatch):
    from orchestrator import config as cfg_mod
    from orchestrator import workflows as WF

    base = cfg_mod.load(ROOT / "config" / "orchestrator.yaml")
    base["vm_dispatch"] = {**(base.get("vm_dispatch") or {}), "enabled": True}
    monkeypatch.setattr(cfg_mod, "cfg", lambda: base)
    path = FIXTURES / f"chief_{family.lower()}_stable_patches_20261230.json.gz"
    history = WorkflowHistory.from_json(f"chief-{family}", gzip.decompress(path.read_bytes()).decode())
    assert len(history.events) >= min_events

    calls = []
    original = WF.workflow.patched

    def recording(patch_id, **kwargs):
        value = original(patch_id, **kwargs)
        calls.append((patch_id, value))
        return value

    monkeypatch.setattr(WF.workflow, "patched", recording)
    result = asyncio.run(
        Replayer(workflows=[WF.ChiefWorkflow], workflow_runner=UnsandboxedWorkflowRunner()).replay_workflow(history)
    )
    assert result.replay_failure is None
    recorded = {p for p in _patches(history) if PER_CARD.match(p)}
    assert recorded
    assert recorded <= {p for p, value in calls if value}
    assert ("chief-stable-patch-ids-v3", False) in calls
    assert not any(p.endswith("-stable") for p, _ in calls)




@pytest.mark.parametrize("busy", [True, False])
def test_legacy_chief_rolls_over_safely_and_new_run_uses_bounded_patches(busy, monkeypatch):
    from orchestrator import workflows as WF

    monkeypatch.setattr(WF.workflow, "upsert_search_attributes", lambda *a, **kw: None)
    monkeypatch.setattr(WF.MR, "_upsert_routing_search_attributes", lambda *a, **kw: None)
    original = WF.workflow.patched
    state = {"legacy": True}

    def patched(patch_id):
        if state["legacy"] and patch_id == "chief-stable-patch-ids-v3":
            return False
        return original(patch_id)

    monkeypatch.setattr(WF.workflow, "patched", patched)

    async def run():
        release = asyncio.Event()
        started = []
        completed = []

        @activity.defn(name="routing_record_dispatch")
        async def record(payload: dict) -> dict:
            return {"ok": True, "decision": {}}

        @activity.defn(name="dispatch_vm_chief_order")
        async def dispatch(cfg, family, order_path, card_key="", attempt_key="", conversation_id=None,
                           task_id="", capability_tier="") -> dict:
            started.append(card_key)
            if busy and card_key == "PLT-2":
                await release.wait()
            completed.append(card_key)
            return {"status": "quota_wait", "card_key": card_key}

        def card(n):
            return {"card_key": f"PLT-{n}", "order_path": f"orders/{n}.md",
                    "attempt_key": f"PLT-{n}:1", "capability_tier": "high"}

        async def until(pred):
            last = None
            for _ in range(200):
                try:
                    last = await pred()
                    if last:
                        return last
                except Exception as exc:
                    last = exc
                await asyncio.sleep(0.05)
            raise AssertionError(f"timed out: {last}")

        async with await WorkflowEnvironment.start_time_skipping() as env:
            def worker():
                return Worker(env.client, task_queue="stable-patches", workflows=[WF.ChiefWorkflow],
                              activities=[record, dispatch], workflow_runner=UnsandboxedWorkflowRunner(),
                              max_cached_workflows=0)

            args = {"chief": "PLT", "wip": 1, "queue": [card(1)],
                    "vm_dispatch_cfg": {"vm_dispatch": {"enabled": True}}}
            async with worker():
                h = await env.client.start_workflow(WF.ChiefWorkflow.run, args, id="chief-stable-test",
                                                    task_queue="stable-patches")
                old_run = h.result_run_id
                latest = env.client.get_workflow_handle(h.id)
                old = env.client.get_workflow_handle(h.id, run_id=old_run)

                async def idle(handle, done=None):
                    b = await handle.query("board")
                    return b["running"] == 0 and not b["queued"] and (done is None or len(b["recoveries"]) == done)

                await until(lambda: idle(old, 1))

            state["legacy"] = False
            async with worker():
                try:
                    assert await old.query("patch_id_mode") == "legacy"
                    if busy:
                        await old.signal("enqueue", card(2))

                        async def second_started():
                            return "PLT-2" in started
                        await until(second_started)
                        await old.signal("enqueue", card(3))

                    await old.signal("rollover_to_stable_patches")
                    if busy:
                        await asyncio.sleep(0.3)
                        desc = await latest.describe()
                        assert desc.run_id == old_run
                        assert "PLT-3" not in started
                        assert (await old.query("board"))["running"] == 1
                        release.set()

                    async def rolled():
                        desc = await latest.describe()
                        return desc.run_id != old_run and await latest.query("patch_id_mode") == "stable"
                    await until(rolled)

                    # A delayed duplicate request must not roll over an already stable run.
                    new_run = (await latest.describe()).run_id
                    await latest.signal("rollover_to_stable_patches")
                    if busy:
                        async def third_done():
                            return await idle(latest, 1)
                        await until(third_done)
                    before = len(_patches(await latest.fetch_history()))
                    for n in range(4, 10):
                        await latest.signal("enqueue", card(n))
                    expected = 7 if busy else 6
                    await until(lambda: idle(latest, expected))

                    new_history = await latest.fetch_history()
                    old_history = await old.fetch_history()
                    assert (await latest.describe()).run_id == new_run
                    assert any(e.HasField("workflow_execution_continued_as_new_event_attributes")
                               for e in old_history.events)
                    assert [p for p in _patches(old_history) if PER_CARD.match(p)]
                    new_patches = _patches(new_history)
                    assert not [p for p in new_patches if PER_CARD.match(p)]
                    assert len(new_patches) == len(set(new_patches))
                    assert "chief-dispatch-routing-ledger-v1-stable" in new_patches
                    assert "chief-quota-wait-release-v2-stable" in new_patches
                    if busy:
                        assert len(new_patches) == before
                    assert sorted(completed) == sorted(started)
                    assert sorted(completed) == [f"PLT-{n}" for n in range(1, 10) if busy or n not in (2, 3)]

                    replayer = Replayer(workflows=[WF.ChiefWorkflow], workflow_runner=UnsandboxedWorkflowRunner())
                    for hist in (old_history, new_history):
                        result = await replayer.replay_workflow(hist)
                        assert result.replay_failure is None
                finally:
                    release.set()
                    await latest.terminate("test complete")

    asyncio.run(run())


def test_new_chief_starts_with_stable_patch_ids(monkeypatch):
    from orchestrator import workflows as WF

    monkeypatch.setattr(WF.workflow, "upsert_search_attributes", lambda *a, **kw: None)
    monkeypatch.setattr(WF.MR, "_upsert_routing_search_attributes", lambda *a, **kw: None)

    async def run():
        @activity.defn(name="routing_record_dispatch")
        async def record(payload: dict) -> dict:
            return {"ok": True, "decision": {}}

        @activity.defn(name="dispatch_vm_chief_order")
        async def dispatch(cfg, family, order_path, card_key="", attempt_key="", conversation_id=None,
                           task_id="", capability_tier="") -> dict:
            return {"status": "ok", "card_key": card_key}

        async with await WorkflowEnvironment.start_time_skipping() as env:
            async with Worker(env.client, task_queue="stable-new", workflows=[WF.ChiefWorkflow],
                              activities=[record, dispatch], workflow_runner=UnsandboxedWorkflowRunner()):
                cards = [{"card_key": f"CON-{n}", "order_path": "o.md", "attempt_key": f"CON-{n}:1",
                          "capability_tier": "high"} for n in range(1, 6)]
                h = await env.client.start_workflow(
                    WF.ChiefWorkflow.run,
                    {"chief": "CON", "wip": 2, "queue": cards,
                     "vm_dispatch_cfg": {"vm_dispatch": {"enabled": True}}},
                    id="chief-stable-new", task_queue="stable-new")
                try:
                    for _ in range(200):
                        b = await h.query("board")
                        if b["done"] == 5:
                            break
                        await asyncio.sleep(0.05)
                    assert b["done"] == 5, b
                    assert await h.query("patch_id_mode") == "stable"
                    hist = await h.fetch_history()
                    patches = _patches(hist)
                    assert not [p for p in patches if PER_CARD.match(p)]
                    assert sorted(patches) == sorted([
                        "chief-stable-patch-ids-v3",
                        "chief-workflow-failure-recovery-v1",
                        "chief-dispatch-routing-ledger-v1-stable",
                    ])
                    result = await Replayer(workflows=[WF.ChiefWorkflow],
                                            workflow_runner=UnsandboxedWorkflowRunner()).replay_workflow(hist)
                    assert result.replay_failure is None
                finally:
                    await h.terminate("test complete")

    asyncio.run(run())
