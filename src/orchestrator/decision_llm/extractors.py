"""Read-only extractors for watch-state notes, chief transcripts, Kaneo cards, and PR reviews."""
from __future__ import annotations

import json
import pathlib


def extract_from_watch_state(path: str | pathlib.Path) -> list[dict]:
    p = pathlib.Path(path)
    if not p.exists():
        return []
    data = json.loads(p.read_text(encoding="utf-8"))
    out = []
    for k, v in data.items():
        if k.startswith("tick_note") or k in ("decisions_log", "pending_decisions_answered"):
            out.append({"source": "watch_state", "key": k, "summary": str(v)[:1000]})
    return out


def extract_from_transcript(path: str | pathlib.Path, *, limit: int = 200) -> list[dict]:
    p = pathlib.Path(path)
    if not p.exists():
        return []
    out = []
    with p.open("r", encoding="utf-8") as fh:
        for line in fh:
            if len(out) >= limit:
                break
            s = line.strip()
            if not s:
                continue
            row = json.loads(s)
            out.append({"source": "transcript", "step_index": row.get("step_index"), "summary": str(row.get("content", ""))[:1000]})
    return out


def extract_from_cards(path: str | pathlib.Path) -> list[dict]:
    p = pathlib.Path(path)
    if not p.exists():
        return []
    items = json.loads(p.read_text(encoding="utf-8"))
    return [
        {"source": "kaneo_card", "key": c.get("key"), "status": c.get("status"), "summary": str(c.get("title", ""))[:500]}
        for c in (items if isinstance(items, list) else [])
    ]


def extract_from_pr_reviews(path: str | pathlib.Path) -> list[dict]:
    p = pathlib.Path(path)
    if not p.exists():
        return []
    items = json.loads(p.read_text(encoding="utf-8"))
    return [
        {"source": "pr_review", "pr": r.get("pr"), "verdict": r.get("verdict"), "architect": r.get("architect")}
        for r in (items if isinstance(items, list) else [])
    ]


def extract_all(
    *,
    watch_state_path: str | pathlib.Path | None = None,
    transcript_paths: list[str | pathlib.Path] = (),
    cards_path: str | pathlib.Path | None = None,
    reviews_path: str | pathlib.Path | None = None,
) -> list[dict]:
    items: list[dict] = []
    if watch_state_path:
        items.extend(extract_from_watch_state(watch_state_path))
    for tp in transcript_paths:
        items.extend(extract_from_transcript(tp))
    if cards_path:
        items.extend(extract_from_cards(cards_path))
    if reviews_path:
        items.extend(extract_from_pr_reviews(reviews_path))
    return items
