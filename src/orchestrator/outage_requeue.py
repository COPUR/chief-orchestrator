"""Outage requeue: make cards whose dispatches failed during an outage eligible for the normal feed again.

The chief feed skips any card it has already seen (durable feed ledger, chief board history and the
dispatch idempotency store). A card that failed during an infrastructure outage therefore never returns
to the feed on its own. This module records an "outage requeue" marker for such cards in the feed ledger.
The feed then treats a pending marker as unseen and enqueues the card once with a fresh attempt key
("<card>:<order sha>:outage-requeue-<generation>"), so the dispatcher does not replay the stored failure.
Routing, the quota governor band caps and per-family concurrency are unchanged: the card flows through
the normal feed.

Cards are never requeued when they already have a successful dispatch, when they are queued or running,
or when they are listed as dropped (for example because the same work already landed through another card).

Usage (from the runtime checkout):
  python -m orchestrator.outage_requeue --cards-file FILE [--drop CARD ...] [--apply]
Without --apply the command only prints what it would do.
"""
from __future__ import annotations

import argparse
import datetime as _dt
import json
import os
import pathlib
import sys
from typing import Any, Iterable, Mapping

from .chief_feed import DurableFeedLedger

REQUEUE_TAG = ":outage-requeue-"


def _cards_from_file(path: pathlib.Path) -> list[str]:
    data = json.loads(path.read_text(encoding="utf-8"))
    rows = data.get("remaining", data) if isinstance(data, dict) else data
    cards: list[str] = []
    for row in rows or []:
        card = row.get("card") if isinstance(row, dict) else row
        card = str(card or "").strip().upper()
        if card and card not in cards:
            cards.append(card)
    return cards


def _succeeded_cards(idempotency: Mapping[str, Any]) -> set[str]:
    return {
        str(r.get("card_key") or "").strip().upper()
        for r in idempotency.values()
        if isinstance(r, Mapping) and str(r.get("status") or "").lower() in ("ok", "done", "completed")
    }


def plan_outage_requeue(
    cards: Iterable[str],
    *,
    drop: Iterable[str] = (),
    idempotency: Mapping[str, Any],
    ledger: DurableFeedLedger,
    active_cards: Iterable[str] = (),
) -> dict[str, list[str]]:
    dropped = {str(c).strip().upper() for c in drop if str(c).strip()}
    succeeded = _succeeded_cards(idempotency)
    active = {str(c).strip().upper() for c in active_cards}
    existing = {}
    if ledger.path.is_file():
        try:
            existing = json.loads(ledger.path.read_text(encoding="utf-8")).get("outage_requeue") or {}
        except (OSError, ValueError):
            existing = {}
    plan: dict[str, list[str]] = {"requeue": [], "dropped": [], "already_succeeded": [], "active": [], "already_marked": []}
    for raw in cards:
        card = str(raw).strip().upper()
        if not card:
            continue
        if card in dropped:
            plan["dropped"].append(card)
        elif card in succeeded:
            plan["already_succeeded"].append(card)
        elif card in active:
            plan["active"].append(card)
        elif card in existing:
            plan["already_marked"].append(card)
        else:
            plan["requeue"].append(card)
    return plan


def apply_outage_requeue(plan: Mapping[str, list[str]], ledger: DurableFeedLedger, *, reason: str) -> None:
    now = _dt.datetime.now(_dt.timezone(_dt.timedelta(hours=3))).isoformat(timespec="seconds")
    for card in plan.get("requeue", []):
        ledger.mark_outage_requeue(card, {"status": "pending", "generation": 1, "reason": reason, "marked_at": now})
    for card in plan.get("dropped", []):
        ledger.mark_outage_requeue(card, {"status": "dropped", "reason": reason, "marked_at": now})


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--cards-file", required=True)
    ap.add_argument("--drop", nargs="*", default=[])
    ap.add_argument("--ledger", default="")
    ap.add_argument("--idempotency", default="var/vm_dispatch/idempotency.json")
    ap.add_argument("--reason", default="dispatch outage requeue")
    ap.add_argument("--apply", action="store_true")
    args = ap.parse_args(argv)

    from . import config as _cfg

    ledger_path = args.ledger or _cfg.chief_feed_env()["ledger_path"]
    ledger = DurableFeedLedger(os.path.expanduser(str(ledger_path)))
    idem_path = pathlib.Path(os.path.expanduser(args.idempotency))
    idempotency = json.loads(idem_path.read_text(encoding="utf-8")) if idem_path.is_file() else {}
    cards = _cards_from_file(pathlib.Path(os.path.expanduser(args.cards_file)))
    plan = plan_outage_requeue(cards, drop=args.drop, idempotency=idempotency, ledger=ledger)
    if args.apply:
        apply_outage_requeue(plan, ledger, reason=args.reason)
    print(json.dumps({"applied": bool(args.apply), "cards": len(cards), **plan}, indent=1))
    return 0


if __name__ == "__main__":
    sys.exit(main())
