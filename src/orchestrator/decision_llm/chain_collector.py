"""ORCH-20: Streaming, read-only, compressed card-chain collector across sub-agent parent links and merge log."""
from __future__ import annotations

import gzip
import json
import os
import pathlib
import re
import sqlite3

from . import masking, rbac

_CARD_RE = re.compile(r"\b([A-Z]{2,8}-\d+)\b")
_PR_RE = re.compile(r"(?:PR\s*#|#)(\d+)\b")


def _extract_cards_and_prs(text: str) -> tuple[list[str], list[int]]:
    cards = sorted(set(_CARD_RE.findall(text or "")))
    prs = sorted({int(m) for m in _PR_RE.findall(text or "")})
    return cards, prs


def _stream_summaries(db_path: pathlib.Path) -> tuple[dict[str, dict], list[dict]]:
    if not db_path.exists():
        return {}, []
    con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    con.row_factory = sqlite3.Row
    parents: dict[str, dict] = {}
    subagents: list[dict] = []
    try:
        cur = con.execute(
            "SELECT conversation_id, parent_conversation_id, title, summary, updated_at "
            "FROM conversation_summaries ORDER BY updated_at ASC, conversation_id ASC"
        )
        for row in cur:
            item = {
                "conversation_id": str(row["conversation_id"]),
                "parent_conversation_id": row["parent_conversation_id"],
                "title": masking.mask_text(str(row["title"] or "")),
                "summary": masking.mask_text(str(row["summary"] or "")),
                "updated_at": str(row["updated_at"] or ""),
            }
            if row["parent_conversation_id"]:
                subagents.append(item)
            else:
                parents[item["conversation_id"]] = item
    finally:
        con.close()
    return parents, subagents


def _stream_merge_log(path: pathlib.Path) -> tuple[dict[str, dict], list[dict]]:
    by_card: dict[str, dict] = {}
    unjoined: list[dict] = []
    if not path.exists():
        return by_card, unjoined
    with path.open("r", encoding="utf-8") as fh:
        for line in fh:
            s = line.strip()
            if not s:
                continue
            row = json.loads(s)
            card = row.get("card") or row.get("card_key")
            if card:
                by_card[str(card)] = row
            else:
                unjoined.append(row)
    return by_card, unjoined


