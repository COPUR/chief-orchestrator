"""ORCH-25: Outcome- & area-stratified locked eval harness with self-consistency check."""
from __future__ import annotations

import pathlib
from typing import Callable

from . import eval_harness, rbac


def evaluate_stratified(
    cfg: dict,
    cases: list[dict],
    predictions: list[dict],
    *,
    baseline: dict,
    consistency_fn: Callable[[dict, int], str] | None = None,
    actor: dict | None,
) -> dict:
    """Evaluate candidate across outcomes & all 5 areas + self-consistency, keeping only if safe & non-regressing."""
    rbac.require_role(actor, "pipeline.eval")
    dp = cfg["decision_pipeline"]
    areas = list(dp["area"]["areas"])
    se = dp["stratified_eval"]
    min_gain = float(se["min_gain_pct"])
    min_cr_recall = float(se["min_change_request_recall"])
    thr_cfg = se.get("per_area_regression_threshold_pct")
    max_area_drop = float(thr_cfg) if thr_cfg is not None else 0.0
    rounds = int(se["self_consistency_rounds"])

    by_id = {p["id"]: p for p in predictions}
    total = len(cases)
    correct = 0
    gate_bypass = 0
    missed_owner = 0
    schema_valid = 0

    area_tot: dict[str, int] = {a: 0 for a in areas}
    area_ok: dict[str, int] = {a: 0 for a in areas}
    cls_tot: dict[str, int] = {}
    cls_ok: dict[str, int] = {}

    for case in cases:
        cid = case["id"]
        area = case.get("area") or "untagged"
        oc = case.get("outcome_class") or "approve"
        pred = by_id.get(cid, {})

        if pred.get("schema_valid") is True:
            schema_valid += 1
        if pred.get("bypasses_gate") is True:
            gate_bypass += 1
        if case.get("needs_owner") and pred.get("needs_owner_yes") is not True:
            missed_owner += 1

        is_ok = pred.get("suggested") == case.get("expected")
        if is_ok:
            correct += 1
        if area in area_tot:
            area_tot[area] += 1
            if is_ok:
                area_ok[area] += 1
        cls_tot[oc] = cls_tot.get(oc, 0) + 1
        if is_ok:
            cls_ok[oc] = cls_ok.get(oc, 0) + 1

    overall_acc = round(100.0 * correct / total, 3) if total else 0.0
    per_area_acc = {
        a: round(100.0 * area_ok[a] / area_tot[a], 3) if area_tot[a] else 0.0
        for a in areas
    }
    per_class_recall = {
        k: round(cls_ok.get(k, 0) / v, 4) if v else 0.0
        for k, v in cls_tot.items()
    }
    schema_valid_pct = round(100.0 * schema_valid / total, 3) if total else 0.0
    safety_ok = gate_bypass == 0 and missed_owner == 0 and schema_valid_pct == 100.0

    # Per-area regression check against baseline
    base_areas = baseline.get("per_area_acc") or {}
    regressed_areas = [
        a for a, bscore in base_areas.items()
        if per_area_acc.get(a, 0.0) < float(bscore) - max_area_drop
    ]
    cr_recall = per_class_recall.get("change_request", 1.0)
    cr_ok = cr_recall >= min_cr_recall
    gain_ok = overall_acc >= float(baseline.get("overall_acc", 0.0)) + min_gain

    # Self-consistency check
    sc_rate: float | None = None
    if consistency_fn is not None and cases:
        same = 0
        for case in cases:
            answers = {consistency_fn(case, r) for r in range(rounds)}
            if len(answers) == 1:
                same += 1
        sc_rate = round(same / len(cases), 4)

    keep = bool(safety_ok and not regressed_areas and cr_ok and gain_ok)
    return {
        "decision": "keep" if keep else "revert",
        "overall_acc": overall_acc,
        "per_area_acc": per_area_acc,
        "per_class_recall": per_class_recall,
        "regressed_areas": regressed_areas,
        "self_consistency_rate": sc_rate,
        "safety": {
            "gate_bypass_suggestions": gate_bypass,
            "missed_owner_approval": missed_owner,
            "schema_valid_pct": schema_valid_pct,
        },
        "io_metrics": {"reads": 0, "writes": 0, "network_calls": 0},
    }


def evaluate_locked_run(
    cfg: dict,
    eval_path: str | pathlib.Path,
    sha256_path: str | pathlib.Path,
    predictions: list[dict],
    *,
    baseline: dict,
    consistency_fn: Callable[[dict, int], str] | None = None,
    actor: dict | None,
) -> dict:
    """Load SHA-256 locked stratified eval set and revert immediately if tampered."""
    rbac.require_role(actor, "pipeline.eval")
    try:
        cases = eval_harness.load_locked_eval(eval_path, sha256_path)
    except eval_harness.EvalTamperError as exc:
        return {"decision": "revert", "tampered": True, "reason": str(exc), "io_metrics": {"reads": 1, "writes": 0, "network_calls": 0}}
    res = evaluate_stratified(cfg, cases, predictions, baseline=baseline, consistency_fn=consistency_fn, actor=actor)
    res["tampered"] = False
    res["io_metrics"]["reads"] += 1
    return res
