"""Replay and reconciliation tests for legacy routing refusals (isolated Temporal only)."""

from __future__ import annotations

import asyncio
import concurrent.futures
import json
import logging
import os
import pathlib

from temporalio import activity
from temporalio.exceptions import ApplicationError
from temporalio.testing import WorkflowEnvironment
from temporalio.worker import Replayer, UnsandboxedWorkflowRunner, Worker

REFUSAL = "missing or unknown routed capability_tier '' and no routing_decision for {}; refusing default effort/model/thinking"


def _recorder_error(card="PLT-970"):
    return {"ok": False, "refused": True, "reason": "MissingRoutingDecisionError: " + REFUSAL.format(card)}


async def _wait(handle, pred):
    board = {}
    for _ in range(100):
        board = await handle.query("board")
        if pred(board):
            return board
        await asyncio.sleep(0.05)
    return board


def test_restart_and_replay_do_not_relog_legacy_routing_refusals(monkeypatch, caplog):
    from orchestrator import workflows as WF

    monkeypatch.setattr(WF.workflow, "upsert_search_attributes", lambda *a, **kw: None)
    original_patched = WF.workflow.patched
    state = {"legacy": True}

    def patched(pid):
        # Generate the history exactly as the pre-recovery chief recorded it: no recovery patch markers.
        return False if state["legacy"] else original_patched(pid)

    calls = []

    @activity.defn(name="dispatch_vm_chief_order")
    async def dispatch(cfg, family, order_path, card_key="", attempt_key="", conversation_id=None, task_id="", capability_tier="") -> dict:
        calls.append(card_key)
        raise ApplicationError(REFUSAL.format(card_key), type="MissingCapabilityTierError", non_retryable=True)

    def refusal_logs():
        out = []
        for rec in caplog.records:
            text = rec.getMessage()
            if "Task exception was never retrieved" in text or "missing or unknown routed capability_tier" in text or "MissingCapabilityTierError" in text:
                out.append(text)
            elif rec.exc_info and "missing or unknown routed capability_tier" in str(rec.exc_info[1]):
                out.append(str(rec.exc_info[1]))
        return out

    async def run():
        monkeypatch.setattr(WF.workflow, "patched", patched)
        async with await WorkflowEnvironment.start_time_skipping() as env:
            def worker():
                return Worker(env.client, task_queue="legacy-refusal-replay", workflows=[WF.ChiefWorkflow],
                              activities=[dispatch], workflow_runner=UnsandboxedWorkflowRunner(), max_cached_workflows=0)

            async with worker():
                cards = [{"card_key": c, "order_path": f"orders/{c}.md", "attempt_key": f"{c}:1"} for c in ("PLT-961", "PLT-962")]
                h = await env.client.start_workflow(
                    WF.ChiefWorkflow.run,
                    {"chief": "PLT", "wip": 2, "queue": cards, "vm_dispatch_cfg": {"vm_dispatch": {"enabled": True}}},
                    id="legacy-refusal-replay", task_queue="legacy-refusal-replay",
                )
                await _wait(h, lambda b: len(calls) == 2 and b["running"] == 0)
            state["legacy"] = False
            await asyncio.sleep(0.1)
            caplog.clear()
            async with worker():
                for _ in range(2):
                    board = await _wait(h, lambda b: b["running"] == 0 and len(b["vm_dispatches"]) == 2)
                    await asyncio.sleep(0.1)
                history = await h.fetch_history()
                await h.terminate("test complete")
            markers = [e for e in history.events if e.HasField("marker_recorded_event_attributes")]
            assert markers == []
            for _ in range(2):
                result = await Replayer(workflows=[WF.ChiefWorkflow], workflow_runner=UnsandboxedWorkflowRunner()).replay_workflow(history)
                assert result.replay_failure is None
            await asyncio.sleep(0.1)
            assert board["running"] == 0
            assert sorted(d["card_key"] for d in board["vm_dispatches"]) == ["PLT-961", "PLT-962"]
            assert {d["status"] for d in board["vm_dispatches"]} == {"refused"}
            assert sorted(calls) == ["PLT-961", "PLT-962"]
            assert refusal_logs() == []

    with caplog.at_level(logging.WARNING, logger="temporalio"):
        asyncio.run(run())


