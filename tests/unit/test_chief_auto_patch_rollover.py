"""Legacy chief runs roll over automatically before patch visibility reaches 2 KB."""
import asyncio
import json

import pytest
from temporalio import activity
from temporalio.testing import WorkflowEnvironment
from temporalio.worker import Replayer, UnsandboxedWorkflowRunner, Worker


def _size(ids):
    return len(json.dumps(sorted(ids), separators=(",", ":")).encode())


def _patches(history):
    return [
        json.loads(e.marker_recorded_event_attributes.details["patch-data"].payloads[0].data)["id"]
        for e in history.events
        if e.HasField("marker_recorded_event_attributes")
        and e.marker_recorded_event_attributes.marker_name == "core_patch"
    ]


def test_patch_budget_counts_unique_recorded_ids(monkeypatch):
    from orchestrator import workflows as WF

    wf = WF.ChiefWorkflow()
    monkeypatch.setattr(WF.workflow, "patched", lambda patch_id: patch_id != "absent")
    assert wf._patched("absent") is False
    wf._patched("one")
    wf._patched("one")
    assert wf._patch_ids == {"one"}

    n = 0
    while not wf._legacy_patch_budget_reached():
        assert _size(wf._patch_ids) < WF.CHIEF_PATCH_ROLLOVER_BYTES
        wf._patched(f"chief-dispatch-routing-ledger-v1-{n}")
        n += 1
    assert _size(wf._patch_ids) >= WF.CHIEF_PATCH_ROLLOVER_BYTES
    assert WF.CHIEF_PATCH_ROLLOVER_BYTES < 2048

    wf._stable_patches = True
    assert not wf._legacy_patch_budget_reached()


