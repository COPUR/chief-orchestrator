"""Change-only Kaneo intake polling, rolling execution budget alarm, and bounded no-chief backoff.

Trace: UC-PLT-111 / PLT-FS-62 / PLT-F161 (PLT-226, epic PLT-224).
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
import hashlib
import json
from typing import Any, Callable, Iterable, Mapping

from temporalio import workflow


def compute_item_fingerprint(item: Mapping[str, Any]) -> str:
    """Compute a deterministic fingerprint over card identity, state, use-case mapping, and approved order revision."""
    payload = {
        "item_id": str(item.get("item_id") or item.get("card_key") or ""),
        "state": str(item.get("state") or item.get("status") or ""),
        "mapping": str(item.get("mapping") or item.get("use_case_id") or ""),
        "order_rev": str(item.get("order_rev") or item.get("order_sha") or ""),
    }
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()[:16]


class ChangeOnlyIntakePoller:
    """Tracks item fingerprints so unchanged Kaneo to-do items start zero new IntakeWorkflow executions."""

    def __init__(self, fingerprints: dict[str, str] | None = None) -> None:
        self.fingerprints: dict[str, str] = dict(fingerprints or {})

    def select_changed_items(self, items: Iterable[Mapping[str, Any]]) -> list[dict[str, Any]]:
        changed: list[dict[str, Any]] = []
        for item in items:
            item_id = str(item.get("item_id") or item.get("card_key") or "")
            fp = compute_item_fingerprint(item)
            if self.fingerprints.get(item_id) == fp:
                continue
            self.fingerprints[item_id] = fp
            changed.append({**dict(item), "fingerprint": fp})
        return changed


@dataclass(frozen=True)
class IntakeScheduleConfig:
    """Decouples the Temporal schedule interval from the Kaneo bridge poll interval."""

    schedule_interval_s: int = 1800
    bridge_poll_interval_s: int = 120

    def with_schedule_interval(self, new_schedule_interval_s: int) -> "IntakeScheduleConfig":
        return replace(self, schedule_interval_s=int(new_schedule_interval_s))


class RollingExecutionBudget:
    """Enforces a rolling-window execution cap and fires a visible alarm when breached."""

    def __init__(
        self,
        *,
        max_per_window: int = 50,
        window_seconds: int = 3600,
        alarm_sink: Callable[[dict[str, Any]], Any] | None = None,
    ) -> None:
        self.max_per_window = int(max_per_window)
        self.window_seconds = int(window_seconds)
        self._alarm_sink = alarm_sink
        self._timestamps: list[datetime] = []

    def _prune(self, now: datetime) -> None:
        cutoff = now - timedelta(seconds=self.window_seconds)
        self._timestamps = [t for t in self._timestamps if t > cutoff]

    def admit(
        self,
        items: Iterable[Mapping[str, Any]],
        *,
        now: datetime | None = None,
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        ts = now or datetime.now(timezone.utc)
        self._prune(ts)
        batch = [dict(i) for i in items]
        remaining = max(0, self.max_per_window - len(self._timestamps))
        allowed = batch[:remaining]
        blocked = batch[remaining:]
        self._timestamps.extend([ts] * len(allowed))
        if blocked and callable(self._alarm_sink):
            self._alarm_sink(
                {
                    "event": "intake_execution_budget_exceeded",
                    "threshold": self.max_per_window,
                    "attempted": len(self._timestamps) + len(blocked),
                    "blocked_count": len(blocked),
                    "window_seconds": self.window_seconds,
                }
            )
        return allowed, blocked


@dataclass(frozen=True)
class BoundedNoChiefBackoff:
    """Exponential backoff capped at a bounded total wait before ending cleanly."""

    max_wait_s: int = 1800
    initial_s: int = 60
    multiplier: float = 2.0

    def schedule_delays(self) -> list[int]:
        delays: list[int] = []
        elapsed = 0
        step = float(self.initial_s)
        while elapsed < self.max_wait_s:
            wait = min(int(step), self.max_wait_s - elapsed)
            delays.append(wait)
            elapsed += wait
            step *= self.multiplier
        return delays

    def format_timeout_notice(self, card_key: str, family: str) -> str:
        return (
            f"No healthy chief available for {family} after {self.max_wait_s}s; "
            f"stopping wait cleanly for {card_key}."
        )


@workflow.defn
class IntakeChangeOnlyWorkflow:
    """Patched intake poll workflow: poll -> fingerprint delta -> rolling budget check."""

    @workflow.run
    async def run(self, inp: dict[str, Any]) -> dict[str, Any]:
        max_per_window = int(inp.get("max_per_window", 50))
        items = await workflow.execute_activity(
            "kaneo_bridge_poll_activity",
            start_to_close_timeout=timedelta(seconds=30),
        )
        if workflow.patched("plt-226-intake-change-only-v1"):
            poller = ChangeOnlyIntakePoller(dict(inp.get("fingerprints") or {}))
            changed = poller.select_changed_items(items)
        else:
            changed = list(items)

        alarm_fired = False
        spawned: list[str] = []
        if len(changed) > max_per_window:
            alarm_fired = True
            await workflow.execute_activity(
                "execution_budget_alarm_activity",
                {"threshold": max_per_window, "attempted": len(changed)},
                start_to_close_timeout=timedelta(seconds=30),
            )
            changed = changed[:max_per_window]

        for item in changed:
            spawned.append(str(item.get("item_id") or item.get("card_key") or ""))

        return {"spawned": spawned, "alarm_fired": alarm_fired}
