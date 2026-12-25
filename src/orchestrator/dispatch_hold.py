"""Garbage collector dispatch-hold gate for chief-orchestrator.

Trace: UC-PLT-DISPATCH-HOLD / FS-PLT-ORCHESTRATOR-RESILIENCE / FEAT-PLT-GC-DISPATCH-HOLD (PLT-201).
"""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import logging
import os
from typing import Any, Callable, Mapping

logger = logging.getLogger(__name__)

GC_DISPATCH_HOLD_ENV_VAR = "GC_DISPATCH_HOLD_FLAG"
GC_DISPATCH_HOLD_LOGICAL_NAME = "gc-dispatch-hold"
TSI_TZ = timezone(timedelta(hours=3), name="TSI")


@dataclass(frozen=True)
class DispatchHoldStatus:
    held: bool
    readable: bool
    logical_name: str = GC_DISPATCH_HOLD_LOGICAL_NAME


def _format_tsi(now_utc: datetime) -> str:
    if now_utc.tzinfo is None:
        now_utc = now_utc.replace(tzinfo=timezone.utc)
    return now_utc.astimezone(TSI_TZ).strftime("%Y-%m-%d %H:%M:%S TSI")


def probe_gc_dispatch_hold(env: Mapping[str, str] | None = None) -> DispatchHoldStatus:
    """Probe the configured GC dispatch-hold flag using os.stat (never silent os.path.exists)."""
    source = os.environ if env is None else env
    flag_path = (source.get(GC_DISPATCH_HOLD_ENV_VAR) or "").strip()
    if not flag_path:
        logger.warning(
            "%s flag env var %s is not configured; treating dispatch as not held",
            GC_DISPATCH_HOLD_LOGICAL_NAME,
            GC_DISPATCH_HOLD_ENV_VAR,
        )
        return DispatchHoldStatus(held=False, readable=False)

    try:
        os.stat(flag_path)
    except FileNotFoundError:
        return DispatchHoldStatus(held=False, readable=True)
    except PermissionError:
        logger.warning(
            "%s flag is unreadable (PermissionError); treating dispatch as not held",
            GC_DISPATCH_HOLD_LOGICAL_NAME,
        )
        return DispatchHoldStatus(held=False, readable=False)

    return DispatchHoldStatus(held=True, readable=True)


class DispatchHoldGate:
    """Queue-preserving dispatch-hold gate with one Kaneo comment per hold and per release."""

    def __init__(
        self,
        *,
        comment_sink: Callable[[str, str], Any],
        dispatcher: Callable[[str], Any],
        wip_limit: int = 1,
        clock: Callable[[], datetime] | None = None,
        env: Mapping[str, str] | None = None,
    ) -> None:
        self._comment_sink = comment_sink
        self._dispatcher = dispatcher
        self._wip_limit = max(1, int(wip_limit))
        self._clock = clock or (lambda: datetime.now(timezone.utc))
        self._env = env

        self.queued: deque[str] = deque()
        self.in_flight: set[str] = set()
        self.failed: list[str] = []
        self.is_held: bool = False
        self._held_comment_card: str | None = None

    def enqueue(self, card: str) -> None:
        self.queued.append(card)

    def complete(self, card: str) -> None:
        self.in_flight.discard(card)

    def tick(self) -> list[str]:
        status = probe_gc_dispatch_hold(self._env)
        now_tsi = _format_tsi(self._clock())

        if status.held:
            if not self.is_held:
                self.is_held = True
                target_card = self.queued[0] if self.queued else None
                self._held_comment_card = target_card
                if target_card is not None:
                    self._comment_sink(
                        target_card,
                        f"Dispatch held by {GC_DISPATCH_HOLD_LOGICAL_NAME} at {now_tsi}",
                    )
            return []

        if self.is_held:
            self.is_held = False
            release_card = self._held_comment_card or (self.queued[0] if self.queued else None)
            self._held_comment_card = None
            if release_card is not None:
                self._comment_sink(
                    release_card,
                    f"Dispatch released by {GC_DISPATCH_HOLD_LOGICAL_NAME} at {now_tsi}",
                )

        started: list[str] = []
        while self.queued and len(self.in_flight) < self._wip_limit:
            card = self.queued.popleft()
            self.in_flight.add(card)
            self._dispatcher(card)
            started.append(card)
        return started