def collect_chains(
    cfg: dict,
    *,
    actor: dict | None,
    summaries_db: str | pathlib.Path | None = None,
    merge_log_path: str | pathlib.Path | None = None,
    cards_path: str | pathlib.Path | None = None,
) -> dict:
    """Collect and join card chains read-only into compressed JSONL.gz without mutating sources."""
    rbac.require_role(actor, "pipeline.collect")
    dp = cfg["decision_pipeline"]
    ch_cfg = dp["chain"]
    if not dp.get("enabled", True):
        return {"status": "disabled", "chains_written": 0, "new_conversations_processed": 0}

    db_p = pathlib.Path(summaries_db or ch_cfg["summaries_db"])
    ml_p = pathlib.Path(merge_log_path or ch_cfg["merge_log_path"])
    out_dir = pathlib.Path(ch_cfg["output_dir"])
    state_p = pathlib.Path(ch_cfg["state_file"])
    max_fail = int(ch_cfg["max_failure_summary_chars"])

    io = {"reads": 0, "writes": 0, "network_calls": 0}
    prev_state = {}
    if state_p.exists():
        io["reads"] += 1
        prev_state = json.loads(state_p.read_text(encoding="utf-8"))
    seen_fp: dict[str, str] = dict(prev_state.get("seen", {}))

    parents, subagents = _stream_summaries(db_p)
    io["reads"] += 1

    # Link ALL sub-agent conversations via parent_conversation_id; never guess by time
    subs_by_parent: dict[str, list[dict]] = {}
    unlinked_subagents: list[str] = []
    resolvable_subs = 0
    linked_subs = 0
    for sub in subagents:
        pid = str(sub["parent_conversation_id"])
        if pid in parents:
            resolvable_subs += 1
            linked_subs += 1
            subs_by_parent.setdefault(pid, []).append(
                {
                    "conversation_id": sub["conversation_id"],
                    "title": sub["title"],
                    "summary": sub["summary"],
                    "updated_at": sub["updated_at"],
                }
            )
        else:
            unlinked_subagents.append(sub["conversation_id"])

    by_card_merge, unjoined_rows = _stream_merge_log(ml_p)
    io["reads"] += 1

    cards_by_key: dict[str, dict] = {}
    if cards_path and pathlib.Path(cards_path).exists():
        io["reads"] += 1
        raw_cards = json.loads(pathlib.Path(cards_path).read_text(encoding="utf-8"))
        for c in (raw_cards if isinstance(raw_cards, list) else []):
            if c.get("key"):
                cards_by_key[str(c["key"])] = c

    # Incremental tracking of new/changed conversations
    new_convs = 0
    for cid, p in parents.items():
        fp = f"{p['updated_at']}:{len(p['summary'])}"
        if seen_fp.get(cid) != fp:
            new_convs += 1
            seen_fp[cid] = fp
    for s in subagents:
        cid = s["conversation_id"]
        fp = f"{s['updated_at']}:{len(s['summary'])}"
        if seen_fp.get(cid) != fp:
            new_convs += 1
            seen_fp[cid] = fp

    # Map parent conversations to cards
    convs_by_card: dict[str, list[dict]] = {}
    for cid, p in parents.items():
        found_cards, _ = _extract_cards_and_prs(f"{p['title']} {p['summary']}")
        for ck in found_cards:
            convs_by_card.setdefault(ck, []).append(p)

    all_card_keys = sorted(set(cards_by_key) | set(by_card_merge) | set(convs_by_card))
    out_dir.mkdir(parents=True, exist_ok=True)
    out_file = out_dir / ("chains.jsonl.gz" if ch_cfg.get("compressed", True) else "chains.jsonl")

    chains_written = 0
    complete_chains = 0
    cards_with_pr = 0

    if new_convs > 0 or not out_file.exists():
        tmp_file = out_file.with_suffix(out_file.suffix + ".tmp")
        opener = gzip.open if ch_cfg.get("compressed", True) else open
        with opener(tmp_file, "wt", encoding="utf-8") as fh:
            for ck in all_card_keys:
                card_meta = cards_by_key.get(ck, {})
                ml_row = by_card_merge.get(ck, {})
                parent_convs = convs_by_card.get(ck, [])
                sub_steps = []
                conv_ids = []
                chief_answers = []
                for pc in parent_convs:
                    conv_ids.append(pc["conversation_id"])
                    chief_answers.append(pc["summary"])
                    for st in subs_by_parent.get(pc["conversation_id"], []):
                        sub_steps.append(st)
                        conv_ids.append(st["conversation_id"])

                pr_num = ml_row.get("pr") or card_meta.get("pr")
                head_sha = ml_row.get("head_sha") or card_meta.get("head_sha") or ""
                fail_sum = str(card_meta.get("failure_summary") or "")[:max_fail]
                reviews = list(card_meta.get("reviews") or [])
                ci_status = str(card_meta.get("ci_status") or ("MERGED" if ml_row.get("action") == "merged" else ""))

                rec = {
                    "card_key": ck,
                    "repo": ml_row.get("repo") or card_meta.get("repo") or "",
                    "pr_number": pr_num,
                    "head_sha": head_sha,
                    "conversation_ids": conv_ids,
                    "request": masking.mask_text(str(card_meta.get("request") or card_meta.get("title") or "")),
                    "chief_answer": " | ".join(chief_answers),
                    "subagent_steps": sub_steps,
                    "reviews": reviews,
                    "ci_result": {"status": ci_status, "failure_summary": masking.mask_text(fail_sum)},
                    "later_outcome": ml_row.get("action") or card_meta.get("later_outcome") or "",
                }
                if pr_num is not None:
                    cards_with_pr += 1
                    if rec["request"] and chief_answers and (reviews or ci_status):
                        complete_chains += 1
                fh.write(json.dumps(rec, sort_keys=True, ensure_ascii=False) + "\n")
                chains_written += 1
        os.replace(tmp_file, out_file)
        io["writes"] += 1

        state_p.parent.mkdir(parents=True, exist_ok=True)
        tmp_st = state_p.with_suffix(".tmp")
        tmp_st.write_text(json.dumps({"seen": seen_fp}, sort_keys=True), encoding="utf-8")
        os.replace(tmp_st, state_p)
        io["writes"] += 1

    total_merge_rows = len(by_card_merge) + len(unjoined_rows)
    sub_rate = (linked_subs / resolvable_subs) if resolvable_subs else 1.0
    if not unlinked_subagents and subagents:
        sub_rate = 1.0
    join_rate = (len(by_card_merge) / total_merge_rows) if total_merge_rows else 1.0
    completeness = (complete_chains / cards_with_pr) if cards_with_pr else 0.0

    return {
        "status": "ok",
        "output_file": str(out_file),
        "chains_written": chains_written,
        "new_conversations_processed": new_convs,
        "unlinked_subagents": unlinked_subagents,
        "unjoined_merge_rows": len(unjoined_rows),
        "metrics": {
            "chain_completeness": round(completeness, 4),
            "subagent_link_rate": round(sub_rate, 4),
            "merge_log_join_rate": round(join_rate, 4),
        },
        "io_metrics": io,
    }
