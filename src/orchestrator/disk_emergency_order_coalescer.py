"""Dispatch-time suppression & coalescing of pre-approved duplicate Tier 3 disk-emergency orders (PLT-759).

Stops `chief_feed.find_next_approved_order_for_family` from dispatching pre-converted, already-approved
duplicate `"Agent-host disk emergency: tier 3 cleanup ran"` order files (`98.6% before -> 95.4% after;
Runners paused until below 90%`) into new isolated Git clones:
- Detects automated Tier 3 disk-emergency `ORDERS v2` files and parses `(before_pct, after_pct,
  resume_below_pct)` deterministically (failing closed on malformed or out-of-range percentages);
- Preserves at most one primary emergency card (earliest in `.debt-dispatched`, `seen_card_keys`, or
  `orders_dir`) and suppresses all follow-on duplicate emergency orders into an atomic ledger
  (`disk-emergency-dispatch-coalesced.json`) so normal feature orders dispatch immediately;
- Respects explicit operator `released_cards` overrides and optional `disk_order_hold_path`;
- Provides deterministic `DiskEmergencyOrderCoalesceWorkflow` + hash-chained audit logging.
"""

from __future__ import annotations

import dataclasses
import datetime
import hashlib
import json
import os
import pathlib
import re
from typing import Any, Iterable, Mapping

from temporalio import activity, workflow
from temporalio.common import RetryPolicy

DISK_EMERGENCY_MARKER = "agent-host disk emergency: tier 3 cleanup ran"
GENESIS_HASH = "0" * 64

_CARD_HEADER_RE = re.compile(r"(?im)^\s*Card:\s*([A-Za-z][A-Za-z0-9]*-(\d+))")
_TELEMETRY_RE = re.compile(
    r"disk\s+used\s+([0-9]+(?:\.[0-9]+)?)%\s+before,\s*([0-9]+(?:\.[0-9]+)?)%\s+after\."
    r"(?:.*?below\s+([0-9]+(?:\.[0-9]+)?)%)?",
    re.I | re.S,
)
_EMAIL_LEAK_RE = re.compile(r"[A-Za-z0-9._%+-]+@(?:gmail|yahoo|hotmail|outlook)\.[A-Za-z]{2,}", re.I)
_SECRET_RE = re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{10,}\b|\bsk-[A-Za-z0-9]{16,}\b")


class DiskEmergencyOrderError(ValueError):
    """Raised when an emergency order file contains malformed or out-of-range disk percentages."""


def _canonical_json(obj: Any) -> str:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=True)


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def is_disk_emergency_order_text(order_text: str) -> bool:
    """Return True when an `ORDERS v2` text represents an automated Tier 3 disk emergency card."""
    return DISK_EMERGENCY_MARKER in str(order_text or "").lower()


def parse_disk_emergency_order_telemetry(order_text: str) -> dict[str, Any]:
    """Extract `card_key`, `card_number`, `before_pct`, `after_pct`, and `resume_below_pct`."""
    raw = str(order_text or "")
    cm = _CARD_HEADER_RE.search(raw)
    if not cm:
        raise DiskEmergencyOrderError("missing Card header in disk emergency order")
    tm = _TELEMETRY_RE.search(raw)
    if not tm:
        raise DiskEmergencyOrderError("missing before/after disk percentages in emergency order")

    before_pct = round(float(tm.group(1)), 2)
    after_pct = round(float(tm.group(2)), 2)
    resume_pct = round(float(tm.group(3) or 90.0), 2)
    for field_name, val in (
        ("before_pct", before_pct),
        ("after_pct", after_pct),
        ("resume_below_pct", resume_pct),
    ):
        if not (0.0 <= val <= 100.0):
            raise DiskEmergencyOrderError(f"out-of-range {field_name}={val}")

    return {
        "card_key": cm.group(1).upper(),
        "card_number": int(cm.group(2)),
        "before_pct": before_pct,
        "after_pct": after_pct,
        "resume_below_pct": resume_pct,
        "still_paused": after_pct >= resume_pct,
    }


@dataclasses.dataclass(frozen=True)
class DispatchCoalescerPolicy:
    card_id: str
    suppress_duplicate_disk_orders: bool
    disk_order_hold_path: str
    ledger_filename: str

    @classmethod
    def from_env(cls, cfg: Mapping[str, Any]) -> DispatchCoalescerPolicy:
        return cls(
            card_id=str(cfg["card_id"]),
            suppress_duplicate_disk_orders=bool(cfg["suppress_duplicate_disk_orders"]),
            disk_order_hold_path=str(cfg["disk_order_hold_path"]),
            ledger_filename=str(cfg["ledger_filename"]),
        )


