"""PLT-790 (piece 1 of 3 replacing PLT-749): Temporal-native global chief session concurrency cap.

Enforces ONE global concurrent chief session cap across all families using Temporal workflow state,
signals, updates, queries, and bounded lease timeouts. Strictly Temporal-native with no external
cache, no external brokers, and no new runtime dependencies. Uses only already-registered Temporal
search attributes (Program, CardState, Chief) so no workflow task ever hangs on unregistered search
attributes.
"""

from __future__ import annotations

import asyncio
from datetime import timedelta
import logging
from typing import Any

from temporalio import workflow
from temporalio.common import SearchAttributeKey, WorkflowIDConflictPolicy
from temporalio.exceptions import WorkflowAlreadyStartedError

LOG = logging.getLogger("orchestrator.chief_session_cap")

DEFAULT_COORDINATOR_WORKFLOW_ID = "/plt/vm-memory/chief-session-cap/mvp-1/global-cap/v01/coordinator"
DEFAULT_TASK_QUEUE = "chief-plt"
DEFAULT_MAX_CONCURRENT_SESSIONS = 3
DEFAULT_SLOT_LEASE_TIMEOUT_S = 3600
DEFAULT_ACQUIRE_TIMEOUT_S = 3600
DEFAULT_MAX_OPS_BEFORE_CONTINUE_AS_NEW = 500
_RELEASE_HISTORY_LIMIT = 100

# Reuse ONLY search attributes already registered in live agentops and acctemporal.SEARCH_ATTRIBUTES.
PROGRAM_SA = SearchAttributeKey.for_keyword("Program")
CARD_STATE_SA = SearchAttributeKey.for_keyword("CardState")
CHIEF_SA = SearchAttributeKey.for_keyword("Chief")
REGISTERED_SEARCH_ATTRIBUTE_KEYS = (PROGRAM_SA, CARD_STATE_SA, CHIEF_SA)


def make_session_id(family: str, card_key: str, attempt_key: str = "", sequence: int = 0) -> str:
    """Build a deterministic, unique session identifier for a chief dispatch attempt."""
    fam = str(family or "UNKNOWN").strip().upper() or "UNKNOWN"
    card = str(card_key or "card").strip() or "card"
    att = str(attempt_key or "").strip()
    suffix = att if att else f"seq-{int(sequence)}"
    return f"{fam}:{card}:{suffix}"


def _validate_request_payload(req: dict[str, Any]) -> None:
    if not isinstance(req, dict):
        raise ValueError("slot request must be a mapping")
    session_id = str(req.get("session_id") or "").strip()
    family = str(req.get("family") or "").strip()
    if not session_id:
        raise ValueError("session_id is required")
    if not family:
        raise ValueError("family is required")
    if "lease_timeout_s" in req and req["lease_timeout_s"] is not None:
        if isinstance(req["lease_timeout_s"], bool) or int(req["lease_timeout_s"]) < 1:
            raise ValueError("lease_timeout_s must be an integer >= 1")
    if "wait_timeout_s" in req and req["wait_timeout_s"] is not None:
        if isinstance(req["wait_timeout_s"], bool) or int(req["wait_timeout_s"]) < 1:
            raise ValueError("wait_timeout_s must be an integer >= 1")


def _validate_release_payload(req: dict[str, Any]) -> None:
    if not isinstance(req, dict):
        raise ValueError("release payload must be a mapping")
    if not str(req.get("session_id") or "").strip():
        raise ValueError("session_id is required")


