"""Bounded Temporal time-skipping journey tests for PLT-790: global chief session concurrency cap.

Every test runs under WorkflowEnvironment.start_time_skipping() with explicit timeouts (<= 60s),
zero Redis, zero live Temporal connections, and registers only already-registered search attributes.
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import pathlib
import sys
import threading

import pytest
from temporalio import activity
from temporalio.api.enums.v1 import IndexedValueType
from temporalio.api.operatorservice.v1 import AddSearchAttributesRequest
from temporalio.testing import WorkflowEnvironment
from temporalio.worker import Worker

ROOT = pathlib.Path(__file__).resolve().parents[2]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from orchestrator import chief_session_cap as CSC  # noqa: E402
from orchestrator import workflows as WF  # noqa: E402


async def _register_existing_search_attributes(client) -> None:
    """Register only the existing live/acceptance search attributes used by chief workflows."""
    await client.operator_service.add_search_attributes(
        AddSearchAttributesRequest(
            namespace=client.namespace,
            search_attributes={
                "Chief": IndexedValueType.INDEXED_VALUE_TYPE_KEYWORD,
                "CardKey": IndexedValueType.INDEXED_VALUE_TYPE_KEYWORD,
                "CardState": IndexedValueType.INDEXED_VALUE_TYPE_KEYWORD,
                "Program": IndexedValueType.INDEXED_VALUE_TYPE_KEYWORD,
            },
        )
    )


def _count_timer_events(history) -> tuple[int, int, int]:
    started = sum(1 for e in history.events if e.HasField("timer_started_event_attributes"))
    fired = sum(1 for e in history.events if e.HasField("timer_fired_event_attributes"))
    canceled = sum(1 for e in history.events if e.HasField("timer_canceled_event_attributes"))
    return started, fired, canceled


def test_journey_global_cap_fifo_idempotency_release_timeout_and_clean_shutdown():
    """Covers filling cap, FIFO queueing, duplicate idempotency, success/failure/timeout release, and clean shutdown."""

    async def _run():
        async with await WorkflowEnvironment.start_time_skipping() as env:
            await _register_existing_search_attributes(env.client)
            coord_id = CSC.DEFAULT_COORDINATOR_WORKFLOW_ID
            async with Worker(
                env.client,
                task_queue="plt-790-coord-q",
                workflows=[CSC.GlobalChiefSessionCapWorkflow],
            ):
                coord = await env.client.start_workflow(
                    CSC.GlobalChiefSessionCapWorkflow.run,
                    {"max_concurrent_sessions": 2, "default_lease_timeout_s": 120},
                    id=coord_id,
                    task_queue="plt-790-coord-q",
                )

                # 1. Fill global cap=2 across two families (PLT and DEN)
                r1 = await asyncio.wait_for(
                    coord.execute_update(
                        CSC.GlobalChiefSessionCapWorkflow.acquire_slot,
                        {"session_id": "PLT:PLT-1:a1", "family": "PLT", "card_key": "PLT-1"},
                    ),
                    timeout=15,
                )
                r2 = await asyncio.wait_for(
                    coord.execute_update(
                        CSC.GlobalChiefSessionCapWorkflow.acquire_slot,
                        {"session_id": "DEN:DEN-1:a1", "family": "DEN", "card_key": "DEN-1"},
                    ),
                    timeout=15,
                )
                assert r1["granted"] is True and r1["queued"] is False
                assert r2["granted"] is True and r2["queued"] is False

                # 2. Duplicate request for active session is idempotent (no double count)
                r1_dup = await asyncio.wait_for(
                    coord.execute_update(
                        CSC.GlobalChiefSessionCapWorkflow.acquire_slot,
                        {"session_id": "PLT:PLT-1:a1", "family": "PLT", "card_key": "PLT-1"},
                    ),
                    timeout=15,
                )
                assert r1_dup["granted"] is True and r1_dup["idempotent"] is True

                st = await coord.query(CSC.GlobalChiefSessionCapWorkflow.status)
                assert st["active_count"] == 2
                assert st["state"] == "at_cap"

                # 3. Third and fourth families queue durably in FIFO order (CON then OPF)
                wait_con = asyncio.create_task(
                    coord.execute_update(
                        CSC.GlobalChiefSessionCapWorkflow.acquire_slot,
                        {"session_id": "CON:CON-1:a1", "family": "CON", "card_key": "CON-1"},
                    )
                )
                for _ in range(50):
                    st = await coord.query(CSC.GlobalChiefSessionCapWorkflow.status)
                    if "CON:CON-1:a1" in st["queued_sessions"]:
                        break
                    await asyncio.sleep(0.05)
                assert st["queued_sessions"] == ["CON:CON-1:a1"]

                # Duplicate non-blocking request while queued stays deduplicated
                dup_q = await asyncio.wait_for(
                    coord.execute_update(
                        CSC.GlobalChiefSessionCapWorkflow.request_slot_update,
                        {"session_id": "CON:CON-1:a1", "family": "CON", "card_key": "CON-1"},
                    ),
                    timeout=15,
                )
                assert dup_q["status"] == "queued" and dup_q["idempotent"] is True

                wait_opf = asyncio.create_task(
                    coord.execute_update(
                        CSC.GlobalChiefSessionCapWorkflow.acquire_slot,
                        {"session_id": "OPF:OPF-1:a1", "family": "OPF", "card_key": "OPF-1"},
                    )
                )
                for _ in range(50):
                    st = await coord.query(CSC.GlobalChiefSessionCapWorkflow.status)
                    if st["queued_sessions"] == ["CON:CON-1:a1", "OPF:OPF-1:a1"]:
                        break
                    await asyncio.sleep(0.05)
                assert st["queued_sessions"] == ["CON:CON-1:a1", "OPF:OPF-1:a1"]
                assert not wait_con.done() and not wait_opf.done()

                # 4. Release PLT on success -> CON promoted first (FIFO) exactly once; OPF still waits
                rel1 = await asyncio.wait_for(
                    coord.execute_update(
                        CSC.GlobalChiefSessionCapWorkflow.release_slot_update,
                        {"session_id": "PLT:PLT-1:a1", "reason": "success"},
                    ),
                    timeout=15,
                )
                assert rel1["released"] is True and rel1["promoted"] == ["CON:CON-1:a1"]
                con_res = await asyncio.wait_for(wait_con, timeout=15)
                assert con_res["granted"] is True and con_res["queued"] is True
                assert not wait_opf.done()

                # Duplicate release is idempotent
                rel1_dup = await asyncio.wait_for(
                    coord.execute_update(
                        CSC.GlobalChiefSessionCapWorkflow.release_slot_update,
                        {"session_id": "PLT:PLT-1:a1", "reason": "success"},
                    ),
                    timeout=15,
                )
                assert rel1_dup["released"] is False and rel1_dup["idempotent"] is True

                # 5. Release DEN on failure -> OPF promoted next
                rel2 = await asyncio.wait_for(
                    coord.execute_update(
                        CSC.GlobalChiefSessionCapWorkflow.release_slot_update,
                        {"session_id": "DEN:DEN-1:a1", "reason": "failure"},
                    ),
                    timeout=15,
                )
                assert rel2["released"] is True and rel2["promoted"] == ["OPF:OPF-1:a1"]
                opf_res = await asyncio.wait_for(wait_opf, timeout=15)
                assert opf_res["granted"] is True and opf_res["queued"] is True

                # 6. Timeout / lease expiry releases stuck active slots and promotes queued MSF
                wait_msf = asyncio.create_task(
                    coord.execute_update(
                        CSC.GlobalChiefSessionCapWorkflow.acquire_slot,
                        {"session_id": "MSF:MSF-1:a1", "family": "MSF", "card_key": "MSF-1", "lease_timeout_s": 300},
                    )
                )
                for _ in range(50):
                    st = await coord.query(CSC.GlobalChiefSessionCapWorkflow.status)
                    if "MSF:MSF-1:a1" in st["queued_sessions"]:
                        break
                    await asyncio.sleep(0.05)
                assert "MSF:MSF-1:a1" in st["queued_sessions"]

                # Advance time-skipping clock past 120s lease timeout -> CON and OPF expire, MSF promoted
                await env.sleep(130)
                msf_res = await asyncio.wait_for(wait_msf, timeout=15)
                assert msf_res["granted"] is True
                st_after_exp = await coord.query(CSC.GlobalChiefSessionCapWorkflow.status)
                assert st_after_exp["total_expired"] >= 2
                assert st_after_exp["active_sessions"] == ["MSF:MSF-1:a1"]

                # Release MSF on cancellation
                await coord.signal(
                    CSC.GlobalChiefSessionCapWorkflow.release_slot,
                    {"session_id": "MSF:MSF-1:a1", "reason": "cancelled"},
                )
                for _ in range(50):
                    st_idle = await coord.query(CSC.GlobalChiefSessionCapWorkflow.status)
                    if st_idle["active_count"] == 0:
                        break
                    await asyncio.sleep(0.05)
                assert st_idle["active_count"] == 0 and st_idle["state"] == "idle"

                # 7. Shutdown signal -> clean stop with zero leaked timers
                await coord.signal(CSC.GlobalChiefSessionCapWorkflow.shutdown, "test_complete")
                summary = await asyncio.wait_for(coord.result(), timeout=15)
                assert summary["status"] == "stopped"
                assert summary["reason"] == "test_complete"
                assert summary["total_granted"] == 5

                hist = await coord.fetch_history()
                started, fired, canceled = _count_timer_events(hist)
                assert started == fired + canceled, f"Leaked Temporal timers: started={started}, fired={fired}, canceled={canceled}"

    asyncio.run(asyncio.wait_for(_run(), timeout=45))


def test_journey_chief_workflow_dispatch_path_enforces_global_cap_across_families_and_releases_on_error_and_cancel():
    """Integrates real ChiefWorkflow loops across PLT, DEN, CON sharing one global cap=2."""
    gate_evt = threading.Event()
    active_lock = threading.Lock()
    in_flight: list[str] = []
    max_observed = 0
    order_started: list[str] = []

    @activity.defn(name="dispatch_vm_chief_order")
    def controlled_dispatch(
        cfg_, family, order_p, card_key="", attempt_key="", conversation_id=None, task_id="", capability_tier=""
    ) -> dict:
        nonlocal max_observed
        with active_lock:
            in_flight.append(card_key)
            order_started.append(card_key)
            if len(in_flight) > max_observed:
                max_observed = len(in_flight)
        try:
            # Hold first wave until test releases the barrier
            if card_key in ("PLT-101", "DEN-101"):
                gate_evt.wait(timeout=15)
            if card_key == "DEN-101":
                return {"card_key": card_key, "status": "failed", "reason": "simulated_worker_error"}
            return {"card_key": card_key, "status": "ok"}
        finally:
            with active_lock:
                if card_key in in_flight:
                    in_flight.remove(card_key)

    async def _run():
        async with await WorkflowEnvironment.start_time_skipping() as env:
            await _register_existing_search_attributes(env.client)
            coord_id = "/plt/vm-memory/chief-session-cap/mvp-1/global-cap/v01/coordinator-chief-test"
            vm_cfg = {
                "vm_dispatch": {"enabled": True, "max_recovery_attempts": 0},
                "chief_session_cap": {
                    "enabled": True,
                    "max_concurrent_sessions": 2,
                    "coordinator_workflow_id": coord_id,
                    "slot_lease_timeout_s": 600,
                    "acquire_timeout_s": 600,
                },
            }
            ex = concurrent.futures.ThreadPoolExecutor(max_workers=6)
            async with Worker(
                env.client,
                task_queue="plt-790-chief-q",
                workflows=[CSC.GlobalChiefSessionCapWorkflow, WF.ChiefWorkflow],
                activities=[controlled_dispatch],
                activity_executor=ex,
            ):
                coord = await env.client.start_workflow(
                    CSC.GlobalChiefSessionCapWorkflow.run,
                    {"max_concurrent_sessions": 2, "default_lease_timeout_s": 600},
                    id=coord_id,
                    task_queue="plt-790-chief-q",
                )
                chiefs = {}
                for fam in ("PLT", "DEN", "CON"):
                    chiefs[fam] = await env.client.start_workflow(
                        WF.ChiefWorkflow.run,
                        {"chief": fam, "wip": 1, "vm_dispatch_cfg": vm_cfg},
                        id=f"chief-{fam}-cap-test",
                        task_queue="plt-790-chief-q",
                    )

                # Enqueue PLT-101 and DEN-101 to fill cap=2
                await chiefs["PLT"].signal(
                    "enqueue",
                    {"card_key": "PLT-101", "order_path": "orders/plt-101.md", "attempt_key": "PLT-101:1", "capability_tier": "high"},
                )
                await chiefs["DEN"].signal(
                    "enqueue",
                    {"card_key": "DEN-101", "order_path": "orders/den-101.md", "attempt_key": "DEN-101:1", "capability_tier": "high"},
                )

                for _ in range(100):
                    st = await coord.query(CSC.GlobalChiefSessionCapWorkflow.status)
                    if st["active_count"] == 2 and len(order_started) == 2:
                        break
                    await asyncio.sleep(0.05)
                assert st["active_count"] == 2
                assert max_observed == 2

                # Now enqueue CON-101 on third family -> must wait in Temporal coordinator (not started!)
                await chiefs["CON"].signal(
                    "enqueue",
                    {"card_key": "CON-101", "order_path": "orders/con-101.md", "attempt_key": "CON-101:1", "capability_tier": "high"},
                )
                for _ in range(100):
                    st = await coord.query(CSC.GlobalChiefSessionCapWorkflow.status)
                    if st["queued_count"] == 1:
                        break
                    await asyncio.sleep(0.05)
                assert st["queued_count"] == 1
                assert "CON-101" not in order_started

                # Release barrier: PLT-101 succeeds, DEN-101 fails -> both release slots -> CON-101 runs and completes
                gate_evt.set()
                for _ in range(150):
                    b_plt = await chiefs["PLT"].query("board")
                    b_den = await chiefs["DEN"].query("board")
                    b_con = await chiefs["CON"].query("board")
                    if b_plt["done"] >= 1 and b_den["done"] >= 1 and b_con["done"] >= 1:
                        break
                    await asyncio.sleep(0.05)

                assert max_observed <= 2, f"Global cap breached: max_observed={max_observed}"
                assert "CON-101" in order_started
                assert b_plt["vm_dispatches"] and b_plt["vm_dispatches"][0]["status"] == "ok"
                assert b_den["vm_dispatches"] and b_den["vm_dispatches"][0]["status"] == "failed"
                assert b_con["vm_dispatches"] and b_con["vm_dispatches"][0]["status"] == "ok"

                # Verify coordinator returned to idle with 0 active, 0 queued
                for _ in range(50):
                    st_final = await coord.query(CSC.GlobalChiefSessionCapWorkflow.status)
                    if st_final["active_count"] == 0 and st_final["queued_count"] == 0:
                        break
                    await asyncio.sleep(0.05)
                assert st_final["active_count"] == 0 and st_final["queued_count"] == 0
                assert st_final["total_granted"] == 3 and st_final["total_released"] == 3

                for h in chiefs.values():
                    await h.cancel()
                await coord.signal(CSC.GlobalChiefSessionCapWorkflow.shutdown, "chief_journey_done")
                summary = await asyncio.wait_for(coord.result(), timeout=15)
                assert summary["status"] == "stopped"
                hist = await coord.fetch_history()
                started, fired, canceled = _count_timer_events(hist)
                assert started == fired + canceled

    asyncio.run(asyncio.wait_for(_run(), timeout=55))


def test_journey_cancelled_chief_workflow_releases_held_slot_and_promotes_waiting_family():
    """Cancelling an active ChiefWorkflow releases its global slot so a waiting family starts immediately."""
    hold_evt = threading.Event()
    started_cards: list[str] = []

    @activity.defn(name="dispatch_vm_chief_order")
    def blocking_dispatch(
        cfg_, family, order_p, card_key="", attempt_key="", conversation_id=None, task_id="", capability_tier=""
    ) -> dict:
        started_cards.append(card_key)
        if card_key == "PLT-CANCEL":
            hold_evt.wait(timeout=15)
        return {"card_key": card_key, "status": "ok"}

    async def _run():
        async with await WorkflowEnvironment.start_time_skipping() as env:
            await _register_existing_search_attributes(env.client)
            coord_id = "/plt/vm-memory/chief-session-cap/mvp-1/global-cap/v01/coordinator-cancel-test"
            vm_cfg = {
                "vm_dispatch": {"enabled": True, "max_recovery_attempts": 0},
                "chief_session_cap": {
                    "enabled": True,
                    "max_concurrent_sessions": 1,
                    "coordinator_workflow_id": coord_id,
                    "slot_lease_timeout_s": 600,
                    "acquire_timeout_s": 600,
                },
            }
            ex = concurrent.futures.ThreadPoolExecutor(max_workers=4)
            async with Worker(
                env.client,
                task_queue="plt-790-cancel-q",
                workflows=[CSC.GlobalChiefSessionCapWorkflow, WF.ChiefWorkflow],
                activities=[blocking_dispatch],
                activity_executor=ex,
            ):
                coord = await env.client.start_workflow(
                    CSC.GlobalChiefSessionCapWorkflow.run,
                    {"max_concurrent_sessions": 1, "default_lease_timeout_s": 600},
                    id=coord_id,
                    task_queue="plt-790-cancel-q",
                )
                plt_chief = await env.client.start_workflow(
                    WF.ChiefWorkflow.run,
                    {"chief": "PLT", "wip": 1, "vm_dispatch_cfg": vm_cfg},
                    id="chief-PLT-cancel-test",
                    task_queue="plt-790-cancel-q",
                )
                den_chief = await env.client.start_workflow(
                    WF.ChiefWorkflow.run,
                    {"chief": "DEN", "wip": 1, "vm_dispatch_cfg": vm_cfg},
                    id="chief-DEN-cancel-test",
                    task_queue="plt-790-cancel-q",
                )

                await plt_chief.signal(
                    "enqueue",
                    {"card_key": "PLT-CANCEL", "order_path": "orders/plt-c.md", "attempt_key": "PLT-CANCEL:1", "capability_tier": "high"},
                )
                for _ in range(100):
                    st = await coord.query(CSC.GlobalChiefSessionCapWorkflow.status)
                    if st["active_count"] == 1 and "PLT-CANCEL" in started_cards:
                        break
                    await asyncio.sleep(0.05)
                assert st["active_count"] == 1

                # Queue DEN-NEXT behind PLT-CANCEL (cap=1)
                await den_chief.signal(
                    "enqueue",
                    {"card_key": "DEN-NEXT", "order_path": "orders/den-n.md", "attempt_key": "DEN-NEXT:1", "capability_tier": "high"},
                )
                for _ in range(100):
                    st = await coord.query(CSC.GlobalChiefSessionCapWorkflow.status)
                    if st["queued_count"] == 1:
                        break
                    await asyncio.sleep(0.05)
                assert st["queued_count"] == 1 and "DEN-NEXT" not in started_cards

                # Cancel PLT chief workflow -> releases slot immediately -> DEN-NEXT runs & completes!
                await plt_chief.cancel()
                hold_evt.set()
                for _ in range(150):
                    b_den = await den_chief.query("board")
                    if b_den["done"] >= 1:
                        break
                    await asyncio.sleep(0.05)
                assert b_den["vm_dispatches"] and b_den["vm_dispatches"][0]["card_key"] == "DEN-NEXT"
                assert b_den["vm_dispatches"][0]["status"] == "ok"

                await den_chief.cancel()
                await coord.signal(CSC.GlobalChiefSessionCapWorkflow.shutdown, "cancel_test_done")
                summary = await asyncio.wait_for(coord.result(), timeout=15)
                assert summary["status"] == "stopped"
                hist = await coord.fetch_history()
                started, fired, canceled = _count_timer_events(hist)
                assert started == fired + canceled

    asyncio.run(asyncio.wait_for(_run(), timeout=55))
