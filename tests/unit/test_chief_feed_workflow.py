"""TDD unit & Temporal time-skipping tests for PLT-264: native never-idle ChiefFeedWorkflow & BA MVP-iteration fallback."""

from __future__ import annotations

import asyncio
import concurrent.futures

import pytest
from temporalio import activity
from temporalio.testing import WorkflowEnvironment
from temporalio.worker import Worker

from orchestrator import chief_feed as CF
from orchestrator.chief_feed import (
    CHIEF_FEED_FAMILIES,
    BaMvpIterationWorkflow,
    ChiefFeedWorkflow,
    build_chief_feed_schedule_specs,
    ensure_chief_feed_schedules,
    family_namespace,
    find_next_approved_order_for_family,
    resolve_registry_ids,
)


def test_schedule_specs_cover_all_families_and_align_fam_namespaces():
    specs = build_chief_feed_schedule_specs(interval_s=300, paused=False)
    expected = {"PLT", "DEN", "CON", "OPF", "MSF", "LEND", "PLT-BA", "BDAT-BA"}
    assert set(CHIEF_FEED_FAMILIES) == expected
    assert set(specs.keys()) == expected
    assert specs["PLT"]["workflow_id"] == "/plt/orchestrator/chief-feed/v01/PLT"
    assert specs["PLT"]["namespace"] == "agentops"
    assert specs["PLT"]["interval_s"] == 300
    assert specs["PLT"]["paused"] is False
    assert family_namespace("PLT") == "fam-plt"
    assert family_namespace("BDAT-BA") == "fam-bdat-ba"


def test_registry_ids_resolve_or_mark_unmapped():
    reg = {"PLT-264": {"UseCaseId": "UC-PLT-142", "FeatureSetId": "PLT-FS-93", "FeatureId": "PLT-F192"}}
    found = resolve_registry_ids("PLT-264", registry=reg)
    assert found["UseCaseId"] == "UC-PLT-142"
    missing = resolve_registry_ids("PLT-999", registry=reg)
    assert missing["UseCaseId"] == "unmapped"
    assert missing["FeatureSetId"] == "unmapped"
    assert missing["FeatureId"] == "unmapped"


def test_temporal_chief_feed_dispatch_busy_pause_idempotency_and_tier(monkeypatch):
    enqueued: list[dict] = []
    upserted: list[list] = []
    monkeypatch.setattr(CF.workflow, "upsert_search_attributes", lambda attrs: upserted.append(list(attrs)))

    @activity.defn(name="chief_feed_inspect_board")
    def _inspect_board(family: str) -> dict:
        return {"family": family, "running": 0, "queued": 0, "held": False}

    @activity.defn(name="chief_feed_next_approved_order")
    def _next_order(family: str) -> dict | None:
        return {
            "card_key": "PLT-264",
            "order_path": "orders/plt-264.md",
            "attempt_key": "PLT-264:sha1",
            "capability_tier": "elevated",
        }

    @activity.defn(name="chief_feed_enqueue_order")
    def _enqueue(family: str, order: dict) -> dict:
        enqueued.append({"family": family, **order})
        return {"enqueued": True, "card_key": order["card_key"], "attempt_key": order["attempt_key"]}

    @activity.defn(name="ba_mvp_iteration_generate")
    def _ba_gen(payload: dict) -> dict:
        return {"status": "submitted_to_gate_a", **payload}

    async def _run():
        async with await WorkflowEnvironment.start_time_skipping() as env:
            ex = concurrent.futures.ThreadPoolExecutor(max_workers=2)
            async with Worker(
                env.client,
                task_queue="chief-feed-test",
                workflows=[ChiefFeedWorkflow, BaMvpIterationWorkflow],
                activities=[_inspect_board, _next_order, _enqueue, _ba_gen],
                activity_executor=ex,
            ):
                # 1. Idle board -> dispatches once with capability_tier preserved
                r1 = await env.client.execute_workflow(
                    ChiefFeedWorkflow.run,
                    {"family": "PLT", "paused": False, "seen_attempt_keys": []},
                    id="/plt/orchestrator/chief-feed/v01/PLT",
                    task_queue="chief-feed-test",
                )
                assert r1["branch"] == "dispatch"
                assert r1["idle"] is True
                assert r1["next_card"] == "PLT-264"
                assert len(enqueued) == 1
                assert enqueued[0]["capability_tier"] == "elevated"

                # 2. Duplicate attempt_key -> idempotent, no second enqueue
                r2 = await env.client.execute_workflow(
                    ChiefFeedWorkflow.run,
                    {"family": "PLT", "paused": False, "seen_attempt_keys": ["PLT-264:sha1"]},
                    id="/plt/orchestrator/chief-feed/v01/PLT-dup",
                    task_queue="chief-feed-test",
                )
                assert r2["branch"] == "none"
                assert len(enqueued) == 1

                # 3. Paused -> branch="none"
                r3 = await env.client.execute_workflow(
                    ChiefFeedWorkflow.run,
                    {"family": "PLT", "paused": True, "seen_attempt_keys": []},
                    id="/plt/orchestrator/chief-feed/v01/PLT-paused",
                    task_queue="chief-feed-test",
                )
                assert r3["branch"] == "none"

    asyncio.run(_run())