def _write(p: pathlib.Path, text: str, mtime: float) -> str:
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text, encoding="utf-8")
    os.utime(p, (mtime, mtime))
    return str(p)


def _done(card, order, status="done"):
    return {"card_key": card, "family": "PLT", "order": order, "status": "ok",
            "timestamp_tsi": "2026-12-30T05:00:00+03:00",
            "result": {"status": "SUCCESS", "structured_output": {"status": status}}}


def test_supersession_requires_completed_newer_work_on_same_card_and_target(tmp_path):
    from orchestrator import missing_tier_recovery as M

    old = _write(tmp_path / "old.md", "ORDERS v2\nCard: PLT-1\nRepository: COPUR/chief-orchestrator\nRework branch feat/plt-1-work (PR #51).\n", 1000)
    newer = _write(tmp_path / "new.md", "ORDERS v2\nCard: PLT-1\nRepository: COPUR/chief-orchestrator\nBranch: feat/plt-1-work\n", 2000)
    other = _write(tmp_path / "other.md", "ORDERS v2\nCard: PLT-1\nRepository: COPUR/chief-orchestrator\nRework PR #99.\n", 2000)
    earlier = _write(tmp_path / "earlier.md", "ORDERS v2\nCard: PLT-1\nBranch: feat/plt-1-work\n", 500)
    r = {"card_key": "PLT-1", "family": "PLT", "order_path": old, "attempt_key": "PLT-1:old",
         "refused_at": "2026-12-30T06:00:00+03:00"}
    found = M.find_superseding_dispatch(r, {"PLT-1:new": _done("PLT-1", newer)})
    assert found and found["attempt_key"] == "PLT-1:new"
    assert M.find_superseding_dispatch(r, {"PLT-1:other": _done("PLT-1", other)}) is None
    assert M.find_superseding_dispatch(r, {"PLT-1:blocked": _done("PLT-1", newer, "blocked")}) is None
    assert M.find_superseding_dispatch(r, {"PLT-2:new": _done("PLT-2", newer)}) is None
    assert M.find_superseding_dispatch(r, {"PLT-1:earlier": _done("PLT-1", earlier)}) is None
    failed = {**_done("PLT-1", newer), "status": "failed"}
    assert M.find_superseding_dispatch(r, {"PLT-1:failed": failed}) is None
    same = {**r, "attempt_key": "PLT-1:dup"}
    assert M.find_superseding_dispatch(same, {"PLT-1:first": _done("PLT-1", old)})["attempt_key"] == "PLT-1:first"