@workflow.defn(name="GlobalChiefSessionCapWorkflow")
class GlobalChiefSessionCapWorkflow:
    """Singleton Temporal coordinator enforcing one global concurrent chief session cap across families."""

    def __init__(self) -> None:
        self.max_concurrent_sessions: int = DEFAULT_MAX_CONCURRENT_SESSIONS
        self.default_lease_timeout_s: int = DEFAULT_SLOT_LEASE_TIMEOUT_S
        self.max_ops_before_continue_as_new: int = DEFAULT_MAX_OPS_BEFORE_CONTINUE_AS_NEW
        self.active: dict[str, dict[str, Any]] = {}
        self.wait_queue: list[dict[str, Any]] = []
        self.released_history: list[dict[str, Any]] = []
        self.shutdown_requested: bool = False
        self.shutdown_reason: str = ""
        self.total_granted: int = 0
        self.total_released: int = 0
        self.total_expired: int = 0
        self.ops_since_continue_as_new: int = 0
        self._state_version: int = 0
        self._last_sa_state: str = ""
        self._pending_signals: list[tuple[str, str, dict[str, Any]]] = []
        self._active_update_waiters: int = 0

    def _now_s(self) -> float:
        return workflow.now().timestamp()

    def _card_state(self) -> str:
        if self.shutdown_requested:
            return "stopped"
        if len(self.active) >= self.max_concurrent_sessions:
            return "at_cap"
        if self.active:
            return "active"
        return "idle"

    def _upsert_visibility(self, *, force: bool = False) -> None:
        state = self._card_state()
        if force or state != self._last_sa_state:
            workflow.upsert_search_attributes(
                [
                    PROGRAM_SA.value_set("chief-session-cap"),
                    CHIEF_SA.value_set("GLOBAL"),
                    CARD_STATE_SA.value_set(state),
                ]
            )
            self._last_sa_state = state
        workflow.upsert_memo(
            {
                "chief_session_cap": {
                    "state": state,
                    "cap": self.max_concurrent_sessions,
                    "active_count": len(self.active),
                    "queued_count": len(self.wait_queue),
                    "total_granted": self.total_granted,
                    "total_released": self.total_released,
                    "total_expired": self.total_expired,
                }
            }
        )

    def _record_release(self, session_id: str, family: str, reason: str, was: str) -> None:
        self.released_history.append(
            {
                "session_id": session_id,
                "family": family,
                "reason": str(reason or "released"),
                "was": was,
                "released_at_s": self._now_s(),
            }
        )
        if len(self.released_history) > _RELEASE_HISTORY_LIMIT:
            self.released_history = self.released_history[-_RELEASE_HISTORY_LIMIT:]

    def _queue_position(self, session_id: str) -> int:
        for idx, item in enumerate(self.wait_queue, start=1):
            if item["session_id"] == session_id:
                return idx
        return 0

    def _grant_entry(self, entry: dict[str, Any], *, from_queue: bool) -> dict[str, Any]:
        now_s = self._now_s()
        lease_s = max(1, int(entry.get("lease_timeout_s") or self.default_lease_timeout_s))
        record = {
            "session_id": entry["session_id"],
            "family": entry["family"],
            "card_key": entry.get("card_key", ""),
            "caller_workflow_id": entry.get("caller_workflow_id", ""),
            "granted_at_s": now_s,
            "lease_timeout_s": lease_s,
            "lease_expires_at_s": now_s + lease_s,
            "from_queue": from_queue,
        }
        self.active[entry["session_id"]] = record
        self.total_granted += 1
        self.ops_since_continue_as_new += 1
        caller_wf_id = record["caller_workflow_id"]
        if caller_wf_id:
            self._pending_signals.append(
                (
                    caller_wf_id,
                    "session_slot_granted",
                    {
                        "session_id": record["session_id"],
                        "family": record["family"],
                        "card_key": record["card_key"],
                        "cap": self.max_concurrent_sessions,
                        "from_queue": from_queue,
                        "lease_timeout_s": lease_s,
                    },
                )
            )
        return record

    def _promote_waiters(self) -> list[str]:
        promoted: list[str] = []
        while (
            not self.shutdown_requested
            and len(self.active) < self.max_concurrent_sessions
            and self.wait_queue
        ):
            nxt = self.wait_queue.pop(0)
            if nxt["session_id"] in self.active:
                continue
            self._grant_entry(nxt, from_queue=True)
            promoted.append(nxt["session_id"])
        return promoted

    def _reap_expired_leases(self) -> list[str]:
        now_s = self._now_s()
        expired_ids = [
            sid
            for sid, rec in self.active.items()
            if float(rec.get("lease_expires_at_s", 0.0)) <= now_s
        ]
        if not expired_ids:
            return []
        for sid in expired_ids:
            rec = self.active.pop(sid)
            self.total_released += 1
            self.total_expired += 1
            self.ops_since_continue_as_new += 1
            self._record_release(sid, rec.get("family", ""), "timeout", "active")
        self._promote_waiters()
        self._state_version += 1
        self._upsert_visibility()
        return expired_ids

    def _handle_request(self, req: dict[str, Any]) -> dict[str, Any]:
        self._reap_expired_leases()
        session_id = str(req["session_id"]).strip()
        family = str(req["family"]).strip()
        card_key = str(req.get("card_key") or "").strip()
        caller_wf_id = str(req.get("caller_workflow_id") or "").strip()
        lease_s = max(1, int(req.get("lease_timeout_s") or self.default_lease_timeout_s))

        if session_id in self.active:
            rec = self.active[session_id]
            if caller_wf_id:
                self._pending_signals.append(
                    (
                        caller_wf_id,
                        "session_slot_granted",
                        {
                            "session_id": session_id,
                            "family": rec["family"],
                            "card_key": rec.get("card_key", ""),
                            "cap": self.max_concurrent_sessions,
                            "from_queue": bool(rec.get("from_queue")),
                            "idempotent": True,
                            "lease_timeout_s": int(rec["lease_timeout_s"]),
                        },
                    )
                )
            return {
                "granted": True,
                "status": "granted",
                "queued": False,
                "idempotent": True,
                "session_id": session_id,
                "family": rec["family"],
                "position": 0,
                "active_count": len(self.active),
                "queued_count": len(self.wait_queue),
                "cap": self.max_concurrent_sessions,
            }

        pos = self._queue_position(session_id)
        if pos > 0:
            return {
                "granted": False,
                "status": "queued",
                "queued": True,
                "idempotent": True,
                "session_id": session_id,
                "family": family,
                "position": pos,
                "active_count": len(self.active),
                "queued_count": len(self.wait_queue),
                "cap": self.max_concurrent_sessions,
            }

        if self.shutdown_requested:
            if caller_wf_id:
                self._pending_signals.append(
                    (
                        caller_wf_id,
                        "session_slot_rejected",
                        {"session_id": session_id, "reason": "coordinator_shutdown"},
                    )
                )
            return {
                "granted": False,
                "status": "rejected",
                "queued": False,
                "idempotent": False,
                "reason": "coordinator_shutdown",
                "session_id": session_id,
                "family": family,
                "position": 0,
                "active_count": len(self.active),
                "queued_count": len(self.wait_queue),
                "cap": self.max_concurrent_sessions,
            }

        entry = {
            "session_id": session_id,
            "family": family,
            "card_key": card_key,
            "caller_workflow_id": caller_wf_id,
            "lease_timeout_s": lease_s,
            "enqueued_at_s": self._now_s(),
        }
        if len(self.active) < self.max_concurrent_sessions and not self.wait_queue:
            self._grant_entry(entry, from_queue=False)
            self._state_version += 1
            self._upsert_visibility()
            return {
                "granted": True,
                "status": "granted",
                "queued": False,
                "idempotent": False,
                "session_id": session_id,
                "family": family,
                "position": 0,
                "active_count": len(self.active),
                "queued_count": len(self.wait_queue),
                "cap": self.max_concurrent_sessions,
            }

        self.wait_queue.append(entry)
        self.ops_since_continue_as_new += 1
        self._state_version += 1
        self._upsert_visibility()
        return {
            "granted": False,
            "status": "queued",
            "queued": True,
            "idempotent": False,
            "session_id": session_id,
            "family": family,
            "position": len(self.wait_queue),
            "active_count": len(self.active),
            "queued_count": len(self.wait_queue),
            "cap": self.max_concurrent_sessions,
        }

    def _handle_release(self, session_id: str, reason: str = "success") -> dict[str, Any]:
        self._reap_expired_leases()
        sid = str(session_id or "").strip()
        if not sid:
            return {
                "released": False,
                "idempotent": True,
                "was": "none",
                "promoted": [],
                "active_count": len(self.active),
                "queued_count": len(self.wait_queue),
                "cap": self.max_concurrent_sessions,
            }

        if sid in self.active:
            rec = self.active.pop(sid)
            self.total_released += 1
            self.ops_since_continue_as_new += 1
            self._record_release(sid, rec.get("family", ""), reason, "active")
            promoted = self._promote_waiters()
            self._state_version += 1
            self._upsert_visibility()
            return {
                "released": True,
                "idempotent": False,
                "was": "active",
                "reason": str(reason or "success"),
                "promoted": promoted,
                "active_count": len(self.active),
                "queued_count": len(self.wait_queue),
                "cap": self.max_concurrent_sessions,
            }

        for idx, item in enumerate(self.wait_queue):
            if item["session_id"] == sid:
                removed = self.wait_queue.pop(idx)
                self.ops_since_continue_as_new += 1
                self._record_release(sid, removed.get("family", ""), reason, "queued")
                self._state_version += 1
                self._upsert_visibility()
                return {
                    "released": True,
                    "idempotent": False,
                    "was": "queued",
                    "reason": str(reason or "cancelled"),
                    "promoted": [],
                    "active_count": len(self.active),
                    "queued_count": len(self.wait_queue),
                    "cap": self.max_concurrent_sessions,
                }

        return {
            "released": False,
            "idempotent": True,
            "was": "none",
            "promoted": [],
            "active_count": len(self.active),
            "queued_count": len(self.wait_queue),
            "cap": self.max_concurrent_sessions,
        }

    # -------- Signals

    @workflow.signal
    def request_slot(self, req: dict[str, Any]) -> None:
        if not isinstance(req, dict):
            return
        if not str(req.get("session_id") or "").strip() or not str(req.get("family") or "").strip():
            return
        self._handle_request(req)

    @workflow.signal
    def release_slot(self, req: dict[str, Any]) -> None:
        if not isinstance(req, dict):
            return
        self._handle_release(str(req.get("session_id") or ""), str(req.get("reason") or "success"))

    @workflow.signal
    def update_cap(self, new_cap: int) -> None:
        parsed = int(new_cap)
        if parsed < 1:
            return
        self.max_concurrent_sessions = parsed
        self._promote_waiters()
        self._state_version += 1
        self._upsert_visibility()

    @workflow.signal
    def shutdown(self, reason: str = "requested") -> None:
        self.shutdown_requested = True
        self.shutdown_reason = str(reason or "requested")
        for item in self.wait_queue:
            caller_wf_id = str(item.get("caller_workflow_id") or "").strip()
            if caller_wf_id:
                self._pending_signals.append(
                    (
                        caller_wf_id,
                        "session_slot_rejected",
                        {"session_id": item["session_id"], "reason": "coordinator_shutdown"},
                    )
                )
        self._state_version += 1

    # -------- Updates

    @workflow.update
    async def request_slot_update(self, req: dict[str, Any]) -> dict[str, Any]:
        return self._handle_request(req)

    @request_slot_update.validator
    def _validate_request_slot_update(self, req: dict[str, Any]) -> None:
        _validate_request_payload(req)

    @workflow.update
    async def acquire_slot(self, req: dict[str, Any]) -> dict[str, Any]:
        initial = self._handle_request(req)
        if initial["granted"] or initial["status"] == "rejected":
            return initial

        session_id = str(req["session_id"]).strip()
        family = str(req["family"]).strip()
        raw_wait = req.get("wait_timeout_s")
        timeout = timedelta(seconds=int(raw_wait)) if raw_wait is not None else None

        self._active_update_waiters += 1
        try:
            try:
                if timeout is None:
                    await workflow.wait_condition(
                        lambda: session_id in self.active
                        or self.shutdown_requested
                        or self._queue_position(session_id) == 0
                    )
                else:
                    await workflow.wait_condition(
                        lambda: session_id in self.active
                        or self.shutdown_requested
                        or self._queue_position(session_id) == 0,
                        timeout=timeout,
                    )
            except asyncio.TimeoutError:
                self._handle_release(session_id, reason="wait_timeout")
                return {
                    "granted": False,
                    "status": "timeout",
                    "queued": True,
                    "idempotent": False,
                    "reason": "wait_timeout",
                    "session_id": session_id,
                    "family": family,
                    "position": 0,
                    "active_count": len(self.active),
                    "queued_count": len(self.wait_queue),
                    "cap": self.max_concurrent_sessions,
                }

            if session_id in self.active:
                return {
                    "granted": True,
                    "status": "granted",
                    "queued": True,
                    "idempotent": False,
                    "session_id": session_id,
                    "family": family,
                    "position": 0,
                    "active_count": len(self.active),
                    "queued_count": len(self.wait_queue),
                    "cap": self.max_concurrent_sessions,
                }

            reason = "coordinator_shutdown" if self.shutdown_requested else "removed_from_queue"
            return {
                "granted": False,
                "status": "rejected",
                "queued": True,
                "idempotent": False,
                "reason": reason,
                "session_id": session_id,
                "family": family,
                "position": 0,
                "active_count": len(self.active),
                "queued_count": len(self.wait_queue),
                "cap": self.max_concurrent_sessions,
            }
        finally:
            self._active_update_waiters -= 1
            self._state_version += 1

    @acquire_slot.validator
    def _validate_acquire_slot(self, req: dict[str, Any]) -> None:
        _validate_request_payload(req)

    @workflow.update
    async def release_slot_update(self, req: dict[str, Any]) -> dict[str, Any]:
        return self._handle_release(str(req["session_id"]), str(req.get("reason") or "success"))

    @release_slot_update.validator
    def _validate_release_slot_update(self, req: dict[str, Any]) -> None:
        _validate_release_payload(req)

    # -------- Queries (strictly read-only)

    @workflow.query
    def status(self) -> dict[str, Any]:
        return {
            "state": self._card_state(),
            "cap": self.max_concurrent_sessions,
            "active_count": len(self.active),
            "queued_count": len(self.wait_queue),
            "active_sessions": list(self.active.keys()),
            "active_details": [dict(v) for v in self.active.values()],
            "queued_sessions": [w["session_id"] for w in self.wait_queue],
            "queued_details": [dict(w) for w in self.wait_queue],
            "total_granted": self.total_granted,
            "total_released": self.total_released,
            "total_expired": self.total_expired,
            "shutdown_requested": self.shutdown_requested,
            "released_history": list(self.released_history[-20:]),
        }

    # -------- Internal lifecycle helpers

    def _init_from_input(self, cfg: dict[str, Any]) -> None:
        self.max_concurrent_sessions = max(
            1, int(cfg.get("max_concurrent_sessions") or DEFAULT_MAX_CONCURRENT_SESSIONS)
        )
        self.default_lease_timeout_s = max(
            1, int(cfg.get("default_lease_timeout_s") or DEFAULT_SLOT_LEASE_TIMEOUT_S)
        )
        self.max_ops_before_continue_as_new = max(
            10, int(cfg.get("max_ops_before_continue_as_new") or DEFAULT_MAX_OPS_BEFORE_CONTINUE_AS_NEW)
        )
        carried_active = cfg.get("active")
        if isinstance(carried_active, dict):
            self.active = {str(k): dict(v) for k, v in carried_active.items() if isinstance(v, dict)}
        carried_queue = cfg.get("wait_queue")
        if isinstance(carried_queue, list):
            self.wait_queue = [dict(v) for v in carried_queue if isinstance(v, dict)]
        carried_hist = cfg.get("released_history")
        if isinstance(carried_hist, list):
            self.released_history = [dict(v) for v in carried_hist[-_RELEASE_HISTORY_LIMIT:] if isinstance(v, dict)]
        self.total_granted = int(cfg.get("total_granted") or 0)
        self.total_released = int(cfg.get("total_released") or 0)
        self.total_expired = int(cfg.get("total_expired") or 0)

    def _carryover_state(self) -> dict[str, Any]:
        return {
            "max_concurrent_sessions": self.max_concurrent_sessions,
            "default_lease_timeout_s": self.default_lease_timeout_s,
            "max_ops_before_continue_as_new": self.max_ops_before_continue_as_new,
            "active": dict(self.active),
            "wait_queue": list(self.wait_queue),
            "released_history": list(self.released_history[-_RELEASE_HISTORY_LIMIT:]),
            "total_granted": self.total_granted,
            "total_released": self.total_released,
            "total_expired": self.total_expired,
        }

    def _next_lease_expiry_delta(self) -> timedelta | None:
        if not self.active:
            return None
        earliest = min(float(rec["lease_expires_at_s"]) for rec in self.active.values())
        remaining = earliest - self._now_s()
        return timedelta(seconds=max(0.0, remaining))

    async def _flush_pending_signals(self) -> None:
        while self._pending_signals:
            caller_wf_id, sig_name, payload = self._pending_signals.pop(0)
            try:
                handle = workflow.get_external_workflow_handle(caller_wf_id)
                await handle.signal(sig_name, payload)
            except Exception:
                # If a caller workflow disappeared before receiving a grant, release its slot immediately
                # so dead callers never occupy global session capacity until lease timeout.
                if sig_name == "session_slot_granted":
                    sid = str(payload.get("session_id") or "")
                    if sid and sid in self.active:
                        self._handle_release(sid, reason="caller_gone")

    @workflow.run
    async def run(self, cfg: dict[str, Any] | None = None) -> dict[str, Any]:
        self._init_from_input(cfg or {})
        self._upsert_visibility(force=True)
        while not self.shutdown_requested:
            await self._flush_pending_signals()
            if self._reap_expired_leases():
                await self._flush_pending_signals()
            if (
                (
                    workflow.info().is_continue_as_new_suggested()
                    or self.ops_since_continue_as_new >= self.max_ops_before_continue_as_new
                )
                and not self._pending_signals
                and self._active_update_waiters == 0
            ):
                workflow.continue_as_new(self._carryover_state())
            seen_version = self._state_version
            next_timeout = self._next_lease_expiry_delta()
            if next_timeout is None:
                await workflow.wait_condition(
                    lambda: self.shutdown_requested
                    or bool(self._pending_signals)
                    or self._state_version != seen_version
                    or workflow.info().is_continue_as_new_suggested()
                )
            else:
                try:
                    await workflow.wait_condition(
                        lambda: self.shutdown_requested
                        or bool(self._pending_signals)
                        or self._state_version != seen_version
                        or workflow.info().is_continue_as_new_suggested(),
                        timeout=next_timeout,
                    )
                except asyncio.TimeoutError:
                    pass

        await self._flush_pending_signals()
        await workflow.wait_condition(lambda: self._active_update_waiters == 0)
        self._upsert_visibility(force=True)
        return {
            "status": "stopped",
            "reason": self.shutdown_reason,
            "cap": self.max_concurrent_sessions,
            "total_granted": self.total_granted,
            "total_released": self.total_released,
            "total_expired": self.total_expired,
            "remaining_active": len(self.active),
            "remaining_queued": len(self.wait_queue),
        }


