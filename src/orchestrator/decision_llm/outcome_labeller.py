"""ORCH-21: Outcome labelling at verification-loop close with iteration quality score and preference pairs."""
from __future__ import annotations

import datetime as dt
import gzip
import json
import os
import pathlib

from . import rbac

_NEGATIVE_OUTCOMES = {"abandoned", "reverted", "reopened"}


def _now_iso() -> str:
    return dt.datetime.now(dt.timezone.utc).replace(microsecond=0).isoformat()


def _extract_trace_signals(chain: dict) -> list[dict]:
    signals: list[dict] = []
    for run in chain.get("ci_runs") or []:
        signals.append(
            {
                "kind": "ci_run",
                "status": str(run.get("status") or ""),
                "summary": str(run.get("summary") or "")[:500],
            }
        )
    for rev in chain.get("review_events") or []:
        signals.append(
            {
                "kind": "review_event",
                "verdict": str(rev.get("verdict") or ""),
                "author": str(rev.get("author") or ""),
            }
        )
    return signals


def _extract_preference_pairs(chain: dict) -> list[dict]:
    pairs: list[dict] = []
    areas = list(chain.get("area_tags") or [])
    card = chain.get("card_key")
    # Sub-agent rejected answer paired with its corrected redo
    for step in chain.get("subagent_steps") or []:
        if str(step.get("status") or "").lower() == "rejected" and step.get("redo_summary"):
            pairs.append(
                {
                    "card_key": card,
                    "source": "subagent_redo",
                    "area_tags": areas,
                    "rejected": str(step.get("summary") or ""),
                    "chosen": str(step["redo_summary"]),
                }
            )
    # Chief attempts where rejected attempt is followed by accepted answer
    attempts = list(chain.get("chief_attempts") or [])
    accepted = next((a for a in attempts if not a.get("rejected") and a.get("answer")), None)
    if accepted:
        for att in attempts:
            if att.get("rejected") and att.get("answer"):
                pairs.append(
                    {
                        "card_key": card,
                        "source": "chief_correction",
                        "area_tags": areas,
                        "rejected": str(att["answer"]),
                        "chosen": str(accepted["answer"]),
                    }
                )
    return pairs


def _write_jsonl_atomic(path: pathlib.Path, rows: list[dict], *, compressed: bool = False) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    opener = gzip.open if compressed else open
    with opener(tmp, "wt", encoding="utf-8") as fh:
        for row in rows:
            fh.write(json.dumps(row, sort_keys=True, ensure_ascii=False) + "\n")
    os.replace(tmp, path)


def _classify_chain(chain: dict) -> tuple[bool, str | None, int, float | None]:
    outcome = str(chain.get("later_outcome") or "").lower()
    ci_runs = list(chain.get("ci_runs") or [])
    reviews = list(chain.get("review_events") or [])
    iterations = max(1, len(ci_runs) + sum(1 for r in reviews if str(r.get("verdict") or "").upper() == "REQUEST_CHANGES"))
    if outcome in _NEGATIVE_OUTCOMES or chain.get("reverted") or chain.get("reopened") or chain.get("abandoned"):
        return True, "negative", iterations, 0.0
    pr_merged = bool(chain.get("pr_merged")) or outcome == "merged"
    if pr_merged and bool(chain.get("gates_green")):
        return True, "positive", iterations, round(1.0 / iterations, 4)
    return False, None, iterations, None


def label_chains(cfg: dict, chains: list[dict], *, actor: dict | None) -> dict:
    """Assign final outcome labels only at verification-loop close; keep intermediate signals as trace."""
    rbac.require_role(actor, "pipeline.label")
    dp = cfg["decision_pipeline"]
    if not dp.get("enabled", True):
        return {"status": "disabled", "records": [], "metrics": {"open_chains_in_training_set": 0, "intermediate_signals_as_final": 0}}
    lbl = dp["labelling"]
    io = {"reads": 0, "writes": 0, "network_calls": 0}

    records: list[dict] = []
    closed_for_training: list[dict] = []
    all_pairs: list[dict] = []
    intermediate_as_final = 0

    for ch in chains:
        traces = _extract_trace_signals(ch)
        loop_closed, final_label, iterations, quality = _classify_chain(ch)
        if not loop_closed and final_label is not None:
            intermediate_as_final += 1  # pragma: no cover - defensive invariant
        history: list[dict] = []
        if final_label is not None:
            history.append(
                {
                    "label": final_label,
                    "reason": "verification_loop_close",
                    "ts": _now_iso(),
                    "actor": str((actor or {}).get("user") or "unknown"),
                    "evidence": {"later_outcome": ch.get("later_outcome"), "iterations": iterations},
                }
            )
        rec = {
            "card_key": ch.get("card_key"),
            "area_tags": list(ch.get("area_tags") or []),
            "loop_closed": loop_closed,
            "final_label": final_label,
            "verification_iterations": iterations,
            "quality_score": quality,
            "trace_signals": traces,
            "label_history": history,
        }
        records.append(rec)
        if loop_closed and final_label is not None:
            closed_for_training.append(rec)
        all_pairs.extend(_extract_preference_pairs(ch))

    out_p = pathlib.Path(lbl["output_file"])
    tr_p = pathlib.Path(lbl["training_export_file"])
    pr_p = pathlib.Path(lbl["preference_pairs_file"])

    _write_jsonl_atomic(out_p, records, compressed=True)
    _write_jsonl_atomic(tr_p, closed_for_training, compressed=False)
    _write_jsonl_atomic(pr_p, all_pairs, compressed=False)
    io["writes"] += 3

    open_in_train = sum(1 for r in closed_for_training if not r["loop_closed"])
    return {
        "status": "ok",
        "output_file": str(out_p),
        "training_export_file": str(tr_p),
        "preference_pairs_file": str(pr_p),
        "records": records,
        "closed_count": len(closed_for_training),
        "preference_pairs_count": len(all_pairs),
        "metrics": {
            "open_chains_in_training_set": open_in_train,
            "intermediate_signals_as_final": intermediate_as_final,
        },
        "io_metrics": io,
    }


def append_rollout_correction(
    cfg: dict,
    records: list[dict],
    *,
    card_key: str,
    new_label: str,
    evidence: dict,
    actor: dict | None,
) -> dict:
    """Append a post-merge rollout correction label while keeping prior label history intact."""
    rbac.require_role(actor, "pipeline.label")
    if new_label not in ("positive", "negative"):
        raise ValueError("new_label must be positive or negative")
    lbl = cfg["decision_pipeline"]["labelling"]
    updated: list[dict] = []
    found = False
    for rec in records:
        copy_rec = dict(rec)
        if rec.get("card_key") == card_key:
            found = True
            hist = list(rec.get("label_history") or [])
            hist.append(
                {
                    "label": new_label,
                    "reason": "rollout_correction",
                    "ts": _now_iso(),
                    "actor": str((actor or {}).get("user") or "unknown"),
                    "evidence": dict(evidence or {}),
                }
            )
            copy_rec["label_history"] = hist
            copy_rec["final_label"] = new_label
            copy_rec["loop_closed"] = True
        updated.append(copy_rec)
    if not found:
        raise KeyError(f"card_key not found: {card_key}")
    out_p = pathlib.Path(lbl["output_file"])
    _write_jsonl_atomic(out_p, updated, compressed=True)
    return {"status": "ok", "output_file": str(out_p), "records": updated}
