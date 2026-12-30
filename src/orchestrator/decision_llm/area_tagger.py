"""ORCH-22: Rules-first + schema-validated fallback area tagger across five knowledge areas."""
from __future__ import annotations

import gzip
import json
import os
import pathlib
import re
from typing import Callable

from . import rbac

_ROLE_RULES: list[tuple[re.Pattern[str], tuple[str, ...]]] = [
    (re.compile(r"\b(?:data[-_ ]architect|dba)\b", re.I), ("data",)),
    (re.compile(r"\b(?:business[-_ ]architect|product[-_ ]owner|po)\b", re.I), ("business",)),
    (re.compile(r"\b(?:application[-_ ]architect|developer)\b", re.I), ("technology/architecture", "implementation")),
    (re.compile(r"\b(?:technology[-_ ]architect|infra)\b", re.I), ("technology/architecture",)),
    (re.compile(r"\b(?:cicd|devsecops|security[-_ ]agent)\b", re.I), ("technology/architecture", "implementation")),
    (re.compile(r"\b(?:program[-_ ]manager|coordinator|chief|lead)\b", re.I), ("management/decision",)),
]

_KEYWORD_RULES: list[tuple[re.Pattern[str], str]] = [
    (re.compile(r"\b(?:okr|sprint|priorit|handoff|decision[-_ ]gate|escalat|roadmap)\b", re.I), "management/decision"),
    (re.compile(r"\b(?:kubernetes|docker|terraform|aws|architecture|cicd|pipeline|workflow)\b", re.I), "technology/architecture"),
    (re.compile(r"\b(?:refactor|pytest|unit[-_ ]test|endpoint|handler|function|class|patch)\b", re.I), "implementation"),
    (re.compile(r"\b(?:tariff|pricing|stakeholder|roi|revenue|customer|hypothesis)\b", re.I), "business"),
    (re.compile(r"\b(?:sql|postgres|postgresql|mysql|kafka|redis|cassandra|schema|migration|partition)\b", re.I), "data"),
]


def _ordered_unique(tags: list[str] | set[str] | tuple[str, ...], allowed: list[str]) -> list[str]:
    s = set(tags)
    return [a for a in allowed if a in s]


def _rule_tags(item: dict, allowed: list[str]) -> list[str]:
    role_txt = str(item.get("agent_name") or item.get("role") or "")
    body_txt = f"{item.get('title') or ''} {item.get('text') or ''} {item.get('summary') or ''}"
    found: set[str] = set()
    for pat, areas in _ROLE_RULES:
        if pat.search(role_txt):
            found.update(areas)
    for pat, area in _KEYWORD_RULES:
        if pat.search(body_txt):
            found.add(area)
    return _ordered_unique(found, allowed)


def _validate_classifier_output(raw: object, allowed: list[str]) -> list[str] | None:
    if isinstance(raw, dict):
        cand = raw.get("areas")
    elif isinstance(raw, list):
        cand = raw
    else:
        return None
    if not isinstance(cand, list) or not cand:
        return None
    if not all(isinstance(x, str) and x in allowed for x in cand):
        return None
    return _ordered_unique(cand, allowed)


