"""Preserve the debt floor explicitly declared by an approved order."""
from __future__ import annotations

import os
import pathlib
import re
from typing import Any, Mapping

_EFFORT_TIERS = {"low": "T1", "medium": "T2", "high": "T3", "xhigh": "T4"}


def read_order(order_path: Any) -> str:
    if not order_path:
        return ""
    p = pathlib.Path(os.path.expanduser(str(order_path)))
    try:
        return p.read_text(encoding="utf-8", errors="replace") if p.is_file() else ""
    except OSError:
        return ""


def declared_floor(order_path: Any) -> str | None:
    header = read_order(order_path).split("\n\n", 1)[0].replace("\r", "")
    if not re.search(r"(?im)^DebtEscalation:[ \t]*true[ \t]*$", header):
        return None
    m = re.search(r"(?im)^RoutingTier:[ \t]*(\S+)[ \t]*$", header)
    if m:
        tier = m.group(1).upper()
        if tier in ("T1", "T2", "T3", "T4"):
            return tier
        from . import model_routing as mr
        raise mr.InvalidRoutingAttributeError(f"invalid declared debt RoutingTier: {tier}")
    m = re.search(r"(?im)^(?:CapabilityTier|Tier|Effort):[ \t]*(\S+)[ \t]*$", header)
    if m:
        return _EFFORT_TIERS.get(m.group(1).lower())
    return None


def declared_debt_ids(order_path: Any) -> list[str]:
    m = re.search(r"(?im)^Debt to clear:[ \t]*(.*)$", read_order(order_path))
    if not m:
        return []
    return list(dict.fromkeys(re.findall(r"DEBT-[A-Z0-9]+(?:-[A-Z0-9]+)*", m.group(1))))


def preserve_order_debt_floor(decision: Mapping[str, Any], order_path: Any) -> dict[str, Any]:
    """Return a decision no lower than the order's declared debt floor. Never downgrade."""
    from . import debt_escalation as de
    from . import model_routing as mr
    from . import quota_governor as qg

    out = dict(decision)
    floor = declared_floor(order_path)
    if floor is None:
        return out

    current = str(out.get("tier") or "").strip().upper()
    if mr.tier_rank(current) < 0:
        raise mr.InvalidRoutingAttributeError(f"invalid routing tier for declared debt floor: {current!r}")
    raise_tier = mr.tier_rank(current) < mr.tier_rank(floor)
    if not raise_tier and out.get("debt_escalation") is True:
        return out
    header = read_order(order_path).split("\n\n", 1)[0]
    if (
        not raise_tier
        and re.search(r"(?im)^ReworkPr:[ \t]*\d+[ \t]*$", header.replace("\r", ""))
        and "dispatch_recheck_removed=" in str(out.get("rationale") or "")
    ):
        # The final recheck already removed closed debt and retained the rework tier.
        return out

    ids = list(out.get("debt_ids") or [])
    if not ids:
        try:
            limit = de.debt_attach_limit()
        except Exception:
            limit = de.DEFAULT_DEBT_ATTACH_LIMIT
        ids = declared_debt_ids(order_path)[:limit]

    if raise_tier:
        table = mr.load_routing_table()
        profile = next(
            (p for p in table.get("profiles") or []
             if str(p.get("tier") or "").upper() == floor and p.get("provider_available", False)),
            None,
        )
        if profile is None:
            raise mr.InvalidRoutingAttributeError(
                f"declared debt floor {floor} has no available model profile; refusing to downgrade"
            )
        band = str(out.get("quota_band") or "").strip().upper()
        thinking = str(profile["thinking_mode"])
        budget = int(profile["thinking_budget"])
        max_output = int(profile["max_output_tokens"])
        if band in qg.VALID_BANDS:
            thinking, budget, max_output = qg.scale_thinking_and_output(thinking, budget, max_output, band)
        concrete = mr.resolve_adapter_model(str(profile["model"]), str(profile["effort"]), table=table)
        out.update({
            "tier": floor,
            "original_tier": floor,
            "capped_tier": floor,
            "quota_capped": False,
            "model": str(profile["model"]),
            "concrete_model": concrete,
            "provider": str(profile["provider"]),
            "provider_available": bool(profile["provider_available"]),
            "effort": str(profile["effort"]),
            "thinking_mode": thinking,
            "thinking_budget": budget,
            "temperature": float(profile["temperature"]),
            "max_output_tokens": max_output,
            "context_window": int(profile["context_window"]),
            "latency_ms": int(profile["latency_ms"]),
            "rate_limit_remaining": int(profile["rate_limit_remaining"]),
            "tool_use": bool(profile["tool_use"]),
            "estimated_cost_per_step": float(profile["estimated_cost_per_step"]),
        })
        try:
            out["Q"] = mr._compute_quality_score(profile)
        except (KeyError, TypeError, ValueError):
            pass
        if "resolved_model" in out:
            out["resolved_model"] = concrete

    out["debt_escalation"] = True
    out["escalated"] = True
    out["debt_ids"] = ids
    tier = str(out["tier"]).upper()
    rationale = str(out.get("rationale") or "")
    rationale = re.sub(r"(?<=\s)(?:tier|capped_tier|orig_tier)=T[1-4]\b",
                       lambda m: m.group(0).split("=", 1)[0] + "=" + tier, rationale)
    rationale = re.sub(r"\b(?:escalate|debt_escalation)=(True|False|true|false)\b", "", rationale)
    rationale = re.sub(r"\bcap_reason=\S+", "", rationale)
    rationale = re.sub(r"\s+", " ", rationale).strip()
    reason = f"{str(out.get('quota_band') or 'unknown').lower()}_order_debt_floor_preserved({floor})"
    out["rationale"] = (
        f"{rationale} escalate=True debt_escalation=true "
        + (f"debt_ids={','.join(ids)} " if ids else "")
        + f"cap_reason={reason}"
    )
    mr.validate_routing_decision(out)
    if tier == "T4":
        verification = mr.verify_t4_gemini_xhigh_routing(out)
        if not verification["verified"]:
            raise mr.InvalidRoutingAttributeError("declared debt floor T4 failed Gemini verification")
    return out