def test_find_next_approved_order_honors_approvals_holds_and_tier_and_schedules(tmp_path):
    import hashlib
    import json

    orders = tmp_path / "orders"
    orders.mkdir()
    hold_dir = tmp_path / "locks"
    hold_dir.mkdir()
    o1 = orders / "plt-264.md"
    o1.write_text("ORDERS v2\nCard: PLT-264\nFamily: PLT\nCapabilityTier: elevated\n", encoding="utf-8")
    sha1 = hashlib.sha256(o1.read_bytes()).hexdigest()
    approvals = tmp_path / "approvals.json"
    approvals.write_text(json.dumps({"PLT-264": {"order_sha256": sha1}}), encoding="utf-8")

    found = find_next_approved_order_for_family("PLT", orders_dir=orders, approvals_path=approvals, hold_dir=hold_dir)
    assert found is not None and found["card_key"] == "PLT-264" and found["capability_tier"] == "elevated"

    # Hold marker blocks family
    (hold_dir / "PLT.hold").write_text("hold", encoding="utf-8")
    assert find_next_approved_order_for_family("PLT", orders_dir=orders, approvals_path=approvals, hold_dir=hold_dir) is None

    # ensure_chief_feed_schedules creates all 8 native Temporal schedules
    created_ids: list[str] = []

    class _FakeClient:
        async def create_schedule(self, sid, sched):
            created_ids.append(sid)

    res = asyncio.run(ensure_chief_feed_schedules(_FakeClient(), interval_s=300, paused=False))
    assert len(res) == 8 and len(created_ids) == 8


def test_temporal_chief_feed_empty_backlog_runs_ba_mvp_iteration_child(monkeypatch):
    ba_calls: list[dict] = []
    monkeypatch.setattr(CF.workflow, "upsert_search_attributes", lambda *a, **kw: None)

    @activity.defn(name="chief_feed_inspect_board")
    def _inspect_board(family: str) -> dict:
        return {"family": family, "running": 0, "queued": 0, "held": False}

    @activity.defn(name="chief_feed_next_approved_order")
    def _next_order(family: str) -> dict | None:
        return None

    @activity.defn(name="chief_feed_enqueue_order")
    def _enqueue(family: str, order: dict) -> dict:
        raise AssertionError("must not enqueue when backlog is empty")

    @activity.defn(name="ba_mvp_iteration_generate")
    def _ba_gen(payload: dict) -> dict:
        ba_calls.append(payload)
        return {"status": "submitted_to_gate_a", "card_key": "PLT-NEW", "UseCaseId": "unmapped"}

    async def _run():
        async with await WorkflowEnvironment.start_time_skipping() as env:
            ex = concurrent.futures.ThreadPoolExecutor(max_workers=2)
            async with Worker(
                env.client,
                task_queue="chief-feed-ba-test",
                workflows=[ChiefFeedWorkflow, BaMvpIterationWorkflow],
                activities=[_inspect_board, _next_order, _enqueue, _ba_gen],
                activity_executor=ex,
            ):
                res = await env.client.execute_workflow(
                    ChiefFeedWorkflow.run,
                    {"family": "PLT", "paused": False, "ba_refs_path": "config/ba-refs.yaml"},
                    id="/plt/orchestrator/chief-feed/v01/PLT-ba",
                    task_queue="chief-feed-ba-test",
                )
                assert res["branch"] == "ba-iteration"
                assert len(ba_calls) == 1
                assert ba_calls[0]["family"] == "PLT"
                assert ba_calls[0]["ba_refs_path"] == "config/ba-refs.yaml"

    asyncio.run(_run())


def test_find_next_approved_order_honors_approvals_holds_and_tier_and_schedules(tmp_path):
    import hashlib
    import json

    orders = tmp_path / "orders"
    orders.mkdir()
    hold_dir = tmp_path / "locks"
    hold_dir.mkdir()
    o1 = orders / "plt-264.md"
    o1.write_text("ORDERS v2\nCard: PLT-264\nFamily: PLT\nCapabilityTier: elevated\n", encoding="utf-8")
    sha1 = hashlib.sha256(o1.read_bytes()).hexdigest()
    approvals = tmp_path / "approvals.json"
    approvals.write_text(json.dumps({"PLT-264": {"order_sha256": sha1}}), encoding="utf-8")

    found = find_next_approved_order_for_family("PLT", orders_dir=orders, approvals_path=approvals, hold_dir=hold_dir)
    assert found is not None and found["card_key"] == "PLT-264" and found["capability_tier"] == "elevated"

    # Hold marker blocks family
    (hold_dir / "PLT.hold").write_text("hold", encoding="utf-8")
    assert find_next_approved_order_for_family("PLT", orders_dir=orders, approvals_path=approvals, hold_dir=hold_dir) is None

    # ensure_chief_feed_schedules creates all 8 native Temporal schedules
    created_ids: list[str] = []

    class _FakeClient:
        async def create_schedule(self, sid, sched):
            created_ids.append(sid)

    res = asyncio.run(ensure_chief_feed_schedules(_FakeClient(), interval_s=300, paused=False))
    assert len(res) == 8 and len(created_ids) == 8
