"""Locked journey tests for PLT-189 + 26 Dec extension (UC-PLT-CARD-KEYED-IDEMPOTENT-ENQUEUE / UC-PLT-108).

Written first (RED on unmodified main ec3881a), chmod 444, never edited, skipped, or weakened.
"""

from __future__ import annotations

import asyncio
import importlib
import inspect
from datetime import timedelta
from typing import Any

import pytest
from temporalio import activity
from temporalio.testing import WorkflowEnvironment
from temporalio.worker import Worker

from orchestrator import workflows as W


def _load_queue_control() -> Any:
    try:
        return importlib.import_module("orchestrator.queue_control")
    except ModuleNotFoundError as exc:
        pytest.fail(f"Expected orchestrator.queue_control module: {exc}")


def test_journey_idempotent_card_enqueue_replaces_queued_sha_and_blocks_duplicate_run() -> None:
    """Card-keyed enqueue replaces queued order_sha in place, deduplicates same SHA, and suppresses running cards."""
    qc = _load_queue_control()
    queue = qc.CardKeyedChiefQueue(family="LEND")

    # 1. Enqueue ELMS-123 (sha-v1) and ELMS-124 (sha-v1)
    r1 = queue.enqueue({"card_key": "ELMS-123", "order_sha": "sha-v1", "order_path": "o1.md"})
    r2 = queue.enqueue({"card_key": "ELMS-124", "order_sha": "sha-v1", "order_path": "o2.md"})
    assert r1["action"] == "enqueued"
    assert r2["action"] == "enqueued"
    assert [c["card_key"] for c in queue.queued] == ["ELMS-123", "ELMS-124"]

    # 2. Re-approve ELMS-123 with sha-v2 while queued -> in-place replacement preserving position
    r3 = queue.enqueue({"card_key": "ELMS-123", "order_sha": "sha-v2", "order_path": "o1-v2.md"})
    assert r3["action"] == "replaced_in_place"
    assert [c["card_key"] for c in queue.queued] == ["ELMS-123", "ELMS-124"]
    assert queue.queued[0]["order_sha"] == "sha-v2"
    assert queue.queued_count("ELMS-123") == 1

    # 3. Re-enqueue ELMS-124 with same sha-v1 -> safe no-op
    r4 = queue.enqueue({"card_key": "ELMS-124", "order_sha": "sha-v1", "order_path": "o2.md"})
    assert r4["action"] == "noop_same_sha"
    assert queue.queued_count("ELMS-124") == 1

    # 4. Pop ELMS-123 to start running -> only 1 run started with sha-v2
    started = queue.pop_next_for_dispatch()
    assert started is not None
    assert started["card_key"] == "ELMS-123"
    assert started["order_sha"] == "sha-v2"
    assert "ELMS-123" in queue.running_cards

    # 5. Re-approve ELMS-123 while running -> suppressed, no duplicate queued, no second run
    r5 = queue.enqueue({"card_key": "ELMS-123", "order_sha": "sha-v3", "order_path": "o1-v3.md"})
    assert r5["action"] == "suppressed_running"
    assert queue.queued_count("ELMS-123") == 0
    assert len(queue.running_cards) == 1


def test_journey_cancel_dequeue_writes_explicit_cancelled_record() -> None:
    """Cancelling a queued card dequeues it and marks attempt 1 explicitly 'cancelled', never 'failed'."""
    qc = _load_queue_control()
    queue = qc.CardKeyedChiefQueue(family="PLT")

    enq = queue.enqueue({"card_key": "PLT-340", "order_sha": "sha-1"})
    assert enq["attempt"] == 1
    assert queue.queued_count("PLT-340") == 1

    res = queue.cancel_and_dequeue("PLT-340", reason="operator_hold")
    assert res["action"] == "cancelled"
    assert res["attempt"] == 1
    assert queue.queued_count("PLT-340") == 0

    records = queue.audit_records("PLT-340")
    assert len(records) == 1
    assert records[0]["attempt"] == 1
    assert records[0]["status"] == "cancelled"
    assert records[0]["status"] != "failed"


def test_journey_pre_dispatch_kaneo_status_check_skips_non_todo() -> None:
    """Pre-dispatch Kaneo status check skips non-'to-do' cards with 'skipped_not_todo' audit record."""
    qc = _load_queue_control()
    kaneo_status = {"PLT-341": "planned"}
    queue = qc.CardKeyedChiefQueue(
        family="PLT",
        status_checker=lambda card_key: kaneo_status.get(card_key, "to-do"),
    )

    queue.enqueue({"card_key": "PLT-341", "order_sha": "sha-1"})
    dispatched = queue.pop_next_for_dispatch()
    assert dispatched is None
    assert queue.queued_count("PLT-341") == 0
    assert "PLT-341" not in queue.running_cards

    records = queue.audit_records("PLT-341")
    assert len(records) == 1
    assert records[0]["status"] == "skipped_not_todo"
    assert records[0]["observed_status"] == "planned"


def test_journey_rerelease_runs_cleanly_with_new_attempt() -> None:
    """Re-releasing a cancelled card back to 'to-do' starts attempt 2 while attempt 1 stays 'cancelled'."""
    qc = _load_queue_control()
    kaneo_status = {"PLT-340": "to-do"}
    queue = qc.CardKeyedChiefQueue(
        family="PLT",
        status_checker=lambda card_key: kaneo_status.get(card_key, "to-do"),
    )

    queue.enqueue({"card_key": "PLT-340", "order_sha": "sha-1"})
    queue.cancel_and_dequeue("PLT-340", reason="paused")

    enq2 = queue.enqueue({"card_key": "PLT-340", "order_sha": "sha-2"})
    assert enq2["action"] == "enqueued"
    assert enq2["attempt"] == 2

    dispatched = queue.pop_next_for_dispatch()
    assert dispatched is not None
    assert dispatched["card_key"] == "PLT-340"
    assert dispatched["attempt"] == 2
    assert dispatched["order_sha"] == "sha-2"

    records = queue.audit_records("PLT-340")
    assert records[0]["attempt"] == 1 and records[0]["status"] == "cancelled"


def test_chief_workflow_uses_workflow_patched_guard() -> None:
    """ChiefWorkflow must expose cancel_and_dequeue and guard new behaviour with workflow.patched."""
    src = inspect.getsource(W.ChiefWorkflow)
    assert "workflow.patched" in src, "ChiefWorkflow must guard queue-control changes with workflow.patched"
    assert hasattr(W.ChiefWorkflow, "cancel_and_dequeue"), "ChiefWorkflow must expose cancel_and_dequeue update/signal"