@pytest.mark.parametrize("mode", ["draining", "idle", "already_over_budget"])
def test_legacy_chief_automatically_rolls_over_and_preserves_queue(mode, monkeypatch):
    from orchestrator import workflows as WF

    monkeypatch.setattr(WF.workflow, "upsert_search_attributes", lambda *a, **kw: None)
    monkeypatch.setattr(WF.MR, "_upsert_routing_search_attributes", lambda *a, **kw: None)
    original = WF.workflow.patched
    state = {"legacy": True}

    def patched(patch_id, **kwargs):
        if state["legacy"] and patch_id == "chief-stable-patch-ids-v3":
            return False
        # Simulate the earlier release for a run that already exceeded the budget.
        if (
            mode == "already_over_budget"
            and state.get("disable_auto")
            and patch_id.startswith("chief-auto-rollover-v1-")
        ):
            return False
        return original(patch_id, **kwargs)

    monkeypatch.setattr(WF.workflow, "patched", patched)

    async def run():
        release = asyncio.Event()
        block = asyncio.Event()
        started = []
        limit = {"block": False}

        @activity.defn(name="routing_record_dispatch")
        async def record(payload: dict) -> dict:
            return {"ok": True, "decision": {}}

        @activity.defn(name="dispatch_vm_chief_order")
        async def dispatch(cfg, family, order_path, card_key="", attempt_key="", conversation_id=None,
                           task_id="", capability_tier="") -> dict:
            started.append(card_key)
            if limit["block"]:
                block.set()
                await release.wait()
            return {"status": "ok", "card_key": card_key}

        def card(n):
            return {"card_key": f"PLT-{n}", "order_path": f"orders/{n}.md",
                    "attempt_key": f"PLT-{n}:1", "capability_tier": "high"}

        async def until(pred):
            last = None
            for _ in range(300):
                try:
                    last = await pred()
                    if last:
                        return last
                except Exception as exc:
                    last = exc
                await asyncio.sleep(0.03)
            raise AssertionError(f"timed out: {last}")

        async with await WorkflowEnvironment.start_time_skipping() as env:
            async with Worker(env.client, task_queue="auto-patches", workflows=[WF.ChiefWorkflow],
                              activities=[record, dispatch], workflow_runner=UnsandboxedWorkflowRunner()):
                args = {"chief": "PLT", "wip": 2, "queue": [card(1)],
                        "vm_dispatch_cfg": {"vm_dispatch": {"enabled": True}}}
                h = await env.client.start_workflow(WF.ChiefWorkflow.run, args, id="chief-auto-test",
                                                    task_queue="auto-patches")
                old_run = h.result_run_id
                old = env.client.get_workflow_handle(h.id, run_id=old_run)
                latest = env.client.get_workflow_handle(h.id)
                try:
                    async def idle(handle, count):
                        b = await handle.query("board")
                        return b["running"] == 0 and not b["queued"] and len(started) >= count

                    await until(lambda: idle(old, 1))
                    n = 1
                    if mode == "already_over_budget":
                        state["disable_auto"] = True

                    while True:
                        patches = _patches(await old.fetch_history())
                        if _size(patches) >= WF.CHIEF_PATCH_ROLLOVER_BYTES - 100:
                            break
                        n += 1
                        assert n < 100
                        await old.signal("enqueue", card(n))
                        count = n
                        await until(lambda: idle(old, count))
                        assert (await latest.describe()).run_id == old_run

                    if mode == "already_over_budget":
                        while _size(_patches(await old.fetch_history())) < WF.CHIEF_PATCH_ROLLOVER_BYTES:
                            n += 1
                            await old.signal("enqueue", card(n))
                            count = n
                            await until(lambda: idle(old, count))
                        # Let the main loop observe the exceeded budget, as the old release did.
                        n += 1
                        await old.signal("enqueue", card(n))
                        count = n
                        await until(lambda: idle(old, count))
                        assert (await latest.describe()).run_id == old_run
                        state["disable_auto"] = False
                        state["legacy"] = False
                        n += 1
                        await old.signal("enqueue", card(n))
                    elif mode == "idle":
                        state["legacy"] = False
                        while (await latest.describe()).run_id == old_run:
                            n += 1
                            assert n < 100
                            await latest.signal("enqueue", card(n))

                            async def settled():
                                if (await latest.describe()).run_id != old_run:
                                    return True
                                return await idle(old, n)
                            await until(settled)
                    else:
                        state["legacy"] = False
                        limit["block"] = True
                        # Hold a card, then add cards until the patch budget is reached.
                        n += 1
                        await old.signal("enqueue", card(n))
                        await until(lambda: asyncio.sleep(0, result=block.is_set()))
                        if _size(_patches(await old.fetch_history())) < WF.CHIEF_PATCH_ROLLOVER_BYTES:
                            # The held card records its second patch after dispatch returns.
                            # Add a concurrent card; it is also held, but records its dispatch patch.
                            n += 1
                            await old.signal("enqueue", card(n))
                        await old.signal("enqueue", card(n + 1))
                        await old.signal("enqueue", card(n + 2))
                        n += 2

                        async def old_closed_loop():
                            hist = await old.fetch_history()
                            return any(p.startswith("chief-auto-rollover-v1-") for p in _patches(hist))
                        await until(old_closed_loop)
                        assert (await latest.describe()).run_id == old_run
                        queued = (await old.query("board"))["queued"]
                        assert queued
                        limit["block"] = False
                        release.set()

                    async def rolled():
                        desc = await latest.describe()
                        return desc.run_id != old_run and await latest.query("patch_id_mode") == "stable"
                    await until(rolled)

                    expected = [f"PLT-{i}" for i in range(1, n + 1)]
                    await until(lambda: idle(latest, len(expected)))
                    assert sorted(started) == sorted(expected)
                    old_history = await old.fetch_history()
                    new_history = await latest.fetch_history()
                    continued = [e.workflow_execution_continued_as_new_event_attributes
                                 for e in old_history.events
                                 if e.HasField("workflow_execution_continued_as_new_event_attributes")]
                    assert len(continued) == 1
                    carried = env.client.data_converter.payload_converter.from_payloads(continued[0].input.payloads)[0]
                    assert carried["stable_patch_ids"] is True
                    if mode in ("draining", "already_over_budget"):
                        assert carried["queue"]
                    else:
                        assert carried["queue"] == []
                    new_patches = _patches(new_history)
                    carried_keys = [c["card_key"] for c in carried["queue"]]
                    if carried_keys:
                        assert "chief-dispatch-routing-ledger-v1-stable" in new_patches
                    assert len(new_patches) == len(set(new_patches))
                    assert _size(_patches(old_history)) < 2048

                    replayer = Replayer(workflows=[WF.ChiefWorkflow], workflow_runner=UnsandboxedWorkflowRunner())
                    for hist in (old_history, new_history):
                        result = await replayer.replay_workflow(hist)
                        assert result.replay_failure is None
                finally:
                    release.set()
                    await latest.terminate("test complete")

    asyncio.run(run())