def _write_gz(path: pathlib.Path, rows: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    with gzip.open(tmp, "wt", encoding="utf-8") as fh:
        for row in rows:
            fh.write(json.dumps(row, sort_keys=True, ensure_ascii=False) + "\n")
    os.replace(tmp, path)


def tag_items(
    cfg: dict,
    items: list[dict],
    *,
    actor: dict | None,
    classifier: Callable[[dict], object] | None = None,
) -> dict:
    """Tag conversations, turns, or records rules-first across the five knowledge areas."""
    rbac.require_role(actor, "pipeline.tag")
    dp = cfg["decision_pipeline"]
    if not dp.get("enabled", True):
        return {"status": "disabled", "items": [], "metrics": {"rule_first_share": 0.0, "untagged_share": 0.0}}
    acfg = dp["area"]
    allowed = list(acfg["areas"])
    io = {"reads": 0, "writes": 0, "network_calls": 0}

    tagged: list[dict] = []
    rule_hits = 0
    untagged_hits = 0

    for item in items:
        areas = _rule_tags(item, allowed)
        if areas:
            source = "rule"
            flagged = False
            rule_hits += 1
        elif classifier is not None:
            valid = _validate_classifier_output(classifier(item), allowed)
            if valid:
                areas = valid
                source = "model"
                flagged = False
            else:
                areas = []
                source = "untagged"
                flagged = True
                untagged_hits += 1
        else:
            areas = []
            source = "untagged"
            flagged = True
            untagged_hits += 1

        out = dict(item)
        out["area_tags"] = areas
        out["tag_source"] = source
        out["flagged_untagged"] = flagged
        tagged.append(out)

    n = len(tagged) or 1
    out_p = pathlib.Path(acfg["output_file"])
    _write_gz(out_p, tagged)
    io["writes"] += 1

    return {
        "status": "ok",
        "output_file": str(out_p),
        "items": tagged,
        "metrics": {
            "rule_first_share": round(rule_hits / n, 4),
            "untagged_share": round(untagged_hits / n, 4),
        },
        "io_metrics": io,
    }


def propagate_chain_tags(cfg: dict, chains: list[dict], *, actor: dict | None) -> dict:
    """Propagate tagged conversation/turn areas onto each chain, its lessons, and preference pairs."""
    rbac.require_role(actor, "pipeline.tag")
    allowed = list(cfg["decision_pipeline"]["area"]["areas"])
    updated: list[dict] = []
    for ch in chains:
        copy_ch = dict(ch)
        pool: set[str] = set(ch.get("area_tags") or [])
        for conv in ch.get("conversations") or []:
            pool.update(conv.get("area_tags") or [])
        for step in ch.get("subagent_steps") or []:
            pool.update(step.get("area_tags") or [])
        areas = _ordered_unique(pool, allowed)
        copy_ch["area_tags"] = areas
        copy_ch["lessons"] = [{**dict(l), "area_tags": areas} for l in (ch.get("lessons") or [])]
        copy_ch["preference_pairs"] = [{**dict(p), "area_tags": areas} for p in (ch.get("preference_pairs") or [])]
        updated.append(copy_ch)
    return {"status": "ok", "chains": updated}


def evaluate_locked_sample(
    cfg: dict,
    sample_items: list[dict],
    *,
    actor: dict | None,
    classifier: Callable[[dict], object] | None = None,
) -> dict:
    """Compute exact-set accuracy and per-area macro-F1 on a locked hand-checked fixture."""
    tagged_res = tag_items(cfg, sample_items, actor=actor, classifier=classifier)
    allowed = list(cfg["decision_pipeline"]["area"]["areas"])
    items = tagged_res["items"]

    exact = 0
    f1s: list[float] = []
    for area in allowed:
        tp = fp = fn = 0
        for row in items:
            exp = set(row.get("expected_areas") or [])
            pred = set(row.get("area_tags") or [])
            if area in exp and area in pred:
                tp += 1
            elif area in pred and area not in exp:
                fp += 1
            elif area in exp and area not in pred:
                fn += 1
        prec = tp / (tp + fp) if (tp + fp) else 0.0
        rec = tp / (tp + fn) if (tp + fn) else 0.0
        f1s.append((2 * prec * rec / (prec + rec)) if (prec + rec) else 0.0)

    for row in items:
        if set(row.get("area_tags") or []) == set(row.get("expected_areas") or []):
            exact += 1

    total = len(items) or 1
    return {
        "status": "ok",
        "items": items,
        "metrics": {
            "accuracy": round(exact / total, 4),
            "macro_f1": round(sum(f1s) / len(allowed), 4),
            "rule_first_share": tagged_res["metrics"]["rule_first_share"],
            "untagged_share": tagged_res["metrics"]["untagged_share"],
        },
        "io_metrics": tagged_res["io_metrics"],
    }
