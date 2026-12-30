"""Quota waits recorded by older chief runs replay their timer; new waits release the card."""

import asyncio
from datetime import timedelta


def test_legacy_quota_wait_replays_and_next_wait_releases_card(monkeypatch):
    from orchestrator import workflows as W

    workflow = W.workflow
    sleeps = []
    patch_calls = []

    async def fake_act(fn, *args, **kw):
        return {"status": "quota_wait", "reason": "quota", "card_key": args[3]}

    def patched(patch_id):
        patch_calls.append(patch_id)
        if patch_id.startswith("chief-dispatch-routing-ledger"):
            return False
        if patch_id == "chief-quota-wait-release-v2-1":
            return False  # Replaying a quota wait that recorded the old timer.
        return True

    async def sleep(duration):
        sleeps.append(duration)

    monkeypatch.setattr(W, "act", fake_act)
    monkeypatch.setattr(workflow, "in_workflow", lambda: True)
    monkeypatch.setattr(workflow, "patched", patched)
    monkeypatch.setattr(workflow, "sleep", sleep)

    wf = W.ChiefWorkflow()
    wf._vm_cfg = {"vm_dispatch": {"enabled": True}}
    wf.running = 1
    card = {"card_key": "PLT-1", "order_path": "o.md", "attempt_key": "PLT-1:1", "capability_tier": "xhigh"}

    asyncio.run(wf._run_card(dict(card), "PLT"))
    assert sleeps == [timedelta(minutes=5)]
    assert wf.queue == [{**card, "quota_waited_seconds": 300}]

    retry = wf.queue.pop(0)
    asyncio.run(wf._run_card(retry, "PLT"))
    assert sleeps == [timedelta(minutes=5)]
    assert wf.queue == []
    assert [p for p in patch_calls if p.startswith("chief-quota-wait-release")] == [
        "chief-quota-wait-release-v2-1",
        "chief-quota-wait-release-v2-2",
    ]
    assert retry["capability_tier"] == "xhigh"
    assert [r["action"] for r in wf.recoveries] == ["quota_floor_wait", "quota_floor_wait"]
