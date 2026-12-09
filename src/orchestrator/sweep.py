"""DEN sweep helpers (pure)."""
from __future__ import annotations
import re

CARD = re.compile(r"\bDEN-(\d+)\b", re.I)


def card_key(title: str | None, body: str | None):
    for text in (title or "", body or ""):
        m = CARD.search(text)
        if m:
            return f"DEN-{m.group(1)}"
    return None


def select_prs(prs: list, only=None, cap: int = 10) -> list:
    out = [p for p in prs if only is None or p["number"] in set(only)]
    return out[:cap]


def is_report_only(pr: int, report_only) -> bool:
    return pr in set(report_only or [])


def merge_report_only(*lists) -> list:
    return sorted({n for l in lists for n in (l or [])})
