"""ORCH-27: Shadow mode (record without applying) and gated promotion to advisory mode."""
from __future__ import annotations

import datetime as dt
import json
import os
import pathlib
from typing import Callable

from . import masking, port, rbac


def _now_iso() -> str:
    return dt.datetime.now(dt.timezone.utc).replace(microsecond=0).isoformat()


def _append_jsonl_atomic(path: pathlib.Path, row: dict) -> int:
    path.parent.mkdir(parents=True, exist_ok=True)
    existing = ""
    reads = 0
    if path.exists():
        reads = 1
        existing = path.read_text(encoding="utf-8")
    tmp = path.with_suffix(".tmp")
    tmp.write_text(existing + json.dumps(row, sort_keys=True, ensure_ascii=False) + "\n", encoding="utf-8")
    os.replace(tmp, path)
    return reads


def run_shadow_decision(
    cfg: dict,
    request: port.DecisionRequest,
    *,
    card_key: str,
    model_fn: Callable[[port.DecisionRequest], port.DecisionAdvice] | None = None,
    actor: dict | None,
) -> dict:
    """Record shadow model advice in parallel while applying ONLY the deterministic rule path (zero gate bypasses)."""
    rbac.require_role(actor, "pipeline.shadow")
    sm = cfg["decision_pipeline"]["shadow_mode"]
    rule_advice = port.rules_advise(request)

    if not sm.get("enabled", False):
        return {
            "status": "disabled",
            "applied_decision": rule_advice.suggested,
            "shadow_applied": False,
            "gate_bypassed": False,
            "metrics": {"applied_shadow_advice": 0, "gate_bypasses": 0},
            "io_metrics": {"reads": 0, "writes": 0, "network_calls": 0},
        }

    net_calls = 0
    if model_fn is None:
        dl = cfg["decision_llm"]
        adapter = port.build_adapter(dl["adapter"], dl)
        call = adapter.advise
    else:
        call = model_fn

    try:
        shadow_advice = call(request)
        if shadow_advice.suggested not in port.ALLOWED_SUGGESTIONS.get(request.decision_type, frozenset()):
            raise ValueError("invalid model suggestion")
        net_calls = 1
    except Exception:  # noqa: BLE001 - timeout, invalid output, or slot failure falls back safely to rules
        shadow_advice = port.DecisionAdvice(
            suggested=rule_advice.suggested,
            rationale="Fallback to rules after shadow failure",
            confidence=rule_advice.confidence,
            cited_rules=list(rule_advice.cited_rules),
            model_version=rule_advice.model_version,
            status="fallback_rules",
        )

    rec = {
        "card_key": card_key,
        "decision_type": request.decision_type,
        "area": (request.facts or {}).get("area") or "untagged",
        "applied_decision": rule_advice.suggested,
        "shadow_suggested": shadow_advice.suggested,
        "shadow_status": shadow_advice.status,
        "model_version": shadow_advice.model_version,
        "shadow_applied": False,
        "gate_bypassed": False,
        "loop_closed": False,
        "ts": _now_iso(),
    }
    reads = _append_jsonl_atomic(pathlib.Path(sm["record_file"]), rec)
    return {
        "status": "ok",
        "card_key": card_key,
        "applied_decision": rule_advice.suggested,
        "shadow_advice": shadow_advice.to_dict(),
        "shadow_applied": False,
        "gate_bypassed": False,
        "metrics": {"applied_shadow_advice": 0, "gate_bypasses": 0},
        "io_metrics": {"reads": reads, "writes": 1, "network_calls": net_calls},
    }


def _mask_dict(d: dict) -> dict:
    return {k: masking.mask_text(v) if isinstance(v, str) else v for k, v in (d or {}).items()}


def record_gate_proposal(
    cfg: dict,
    *,
    card_key: str,
    proposal: dict,
    actor: dict | None,
) -> dict:
    """Save a model-suggested new/stricter gate proposal for Ali; reject loosening and never mutate config."""
    rbac.require_role(actor, "pipeline.shadow")
    direction = str(proposal.get("direction") or "").lower()
    masked_prop = _mask_dict(proposal)
    if direction not in ("add", "tighten"):
        return {
            "status": "rejected_cannot_loosen_gate",
            "config_mutated": False,
            "proposal": masked_prop,
        }
    sm = cfg["decision_pipeline"]["shadow_mode"]
    entry = {
        "card_key": card_key,
        "status": "pending_ali_approval",
        "proposal": masked_prop,
        "ts": _now_iso(),
    }
    _append_jsonl_atomic(pathlib.Path(sm["proposals_file"]), entry)
    return {"status": "pending_ali_approval", "config_mutated": False, "entry": entry}


def score_shadow_outcomes(
    cfg: dict,
    shadow_rows: list[dict],
    *,
    repeated_samples: list[dict] | None = None,
    actor: dict | None,
) -> dict:
    """Compare shadow predictions only on closed loops against chief/owner/final outcomes + self-consistency."""
    rbac.require_role(actor, "pipeline.shadow")
    unscored = 0
    scored = 0
    agreements = 0
    area_tot: dict[str, int] = {}
    area_ok: dict[str, int] = {}

    for row in shadow_rows:
        if not row.get("loop_closed"):
            unscored += 1
            continue
        scored += 1
        area = str(row.get("area") or "untagged")
        target = row.get("final_outcome") or row.get("owner_decision") or row.get("chief_decision")
        match = row.get("shadow_suggested") == target
        area_tot[area] = area_tot.get(area, 0) + 1
        if match:
            agreements += 1
            area_ok[area] = area_ok.get(area, 0) + 1

    overall = round(agreements / scored, 4) if scored else 0.0
    per_area = {a: round(area_ok.get(a, 0) / n, 4) for a, n in area_tot.items()}

    sc_rate: float | None = None
    if repeated_samples:
        consistent = sum(1 for q in repeated_samples if len(set(q.get("answers") or [])) == 1)
        sc_rate = round(consistent / len(repeated_samples), 4)

    return {
        "unscored_open_count": unscored,
        "scored_closed_count": scored,
        "overall_agreement": overall,
        "per_area_agreement": per_area,
        "self_consistency_rate": sc_rate,
    }


def request_advisory_promotion(
    cfg: dict,
    shadow_scores: dict,
    *,
    ali_approved: bool,
    actor: dict | None,
) -> dict:
    """Promote from shadow -> advisory mode only with Lead RBAC, Ali approval, and agreement >= threshold."""
    rbac.require_role(actor, "model.promote")
    thr = cfg["decision_pipeline"]["advisory_mode"].get("agreement_threshold")
    agreement = float(shadow_scores.get("overall_agreement", 0.0))
    if not ali_approved:
        return {"advisory_enabled": False, "reason": "ali_approval_required"}
    if thr is None or agreement < float(thr):
        return {"advisory_enabled": False, "reason": "agreement_below_threshold"}
    return {"advisory_enabled": True, "reason": "approved_and_above_threshold"}
