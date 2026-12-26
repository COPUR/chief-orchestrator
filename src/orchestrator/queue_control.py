"""Card-keyed idempotent chief queue, per-card cancel/dequeue, and pre-dispatch Kaneo status check.

Trace:
- UC-PLT-CARD-KEYED-IDEMPOTENT-ENQUEUE / FS-PLT-INTAKE-CHIEF-QUEUE / FEAT-PLT-IDEMPOTENT-CARD-ENQUEUE (PLT-189)
- UC-PLT-108 / PLT-FS-60 / PLT-F154 (26 Dec extension)
"""

from __future__ import annotations

from typing import Any, Callable


class CardKeyedChiefQueue:
    """Single-instance-per-card chief queue with in-place SHA refresh, cancel/dequeue, and pre-dispatch status check."""

    def __init__(
        self,
        *,
        family: str,
        status_checker: Callable[[str], str] | None = None,
    ) -> None:
        self.family = family
        self._status_checker = status_checker
        self.queued: list[dict[str, Any]] = []
        self.running_cards: set[str] = set()
        self._attempts: dict[str, int] = {}
        self._audit: dict[str, list[dict[str, Any]]] = {}

    def queued_count(self, card_key: str) -> int:
        return sum(1 for item in self.queued if item.get("card_key") == card_key)

    def audit_records(self, card_key: str) -> list[dict[str, Any]]:
        return list(self._audit.get(card_key, []))

    def enqueue(self, card: dict[str, Any]) -> dict[str, Any]:
        card_key = str(card["card_key"])
        order_sha = card.get("order_sha")

        if card_key in self.running_cards:
            return {"action": "suppressed_running", "card_key": card_key}

        for idx, existing in enumerate(self.queued):
            if existing.get("card_key") == card_key:
                if existing.get("order_sha") == order_sha:
                    return {
                        "action": "noop_same_sha",
                        "card_key": card_key,
                        "attempt": existing.get("attempt", 1),
                    }
                updated = {**existing, **card, "attempt": existing.get("attempt", 1)}
                self.queued[idx] = updated
                return {
                    "action": "replaced_in_place",
                    "card_key": card_key,
                    "attempt": updated["attempt"],
                }

        attempt = self._attempts.get(card_key, 0) + 1
        self._attempts[card_key] = attempt
        entry = {**card, "attempt": attempt}
        self.queued.append(entry)
        return {"action": "enqueued", "card_key": card_key, "attempt": attempt}

    def cancel_and_dequeue(self, card_key: str, *, reason: str = "operator_cancel") -> dict[str, Any]:
        for idx, existing in enumerate(self.queued):
            if existing.get("card_key") == card_key:
                removed = self.queued.pop(idx)
                attempt = int(removed.get("attempt", 1))
                record = {
                    "card_key": card_key,
                    "attempt": attempt,
                    "status": "cancelled",
                    "reason": reason,
                }
                self._audit.setdefault(card_key, []).append(record)
                return {"action": "cancelled", "card_key": card_key, "attempt": attempt}
        return {"action": "not_queued", "card_key": card_key}

    def pop_next_for_dispatch(self) -> dict[str, Any] | None:
        while self.queued:
            candidate = self.queued.pop(0)
            card_key = str(candidate["card_key"])
            if self._status_checker is not None:
                observed = str(self._status_checker(card_key) or "").strip().lower()
                if observed != "to-do":
                    self._audit.setdefault(card_key, []).append(
                        {
                            "card_key": card_key,
                            "attempt": int(candidate.get("attempt", 1)),
                            "status": "skipped_not_todo",
                            "observed_status": observed,
                        }
                    )
                    continue
            self.running_cards.add(card_key)
            return candidate
        return None

    def mark_done(self, card_key: str) -> None:
        self.running_cards.discard(card_key)