class DiskEmergencyOrderCoalescer:
    """Suppresses and records duplicate pre-approved Tier 3 disk-emergency orders at dispatch selection."""

    def __init__(
        self,
        *,
        policy: DispatchCoalescerPolicy,
        audit_log_path: pathlib.Path | None = None,
    ) -> None:
        self._policy = policy
        self._audit_log_path = pathlib.Path(audit_log_path) if audit_log_path is not None else None

    def _append_audit(self, event: str, payload: Mapping[str, Any]) -> None:
        if self._audit_log_path is None:
            return
        self._audit_log_path.parent.mkdir(parents=True, exist_ok=True)
        prev_hash = GENESIS_HASH
        if self._audit_log_path.is_file():
            lines = [ln for ln in self._audit_log_path.read_text(encoding="utf-8").splitlines() if ln.strip()]
            if lines:
                prev_hash = str(json.loads(lines[-1])["entry_hash"])
        rec: dict[str, Any] = {"event": event, "payload": payload, "prev_hash": prev_hash}
        rec["entry_hash"] = _sha256_text(_canonical_json(rec))
        with self._audit_log_path.open("a", encoding="utf-8") as fh:
            fh.write(_canonical_json(rec) + "\n")

    def verify_audit_chain(self) -> list[str]:
        if self._audit_log_path is None or not self._audit_log_path.is_file():
            return []
        errors: list[str] = []
        expected_prev = GENESIS_HASH
        for idx, line in enumerate(self._audit_log_path.read_text(encoding="utf-8").splitlines(), start=1):
            if not line.strip():
                continue
            entry = json.loads(line)
            if entry.get("prev_hash") != expected_prev:
                errors.append(f"line {idx}: prev_hash mismatch")
            claimed = entry.get("entry_hash")
            body = {k: v for k, v in entry.items() if k != "entry_hash"}
            if _sha256_text(_canonical_json(body)) != claimed:
                errors.append(f"line {idx}: entry_hash tampered")
            expected_prev = str(claimed)
        return errors

    def _discover_emergency_orders(
        self,
        orders_dir: pathlib.Path,
        seen_card_keys: set[str],
    ) -> tuple[str | None, bool, list[tuple[int, str, pathlib.Path, dict[str, Any]]]]:
        """Return `(primary_card, prior_dispatched_exists, all_intake_emergency_orders)`."""
        dispatched_candidates: list[tuple[int, str]] = []
        disp_dir = orders_dir / ".debt-dispatched"
        if disp_dir.is_dir():
            for p in sorted(disp_dir.glob("*.md")):
                if p.name.endswith(".card.md") or p.name.startswith("._"):
                    continue
                txt = p.read_text(encoding="utf-8", errors="replace")
                if not is_disk_emergency_order_text(txt):
                    continue
                try:
                    info = parse_disk_emergency_order_telemetry(txt)
                    dispatched_candidates.append((info["card_number"], info["card_key"]))
                except DiskEmergencyOrderError:
                    continue

        intake_orders: list[tuple[int, str, pathlib.Path, dict[str, Any]]] = []
        if orders_dir.is_dir():
            for p in sorted(orders_dir.glob("*.md")):
                if p.name.endswith(".card.md") or p.name.startswith("._"):
                    continue
                txt = p.read_text(encoding="utf-8", errors="replace")
                if not is_disk_emergency_order_text(txt):
                    continue
                try:
                    info = parse_disk_emergency_order_telemetry(txt)
                except DiskEmergencyOrderError:
                    continue
                intake_orders.append((info["card_number"], info["card_key"], p, info))
                if info["card_key"] in seen_card_keys:
                    dispatched_candidates.append((info["card_number"], info["card_key"]))

        intake_orders.sort(key=lambda row: row[0])
        if dispatched_candidates:
            dispatched_candidates.sort(key=lambda item: item[0])
            return dispatched_candidates[0][1], True, intake_orders
        if intake_orders:
            return intake_orders[0][1], False, intake_orders
        return None, False, []

    def _record_suppressed(
        self,
        orders_dir: pathlib.Path,
        *,
        primary_card: str,
        card_key: str,
        order_filename: str,
        telemetry: Mapping[str, Any],
    ) -> bool:
        ledger_path = orders_dir / self._policy.ledger_filename
        existing: dict[str, Any] = {}
        if ledger_path.is_file():
            try:
                existing = json.loads(ledger_path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                existing = {}
        suppressed = dict(existing.get("suppressed") or {})
        is_new = card_key not in suppressed
        if is_new:
            suppressed[card_key] = {
                "order_file": order_filename,
                "before_pct": telemetry["before_pct"],
                "after_pct": telemetry["after_pct"],
                "resume_below_pct": telemetry["resume_below_pct"],
                "still_paused": telemetry["still_paused"],
            }
            payload = {"primary_card": primary_card, "suppressed": suppressed}
            tmp = ledger_path.with_suffix(".tmp")
            tmp.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8")
            os.replace(tmp, ledger_path)
            self._append_audit(
                "suppressed_duplicate_emergency_order",
                {"primary_card": primary_card, "suppressed_card": card_key},
            )
        return is_new

    def should_suppress_order(
        self,
        order_path: pathlib.Path,
        order_text: str,
        *,
        orders_dir: pathlib.Path,
        seen_card_keys: Iterable[str],
        released_cards: Iterable[str],
    ) -> tuple[bool, dict[str, Any]]:
        if not self._policy.suppress_duplicate_disk_orders or not is_disk_emergency_order_text(order_text):
            return False, {"reason": "not_emergency_or_disabled"}

        telemetry = parse_disk_emergency_order_telemetry(order_text)
        card_u = telemetry["card_key"]
        released_u = {str(c).strip().upper() for c in released_cards if str(c).strip()}
        if card_u in released_u:
            return False, {"reason": "operator_released", "card_key": card_u}

        if self._policy.disk_order_hold_path and pathlib.Path(self._policy.disk_order_hold_path).is_file():
            return True, {"reason": "disk_hold_active", "card_key": card_u}

        seen_u = {str(c).strip().upper() for c in seen_card_keys if str(c).strip()}
        primary_card, prior_dispatched, _ = self._discover_emergency_orders(orders_dir, seen_u)
        if primary_card is None:
            return False, {"reason": "primary_order", "card_key": card_u}

        if prior_dispatched or card_u != primary_card:
            self._record_suppressed(
                orders_dir,
                primary_card=primary_card,
                card_key=card_u,
                order_filename=order_path.name,
                telemetry=telemetry,
            )
            return True, {"reason": "duplicate_emergency_coalesced", "primary_card": primary_card, "card_key": card_u}

        return False, {"reason": "primary_order", "card_key": card_u}

    def reconcile_orders_dir(
        self,
        orders_dir: pathlib.Path,
        *,
        seen_card_keys: Iterable[str] = (),
    ) -> dict[str, Any]:
        seen_u = {str(c).strip().upper() for c in seen_card_keys if str(c).strip()}
        primary_card, prior_dispatched, intake_orders = self._discover_emergency_orders(orders_dir, seen_u)
        suppressed_cards: list[str] = []
        newly_recorded = 0
        if primary_card is not None:
            for _num, ck, path, info in intake_orders:
                if prior_dispatched or ck != primary_card:
                    suppressed_cards.append(ck)
                    if self._record_suppressed(
                        orders_dir,
                        primary_card=primary_card,
                        card_key=ck,
                        order_filename=path.name,
                        telemetry=info,
                    ):
                        newly_recorded += 1
        self._append_audit(
            "reconciled_emergency_orders_dir",
            {
                "primary_card": primary_card or "",
                "suppressed_count": len(suppressed_cards),
                "newly_recorded": newly_recorded,
            },
        )
        return {
            "ok": True,
            "primary_card": primary_card,
            "suppressed_cards": suppressed_cards,
            "newly_recorded": newly_recorded,
        }


class DiskEmergencyOrderCoalesceActivities:
    """Temporal activity wrapper for batch intake emergency-order reconciliation."""

    def __init__(self, coalescer: DiskEmergencyOrderCoalescer) -> None:
        self._coalescer = coalescer

    @activity.defn(name="reconcile_queued_emergency_orders")
    async def reconcile_queued_emergency_orders(self, payload: dict[str, Any]) -> dict[str, Any]:
        orders_dir = pathlib.Path(str(payload["orders_dir"]))
        seen = [str(x) for x in (payload.get("seen_card_keys") or [])]
        return self._coalescer.reconcile_orders_dir(orders_dir, seen_card_keys=seen)


@workflow.defn(name="DiskEmergencyOrderCoalesceWorkflow")
class DiskEmergencyOrderCoalesceWorkflow:
    """Deterministic Temporal workflow reconciling duplicate disk-emergency orders in intake."""

    @workflow.run
    async def run(self, payload: dict[str, Any]) -> dict[str, Any]:
        retry_policy = RetryPolicy(
            initial_interval=datetime.timedelta(seconds=1),
            backoff_coefficient=2.0,
            maximum_interval=datetime.timedelta(seconds=15),
            maximum_attempts=2,
        )
        return await workflow.execute_activity(
            "reconcile_queued_emergency_orders",
            payload,
            start_to_close_timeout=datetime.timedelta(seconds=60),
            retry_policy=retry_policy,
        )


REQUIRED_DOSSIER_MARKERS = (
    "PLT-759",
    "98.6%",
    "95.4%",
    "90%",
    "find_next_approved_order_for_family",
    "DiskEmergencyOrderCoalescer",
    "DiskEmergencyOrderCoalesceWorkflow",
    "disk-emergency-dispatch-coalesced.json",
    "disk_emergency_dispatch_coalescer_env",
)


def validate_dispatch_coalescer_dossier_markdown(markdown_text: str) -> list[str]:
    """Validate canonical PLT-759 dossier completeness and strict anonymity."""
    errors: list[str] = []
    for marker in REQUIRED_DOSSIER_MARKERS:
        if marker not in markdown_text:
            errors.append(f"missing required dossier marker: {marker}")
    if _EMAIL_LEAK_RE.search(markdown_text):
        errors.append("strict anonymity violation: personal email detected")
    if "/Users/" in markdown_text or "/home/" in markdown_text:
        errors.append("strict anonymity violation: host path detected")
    if _SECRET_RE.search(markdown_text):
        errors.append("secret leak violation: token-like pattern detected")
    return errors