def test_reconciliation_closes_superseded_redispatches_scored_and_reauthors_unscorable_once(tmp_path, monkeypatch):
    from orchestrator import client as client_mod
    from orchestrator import config as cfg_mod
    from orchestrator import missing_tier_recovery as M

    intake = tmp_path / "intake"
    intake.mkdir()
    old = _write(intake / "old.md", "ORDERS v2\nCard: PLT-1\nRework PR #51.\n", 1000)
    newer = _write(intake / "new.md", "ORDERS v2\nCard: PLT-1\nRework PR #51.\n", 2000)
    scored = _write(intake / "scored.md", "ORDERS v2\nCard: PLT-2\nBand: S3\nImplement the feature.\n", 1000)
    unscored = _write(intake / "unscored.md", "ORDERS v2\nCard: PLT-3\nImplement the feature.\n", 1000)
    state_file = tmp_path / "idem.json"
    state_file.write_text(json.dumps({"PLT-1:new": _done("PLT-1", newer)}), encoding="utf-8")
    holds = tmp_path / "locks"
    holds.mkdir()
    monkeypatch.setenv("CHIEF_FEED_ORDERS_DIR", str(intake))
    monkeypatch.setenv("CHIEF_FEED_HOLD_DIR", str(holds))
    real_cfg = cfg_mod.cfg()
    monkeypatch.setattr(cfg_mod, "cfg", lambda *a, **kw: {**real_cfg, "vm_dispatch": {**(real_cfg.get("vm_dispatch") or {}), "enabled": True, "state_file": str(state_file), "hold_dir": str(holds)}})

    refusals = [
        {"card_key": "PLT-1", "family": "PLT", "order_path": old, "attempt_key": "PLT-1:old", "capability_tier": ""},
        {"card_key": "PLT-2", "family": "PLT", "order_path": scored, "attempt_key": "PLT-2:old", "capability_tier": ""},
        {"card_key": "PLT-3", "family": "PLT", "order_path": unscored, "attempt_key": "PLT-3:old", "capability_tier": ""},
    ]
    sent = []

    class Handle:
        async def signal(self, name, payload):
            sent.append((name, payload))

    class Client:
        def get_workflow_handle(self, wid):
            assert wid == "chief-PLT"
            return Handle()

    async def connect():
        return Client()

    async def history(client, wid, fam):
        return list(refusals)

    monkeypatch.setattr(client_mod, "connect", connect)
    monkeypatch.setattr(M, "_history_refusals", history)

    first = asyncio.run(M.reconcile_missing_tier_refusals_activity("PLT"))
    by = {x["card_key"]: x for x in first["results"]}
    assert by["PLT-1"]["action"] == "closed_superseded"
    assert by["PLT-1"]["superseded_by"] == "PLT-1:new"
    assert by["PLT-2"]["action"] == "scored" and by["PLT-2"]["redispatched"] is True
    assert by["PLT-3"]["action"] == "reauthor"
    assert len(sent) == 1 and sent[0][0] == "enqueue"
    card = sent[0][1]
    assert card["card_key"] == "PLT-2" and card["attempt_key"] == "PLT-2:old:rescored"
    assert card["routing_decision"]["band"] == "S3"
    assert card["routing_decision"]["concrete_model"].startswith(("gemini-4-carbon-", "gemini-4-neon-"))
    requests = list((intake / ".reauthor").glob("reauthor-*.md"))
    assert len(requests) == 1 and "PLT-3" in requests[0].read_text(encoding="utf-8")
    second = asyncio.run(M.reconcile_missing_tier_refusals_activity("PLT"))
    assert second["results"] == [] and second["already_reconciled"] == 3
    assert len(sent) == 1


def test_predispatch_unscorable_refusal_is_sent_for_reauthoring(tmp_path, monkeypatch):
    from orchestrator import missing_tier_recovery as M
    from orchestrator import workflows as WF

    monkeypatch.setattr(WF.workflow, "upsert_search_attributes", lambda *a, **kw: None)
    order = _write(tmp_path / "o.md", "ORDERS v2\nCard: PLT-970\nImplement the feature.\n", 1000)
    calls = []

    @activity.defn(name="routing_record_dispatch")
    async def record(payload: dict) -> dict:
        return _recorder_error()

    @activity.defn(name="routing_record_refusal_debt")
    async def debt(payload: dict) -> dict:
        return {"debt_id": "d"}

    @activity.defn(name="dispatch_vm_chief_order")
    async def dispatch(cfg, family, order_path, card_key="", attempt_key="", conversation_id=None, task_id="", capability_tier="") -> dict:
        calls.append(card_key)
        return {"status": "ok", "card_key": card_key}

    @activity.defn(name="rescore_unrouted_card")
    async def rescore(payload: dict) -> dict:
        return M.rescore_unrouted_card({**payload, "reauthor_dir": str(tmp_path / ".reauthor")})


    async def run():
        async with await WorkflowEnvironment.start_time_skipping() as env:
            ex = concurrent.futures.ThreadPoolExecutor(max_workers=2)
            async with Worker(env.client, task_queue="predispatch-refusal", workflows=[WF.ChiefWorkflow],
                              activities=[record, debt, dispatch, rescore], activity_executor=ex):
                h = await env.client.start_workflow(
                    WF.ChiefWorkflow.run,
                    {"chief": "PLT", "wip": 1, "queue": [{"card_key": "PLT-970", "order_path": order, "attempt_key": "PLT-970:1"}],
                     "vm_dispatch_cfg": {"vm_dispatch": {"enabled": True}}},
                    id="predispatch-refusal", task_queue="predispatch-refusal",
                )
                board = await _wait(h, lambda b: b["running"] == 0 and any(r.get("action") == "sent_for_reauthoring" for r in b["recoveries"]))
                assert calls == []
                assert [r["action"] for r in board["recoveries"]] == ["routing_record_refused", "sent_for_reauthoring"]
                await Replayer(workflows=[WF.ChiefWorkflow]).replay_workflow(await h.fetch_history())
                await h.terminate("test complete")

    asyncio.run(run())


