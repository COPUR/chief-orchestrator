"""ORCH-26: Area-tagged mistake memory and bounded decision-time retrieval (context only)."""
from __future__ import annotations

import json
import os
import pathlib
import re

from . import masking, rbac

_TOKEN_RE = re.compile(r"[a-z0-9_]{3,}")


def _lesson_id(card_key: str, kind: str, idx: int) -> str:
    return f"lesson-{card_key}-{kind}-{idx}"


def _build_lessons_for_chain(chain: dict, max_chars: int) -> list[dict]:
    card = str(chain.get("card_key") or "unknown")
    chain_areas = list(chain.get("area_tags") or [])
    closed_label = chain.get("final_label") if chain.get("loop_closed") else None
    lessons: list[dict] = []

    if chain.get("loop_closed") and closed_label == "negative":
        lessons.append(
            {
                "lesson_id": _lesson_id(card, "closed_negative", 0),
                "kind": "closed_negative",
                "area_tags": chain_areas,
                "final_label": closed_label,
                "summary": masking.mask_text(f"Card {card} ended {chain.get('later_outcome') or 'negative'}")[:max_chars],
                "evidence_ref": {"card_key": card, "later_outcome": chain.get("later_outcome") or "negative"},
            }
        )

    for idx, sig in enumerate(chain.get("trace_signals") or []):
        status = str(sig.get("status") or sig.get("verdict") or "").upper()
        if status in ("FAILURE", "FAILED", "REQUEST_CHANGES", "REVERTED", "REOPENED"):
            lessons.append(
                {
                    "lesson_id": _lesson_id(card, "trace", idx),
                    "kind": "trace_failure",
                    "area_tags": chain_areas,
                    "final_label": closed_label,
                    "summary": masking.mask_text(str(sig.get("summary") or status))[:max_chars],
                    "evidence_ref": {"card_key": card, "trace_kind": sig.get("kind"), "status": status},
                }
            )

    for idx, step in enumerate(chain.get("subagent_steps") or []):
        if str(step.get("status") or "").lower() == "rejected":
            step_areas = list(step.get("area_tags") or chain_areas)
            redo = step.get("redo_summary") or ""
            msg = f"Rejected: {step.get('summary') or ''} -> Fix: {redo}" if redo else str(step.get("summary") or "")
            lessons.append(
                {
                    "lesson_id": _lesson_id(card, "subagent", idx),
                    "kind": "subagent_rejection",
                    "area_tags": step_areas,
                    "final_label": closed_label,
                    "summary": masking.mask_text(msg)[:max_chars],
                    "evidence_ref": {"card_key": card, "conversation_id": step.get("conversation_id")},
                }
            )
    return lessons


def update_mistake_memory(
    cfg: dict,
    chains: list[dict],
    *,
    actor: dict | None,
    training_skipped: bool = False,
) -> dict:
    """Update area-tagged mistake memory atomically (runs nightly even when training is skipped)."""
    rbac.require_role(actor, "pipeline.collect")
    mm = cfg["decision_pipeline"]["mistake_memory"]
    max_chars = int(mm["max_lesson_chars"])
    store_p = pathlib.Path(mm["store_file"])

    existing: dict[str, dict] = {}
    reads = 0
    if store_p.exists():
        reads = 1
        with store_p.open("r", encoding="utf-8") as fh:
            for line in fh:
                s = line.strip()
                if s:
                    row = json.loads(s)
                    existing[row["lesson_id"]] = row

    written = 0
    for ch in chains:
        for ls in _build_lessons_for_chain(ch, max_chars):
            existing[ls["lesson_id"]] = ls
            written += 1

    store_p.parent.mkdir(parents=True, exist_ok=True)
    tmp_p = store_p.with_suffix(".tmp")
    with tmp_p.open("w", encoding="utf-8") as fh:
        for row in existing.values():
            fh.write(json.dumps(row, sort_keys=True, ensure_ascii=False) + "\n")
    os.replace(tmp_p, store_p)

    return {
        "status": "ok",
        "store_file": str(store_p),
        "training_skipped": bool(training_skipped),
        "lessons_written": written,
        "total_lessons": len(existing),
        "io_metrics": {"reads": reads, "writes": 1, "network_calls": 0},
    }


def retrieve_lessons(
    cfg: dict,
    *,
    area: str,
    query_text: str = "",
    actor: dict | None = None,
) -> dict:
    """Retrieve bounded top-k lessons filtered strictly by area with no fs scans."""
    rbac.require_role(actor, "decision.advise")
    mm = cfg["decision_pipeline"]["mistake_memory"]
    store_p = pathlib.Path(mm["store_file"])
    top_k = int(mm["top_k"])
    max_chars = int(mm["max_lesson_chars"])
    if not store_p.exists():
        return {"status": "ok", "lessons": [], "io_metrics": {"reads": 0, "writes": 0, "network_calls": 0}}

    q_tokens = set(_TOKEN_RE.findall(query_text.lower()))
    scored: list[tuple[int, int, dict]] = []
    with store_p.open("r", encoding="utf-8") as fh:
        for idx, line in enumerate(fh):
            s = line.strip()
            if not s:
                continue
            row = json.loads(s)
            if area not in (row.get("area_tags") or []):
                continue
            r_tokens = set(_TOKEN_RE.findall(str(row.get("summary") or "").lower()))
            overlap = len(q_tokens & r_tokens)
            item = dict(row)
            item["summary"] = str(item.get("summary") or "")[:max_chars]
            scored.append((overlap, idx, item))

    scored.sort(key=lambda t: (-t[0], -t[1]))
    top = [t[2] for t in scored[:top_k]]
    return {"status": "ok", "lessons": top, "io_metrics": {"reads": 1, "writes": 0, "network_calls": 0}}


def evaluate_retrieval_relevance(cfg: dict, queries: list[dict], *, actor: dict | None) -> dict:
    """Compute share of fixture queries that retrieve at least one matching-area lesson."""
    rbac.require_role(actor, "decision.advise")
    hits = 0
    for q in queries:
        res = retrieve_lessons(cfg, area=q["area"], query_text=q.get("query") or "", actor=actor)
        if any(q["area"] in (ls.get("area_tags") or []) for ls in res["lessons"]):
            hits += 1
    total = len(queries) or 1
    return {"status": "ok", "metrics": {"retrieval_relevance": round(hits / total, 4)}}