async def ensure_coordinator_started(client: Any, cfg: dict[str, Any]) -> dict[str, Any]:
    """Idempotently start the singleton GlobalChiefSessionCapWorkflow if enabled in config."""
    from . import config as C

    cap_cfg = C.chief_session_cap_cfg(cfg)
    if not cap_cfg["enabled"]:
        return {"status": "disabled", "workflow_id": cap_cfg["coordinator_workflow_id"]}

    wf_id = cap_cfg["coordinator_workflow_id"]
    task_queue = cap_cfg["task_queue"]
    payload = {
        "max_concurrent_sessions": cap_cfg["max_concurrent_sessions"],
        "default_lease_timeout_s": cap_cfg["slot_lease_timeout_s"],
    }
    try:
        await client.start_workflow(
            GlobalChiefSessionCapWorkflow.run,
            payload,
            id=wf_id,
            task_queue=task_queue,
            id_conflict_policy=WorkflowIDConflictPolicy.USE_EXISTING,
        )
        return {"status": "started", "workflow_id": wf_id, "task_queue": task_queue}
    except WorkflowAlreadyStartedError:
        return {"status": "already_running", "workflow_id": wf_id, "task_queue": task_queue}


async def startup(client: Any, cfg: dict[str, Any]) -> None:
    """Worker boot hook: ensure the singleton global chief session cap coordinator is running."""
    from . import config as C

    cap_cfg = C.chief_session_cap_cfg(cfg)
    cur_queue = str((cfg.get("worker") or {}).get("queue") or "").strip()
    if cur_queue and cur_queue != cap_cfg["task_queue"]:
        return
    try:
        res = await ensure_coordinator_started(client, cfg)
        LOG.info("global chief session cap coordinator ensured: %s", res)
    except Exception as exc:
        LOG.warning("global chief session cap coordinator ensure failed: %s", exc)