def test_dispatch_refusal_after_legacy_history_still_goes_to_reauthoring(tmp_path, monkeypatch):
    from orchestrator import missing_tier_recovery as M
    from orchestrator import workflows as WF

    monkeypatch.setattr(WF.workflow, "upsert_search_attributes", lambda *a, **kw: None)
    original_patched = WF.workflow.patched
    state = {"legacy": True}
    calls = []

    def patched(pid):
        return False if state["legacy"] else original_patched(pid)

    @activity.defn(name="routing_record_dispatch")
    async def record(payload: dict) -> dict:
        return {"ok": False, "unrecorded_here": True}

    @activity.defn(name="dispatch_vm_chief_order")
    async def dispatch(cfg, family, order_path, card_key="", attempt_key="", conversation_id=None, task_id="", capability_tier="") -> dict:
        calls.append(card_key)
        raise ApplicationError(REFUSAL.format(card_key), type="MissingCapabilityTierError", non_retryable=True)

    @activity.defn(name="rescore_unrouted_card")
    async def rescore(payload: dict) -> dict:
        return M.rescore_unrouted_card({**payload, "reauthor_dir": str(tmp_path / ".reauthor")})

    async def run():
        monkeypatch.setattr(WF.workflow, "patched", patched)
        async with await WorkflowEnvironment.start_time_skipping() as env:
            def worker():
                return Worker(env.client, task_queue="late-refusal", workflows=[WF.ChiefWorkflow],
                              activities=[record, dispatch, rescore], workflow_runner=UnsandboxedWorkflowRunner(), max_cached_workflows=0)
            async with worker():
                h = await env.client.start_workflow(
                    WF.ChiefWorkflow.run,
                    {"chief": "PLT", "wip": 1, "queue": [{"card_key": "PLT-980", "order_path": "orders/a.md", "attempt_key": "PLT-980:1"}],
                     "vm_dispatch_cfg": {"vm_dispatch": {"enabled": True}}},
                    id="late-refusal", task_queue="late-refusal",
                )
                await _wait(h, lambda b: len(calls) == 1 and b["running"] == 0)
            state["legacy"] = False
            async with worker():
                await h.signal("enqueue", {"card_key": "PLT-981", "order_path": "orders/b.md", "attempt_key": "PLT-981:1"})
                board = await _wait(h, lambda b: b["running"] == 0 and any(r.get("card_key") == "PLT-981" for r in b["recoveries"]))
                rec = {r["card_key"]: r["action"] for r in board["recoveries"]}
                assert rec.get("PLT-981") == "sent_for_reauthoring", board
                assert calls == ["PLT-980", "PLT-981"]
                await h.terminate("test complete")

    asyncio.run(run())
