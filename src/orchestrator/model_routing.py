"""Autonomous fail-closed model & effort routing engine (PLT-274 / RULE-GOV-05 / DEC-16).

Evaluates the full model-attribute set, persists task-lifetime routing state in Temporal workflow
state, memo, and visibility search attributes (RoutingTier, RoutingModel, RoutingBand,
RoutingEffort, RoutingThinking) plus the append-only `agent_economics` ledger (`prompt_sha256`,
zero prompt body/PII), enforces 15m `SKIP` `routing-reconcile` schedule, runs nightly
recalibration, and renders Turkish Telegram telemetry strictly from Temporal visibility + ledger.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import hashlib
import json
import logging
import pathlib
from typing import Any, Mapping

from temporalio import activity, workflow
from temporalio.common import SearchAttributeKey

with workflow.unsafe.imports_passed_through():
    import yaml
    from temporalio.client import (
        Schedule,
        ScheduleActionStartWorkflow,
        ScheduleIntervalSpec,
        ScheduleOverlapPolicy,
        SchedulePolicy,
        ScheduleSpec,
        ScheduleState,
    )
    from . import config as _cfg_mod
    from .mask import mask as _mask_text

# Registered in namespace agentops on 30 Dec 2026. The SQL visibility store has 10 Keyword slots and 9 were
# already taken, so only RoutingEffort is Keyword; the others use the free Text / KeywordList slots.
ROUTING_TIER_SA = SearchAttributeKey.for_text("RoutingTier")
ROUTING_MODEL_SA = SearchAttributeKey.for_text("RoutingModel")
ROUTING_BAND_SA = SearchAttributeKey.for_text("RoutingBand")
ROUTING_EFFORT_SA = SearchAttributeKey.for_keyword("RoutingEffort")
ROUTING_THINKING_SA = SearchAttributeKey.for_keyword_list("RoutingThinking")
ROUTING_DEBT_SA = SearchAttributeKey.for_keyword_list("RoutingDebtEscalation")
ROUTING_QUOTA_BAND_SA = SearchAttributeKey.for_keyword("RoutingQuotaBand")

TIER_ORDER: tuple[str, ...] = ("T1", "T2", "T3", "T4")
REQUIRED_ROUTING_ATTRS: tuple[str, ...] = (
    "card_key",
    "model",
    "provider",
    "effort",
    "tier",
    "thinking_mode",
    "thinking_budget",
    "temperature",
    "max_output_tokens",
    "context_window",
    "latency_ms",
    "rate_limit_remaining",
    "tool_use",
    "provider_available",
    "Q",
    "floor",
    "estimated_cost_per_step",
    "rationale",
)

_ROUTING_HOOKS: dict[str, Any] = {}
_LOGGER = logging.getLogger("orchestrator.model_routing")

_CAPABILITY_TIER_TO_BAND: dict[str, str] = {
    "low": "S1",
    "standard": "S1",
    "medium": "S2",
    "elevated": "S2",
    "high": "S3",
    "xhigh": "S4",
    "max": "S4",
}


class MissingRoutingDecisionError(RuntimeError):
    """Raised fail-closed when no valid routing decision exists for a dispatch."""


class InvalidRoutingAttributeError(ValueError):
    """Raised fail-closed when a required routing attribute is missing or invalid."""


class RoutingVisibilityUnavailableError(RuntimeError):
    """Raised fail-closed when Temporal routing visibility/state cannot be read or written."""


def set_routing_runtime_hooks(*, visibility_store: Any = None, ledger: Any = None) -> dict[str, Any]:
    if visibility_store is not None:
        _ROUTING_HOOKS["visibility_store"] = visibility_store
    if ledger is not None:
        _ROUTING_HOOKS["ledger"] = ledger
    return dict(_ROUTING_HOOKS)


def clear_routing_runtime_hooks() -> None:
    _ROUTING_HOOKS.clear()


def tier_rank(tier: str) -> int:
    t = str(tier or "").strip().upper()
    return TIER_ORDER.index(t) if t in TIER_ORDER else -1


def load_routing_table(path: str | pathlib.Path | None = None) -> dict[str, Any]:
    p = pathlib.Path(path or _cfg_mod.model_routing_env()["routing_table_path"])
    if not p.is_file():
        raise FileNotFoundError(f"routing table not found: {p.name}")
    data = yaml.safe_load(p.read_text(encoding="utf-8"))
    if not isinstance(data, dict) or not isinstance(data.get("profiles"), list):
        raise InvalidRoutingAttributeError("routing table must contain a profiles list")
    return data



def resolve_adapter_model(
    logical_model: str,
    effort: str,
    *,
    routing_table_path: str | pathlib.Path | None = None,
    table: Mapping[str, Any] | None = None,
) -> str:
    """Resolve logical model profile to concrete agy model ID and validate effort fail-closed."""
    logical = str(logical_model or "").strip()
    eff = str(effort or "").strip().lower()
    if not logical:
        raise InvalidRoutingAttributeError("logical model profile is required")
    if not eff:
        raise InvalidRoutingAttributeError("effort is required (no default effort)")
    tbl = dict(table) if table is not None else load_routing_table(routing_table_path)
    for prof in tbl.get("profiles") or []:
        if str(prof.get("model") or "").strip() == logical:
            concrete = str(prof.get("concrete_model") or "").strip()
            if not concrete:
                raise InvalidRoutingAttributeError(f"missing concrete_model for profile: {logical}")
            if not concrete.startswith(("gemini-4-neon-", "gemini-4-carbon-")):
                raise InvalidRoutingAttributeError(
                    f"disallowed concrete_model {concrete!r} for profile {logical!r}: "
                    "only gemini-4-neon-* and gemini-4-carbon-* models are permitted"
                )
            supported = prof.get("supported_efforts")
            if not isinstance(supported, list) or not supported:
                raise InvalidRoutingAttributeError(f"missing supported_efforts for profile: {logical}")
            norm_supported = [str(e).strip().lower() for e in supported if str(e).strip()]
            if eff not in norm_supported:
                raise InvalidRoutingAttributeError(
                    f"effort {eff!r} is not supported for model {logical!r} "
                    f"(concrete={concrete!r}, supported={norm_supported})"
                )
            return concrete
    raise InvalidRoutingAttributeError(f"unmapped logical model profile: {logical!r}")


def _shrunk_pillar_score(pillar: Mapping[str, Any]) -> float:
    norm = float(pillar["norm"])
    baseline = float(pillar["baseline"])
    c = float(pillar["c"])
    if c not in (1.0, 0.75, 0.25):
        raise InvalidRoutingAttributeError(f"invalid confidence shrink c={c}")
    return c * norm + (1.0 - c) * baseline


def _compute_quality_score(profile: Mapping[str, Any]) -> float:
    pillars = profile.get("pillars")
    if not isinstance(pillars, dict) or not pillars:
        raise InvalidRoutingAttributeError("profile missing cited benchmark pillars")
    scores = [_shrunk_pillar_score(v) for v in pillars.values() if isinstance(v, dict)]
    if not scores:
        raise InvalidRoutingAttributeError("profile has no valid pillar entries")
    return round(sum(scores) / len(scores), 4)


def validate_routing_decision(decision: Mapping[str, Any]) -> dict[str, Any]:
    """Validate all required model-routing attributes fail-closed."""
    if not isinstance(decision, Mapping):
        raise InvalidRoutingAttributeError("routing decision must be a mapping")
    for attr in REQUIRED_ROUTING_ATTRS:
        if attr not in decision or decision[attr] is None or (isinstance(decision[attr], str) and not decision[attr].strip()):
            raise InvalidRoutingAttributeError(f"missing required routing attribute: {attr}")
    if str(decision["thinking_mode"]) not in ("on", "off"):
        raise InvalidRoutingAttributeError("thinking_mode must be 'on' or 'off'")
    if int(decision["thinking_budget"]) < 0:
        raise InvalidRoutingAttributeError("thinking_budget must be >= 0")
    if int(decision["max_output_tokens"]) <= 0:
        raise InvalidRoutingAttributeError("max_output_tokens must be > 0")
    if int(decision["context_window"]) <= 0:
        raise InvalidRoutingAttributeError("context_window must be > 0")
    if float(decision["estimated_cost_per_step"]) <= 0:
        raise InvalidRoutingAttributeError("estimated_cost_per_step must be > 0")
    if not bool(decision["provider_available"]):
        raise InvalidRoutingAttributeError("selected provider is unavailable")
    return dict(decision)


def verify_t4_gemini_xhigh_routing(
    decision: Mapping[str, Any],
    *,
    table: Mapping[str, Any] | None = None,
    attempt: int = 1,
    max_retries: int = 2,
) -> dict[str, Any]:
    """Verify a T4 rework routing decision targets gemini-4-neon-xhigh with xhigh effort and thinking enabled."""
    failures: list[str] = []
    try:
        valid = validate_routing_decision(decision)
    except InvalidRoutingAttributeError as exc:
        valid = dict(decision) if isinstance(decision, Mapping) else {}
        failures.append(str(exc))

    tier = str(valid.get("tier") or "").strip().upper()
    effort = str(valid.get("effort") or "").strip().lower()
    concrete = str(valid.get("concrete_model") or "").strip()
    logical = str(valid.get("model") or "").strip()
    thinking_mode = str(valid.get("thinking_mode") or "").strip().lower()
    thinking_budget = int(valid.get("thinking_budget") or 0)

    if tier != "T4":
        failures.append(f"expected tier T4, got {tier!r}")
    if concrete != "gemini-4-neon-xhigh":
        failures.append(f"expected concrete_model 'gemini-4-neon-xhigh', got {concrete!r}")
    if effort != "xhigh":
        failures.append(f"expected effort 'xhigh', got {effort!r}")
    if thinking_mode != "on" or thinking_budget <= 0:
        failures.append(f"expected thinking_mode='on' with budget>0, got {thinking_mode!r}/{thinking_budget}")
    if logical and effort:
        try:
            resolved = resolve_adapter_model(logical, effort, table=table)
            if resolved != "gemini-4-neon-xhigh":
                failures.append(f"adapter resolved {resolved!r} instead of 'gemini-4-neon-xhigh'")
        except InvalidRoutingAttributeError as exc:
            failures.append(str(exc))

    att = max(1, int(attempt))
    mx = max(1, int(max_retries))
    ok = len(failures) == 0
    return {
        "verified": ok,
        "quarantined": (not ok) and (att >= mx),
        "attempt": att,
        "max_retries": mx,
        "tier": tier,
        "concrete_model": concrete,
        "effort": effort,
        "reason": "ok" if ok else "; ".join(failures),
    }


def build_routing_memo(decision: Mapping[str, Any]) -> dict[str, Any]:
    """Build a validated Temporal workflow memo payload for child workflows and continue-as-new."""
    valid = validate_routing_decision(decision)
    return {
        "card_key": valid["card_key"],
        "tier": valid["tier"],
        "model": valid["model"],
        "concrete_model": valid.get("concrete_model") or "",
        "provider": valid["provider"],
        "effort": valid["effort"],
        "band": str(valid["band"]),
        "thinking_mode": valid["thinking_mode"],
        "thinking_budget": valid["thinking_budget"],
        "temperature": valid["temperature"],
        "max_output_tokens": valid["max_output_tokens"],
        "context_window": valid["context_window"],
        "latency_ms": int(valid["latency_ms"]),
        "rate_limit_remaining": int(valid["rate_limit_remaining"]),
        "tool_use": bool(valid["tool_use"]),
        "provider_available": bool(valid["provider_available"]),
        "Q": valid["Q"],
        "floor": valid["floor"],
        "estimated_cost_per_step": valid["estimated_cost_per_step"],
        "rationale": valid["rationale"],
        "escalated": bool(valid.get("escalated", False)),
        "debt_escalation": bool(valid.get("debt_escalation", False)),
        "debt_ids": list(valid.get("debt_ids") or []),
        "tier_uplift": int(valid.get("tier_uplift") or 0),
        "original_tier": str(valid.get("original_tier") or valid["tier"]),
        "quota_band": str(valid.get("quota_band") or "GREEN"),
        "capped_tier": str(valid.get("capped_tier") or valid["tier"]),
        "quota_capped": bool(valid.get("quota_capped", False)),
    }


class AgentEconomicsLedger:
    """Append-only JSONL ledger storing routing metadata + prompt_sha256 (zero prompt body or PII)."""

    def __init__(self, path: str | pathlib.Path) -> None:
        self.path = pathlib.Path(path)

    def append(self, record: Mapping[str, Any]) -> dict[str, Any]:
        safe = {k: v for k, v in record.items() if k not in ("prompt", "prompt_text", "prompt_body")}
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(safe, sort_keys=True) + "\n")
        return safe

    def read_all(self) -> list[dict[str, Any]]:
        if not self.path.is_file():
            return []
        out: list[dict[str, Any]] = []
        for line in self.path.read_text(encoding="utf-8").splitlines():
            if line.strip():
                try:
                    out.append(json.loads(line))
                except json.JSONDecodeError:
                    continue
        return out


def require_routing_decision(card_key: str, *, visibility_store: Any) -> dict[str, Any]:
    """Fail closed if Temporal visibility is unreachable or no valid routing decision exists for card_key."""
    try:
        record = visibility_store.get(str(card_key).strip().upper())
    except Exception as exc:
        raise RoutingVisibilityUnavailableError(
            f"Temporal visibility unavailable reading routing state: {type(exc).__name__}"
        ) from exc
    if not record:
        raise MissingRoutingDecisionError(f"no routing decision found in Temporal state for {card_key}")
    if isinstance(record, str):
        try:
            record = json.loads(record)
        except Exception as exc:
            raise InvalidRoutingAttributeError(f"corrupt routing JSON for {card_key}") from exc
    return validate_routing_decision(record)


def compute_routing_decision(
    *,
    card_key: str,
    family: str,
    role: str,
    band: str,
    risk_flags: list[str] | None = None,
    prompt_text: str = "",
    failed_rounds: int = 0,
    grader_hash_mismatch: bool = False,
    request_changes: int = 0,
    input_spec_sound: bool = True,
    debt_ids: list[str] | None = None,
    debt_severities: Mapping[str, Any] | None = None,
    routing_table_path: str | pathlib.Path | None = None,
    visibility_store: Any = None,
    ledger: AgentEconomicsLedger | None = None,
    quota_band: str | None = None,
    quota_state: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Compute autonomous fail-closed routing decision, persist to Temporal visibility/state and agent_economics ledger."""
    table = load_routing_table(routing_table_path)
    band_u = str(band or "").strip().upper()
    role_l = str(role or "").strip().lower()
    if not band_u:
        raise InvalidRoutingAttributeError("band is required (no default band)")
    if not role_l:
        raise InvalidRoutingAttributeError("role is required (no default role)")
    flags = [str(f).strip().lower() for f in (risk_flags or []) if str(f).strip()]

    band_floor = float((table.get("band_floors") or {}).get(band_u, 0.70))
    role_delta = float((table.get("role_deltas") or {}).get(role_l, 0.0))
    flag_deltas = sum(float((table.get("risk_flag_deltas") or {}).get(f, 0.0)) for f in flags)
    quality_floor = round(min(0.97, max(0.40, band_floor + role_delta + flag_deltas)), 4)

    candidates: list[tuple[float, dict[str, Any], float]] = []
    for prof in table["profiles"]:
        if not prof.get("provider_available", False) or int(prof.get("rate_limit_remaining") or 0) <= 0:
            continue
        q = _compute_quality_score(prof)
        if q >= quality_floor:
            cost = float(prof["estimated_cost_per_step"])
            ratio = q / cost
            candidates.append((ratio, prof, q))

    if not candidates:
        avail = [(_compute_quality_score(p), p) for p in table["profiles"] if p.get("provider_available", False)]
        if not avail:
            raise InvalidRoutingAttributeError("no available provider profile in routing table")
        avail.sort(key=lambda x: x[0], reverse=True)
        chosen_q, chosen = avail[0]
    else:
        candidates.sort(key=lambda x: x[0], reverse=True)
        _, chosen, chosen_q = candidates[0]

    clean_debt_ids = [str(d).strip() for d in (debt_ids or []) if str(d).strip()]
    from . import quota_budget as _qb

    severity_notes: list[str] = []
    escalating_ids: list[str] = []
    looked_up: dict[str, dict[str, str]] = {}
    if clean_debt_ids and debt_severities is None:
        try:
            looked_up = _qb.lookup_debt_severities(clean_debt_ids)
        except Exception:
            looked_up = {}
    for did in clean_debt_ids:
        info: Any = None
        if isinstance(debt_severities, Mapping) and did in debt_severities:
            info = debt_severities[did]
        elif did in looked_up:
            info = looked_up[did]
        if isinstance(info, Mapping):
            sev = str(info.get("severity") or "")
            finding = str(info.get("finding") or "")
        elif info is None:
            sev = "unknown"
            finding = ""
        else:
            sev = str(info)
            finding = ""
        severity_notes.append(f"{did}:{sev or 'unknown'}")
        if sev == "unknown" and info is None:
            # Lookup unavailable: keep the floor rather than silently dropping escalation.
            escalating_ids.append(did)
        elif _qb.debt_severity_escalates(sev, finding):
            escalating_ids.append(did)
    debt_escalation = len(escalating_ids) > 0
    debt_attached = len(clean_debt_ids) > 0
    base_rank = tier_rank(chosen["tier"])
    escalate = (input_spec_sound and (failed_rounds >= 2 or grader_hash_mismatch or request_changes >= 2)) or debt_escalation
    rework_round = max(failed_rounds, request_changes)
    if escalate:
        idx = tier_rank(chosen["tier"])
        if 0 <= idx < len(TIER_ORDER) - 1:
            next_tier = TIER_ORDER[idx + 1]
            for prof in table["profiles"]:
                if prof.get("tier") == next_tier and prof.get("provider_available", False):
                    chosen = prof
                    chosen_q = _compute_quality_score(prof)
                    break
    if debt_escalation and (str(chosen.get("thinking_mode")) != "on" or str(chosen.get("effort")) == "low"):
        for prof in table["profiles"]:
            if prof.get("provider_available", False) and str(prof.get("thinking_mode")) == "on" and str(prof.get("effort")) != "low":
                if tier_rank(prof["tier"]) >= min(len(TIER_ORDER) - 1, base_rank + 1):
                    chosen = prof
                    chosen_q = _compute_quality_score(prof)
                    break
    tier_uplift = max(0, tier_rank(chosen["tier"]) - base_rank)

    from . import quota_governor as _qg

    original_tier = str(chosen["tier"])
    resolved_qband = str(quota_band or "").strip().upper()
    if not resolved_qband:
        qstate = quota_state if quota_state is not None else _qg.get_current_quota_state()
        if isinstance(qstate, Mapping) and str(qstate.get("band") or "").strip():
            resolved_qband = str(qstate["band"]).strip().upper()
    has_floor = bool(debt_escalation or escalate or rework_round > 0)
    capped_tier = original_tier
    quota_capped = False
    quota_cap_note = ""
    effective_thinking_mode = str(chosen["thinking_mode"])
    effective_thinking_budget = int(chosen["thinking_budget"])
    effective_max_output = int(chosen["max_output_tokens"])

    if resolved_qband in _qg.VALID_BANDS:
        cap_res = _qg.apply_quota_cap(
            scored_tier=original_tier,
            quota_band=resolved_qband,
            role=role_l,
            risk_flags=flags,
            has_floor=has_floor,
            floor_tier=original_tier if has_floor else None,
        )
        capped_tier = str(cap_res["capped_tier"])
        quota_capped = bool(cap_res["quota_capped"])
        if quota_capped:
            for prof in table["profiles"]:
                if prof.get("tier") == capped_tier and prof.get("provider_available", False):
                    chosen = prof
                    chosen_q = _compute_quality_score(prof)
                    break
        effective_thinking_mode, effective_thinking_budget, effective_max_output = _qg.scale_thinking_and_output(
            str(chosen["thinking_mode"]),
            int(chosen["thinking_budget"]),
            int(chosen["max_output_tokens"]),
            resolved_qband,
        )
        quota_cap_note = (
            f" quota_band={resolved_qband} orig_tier={original_tier} "
            f"capped_tier={capped_tier} cap_reason={cap_res['reason']}"
        )
    else:
        resolved_qband = _qg.BAND_GREEN

    concrete_model = resolve_adapter_model(str(chosen["model"]), str(chosen["effort"]), table=table)
    now_iso = datetime.now(timezone.utc).isoformat(timespec="seconds")
    prompt_sha = hashlib.sha256(str(prompt_text or card_key).encode("utf-8")).hexdigest()
    debt_note = (
        f" debt_escalation=true debt_ids={','.join(clean_debt_ids)} uplift=+{tier_uplift}"
        if debt_escalation
        else ""
    )
    if debt_attached:
        debt_note += f" debt_severities={','.join(severity_notes)}"
        if not debt_escalation:
            debt_note += " debt_escalation=false severity_below_major"
    decision: dict[str, Any] = {
        "card_key": str(card_key).strip().upper(),
        "family": str(family or "PLT").strip().upper(),
        "role": role_l,
        "band": band_u,
        "flags": flags,
        "tier": str(chosen["tier"]),
        "original_tier": original_tier,
        "quota_band": resolved_qband,
        "capped_tier": capped_tier,
        "quota_capped": quota_capped,
        "model": str(chosen["model"]),
        "concrete_model": concrete_model,
        "provider": str(chosen["provider"]),
        "effort": str(chosen["effort"]),
        "thinking_mode": effective_thinking_mode,
        "thinking_budget": effective_thinking_budget,
        "temperature": float(chosen["temperature"]),
        "max_output_tokens": effective_max_output,
        "context_window": int(chosen["context_window"]),
        "latency_ms": int(chosen["latency_ms"]),
        "rate_limit_remaining": int(chosen["rate_limit_remaining"]),
        "tool_use": bool(chosen["tool_use"]),
        "provider_available": bool(chosen["provider_available"]),
        "Q": chosen_q,
        "floor": quality_floor,
        "estimated_cost_per_step": float(chosen["estimated_cost_per_step"]),
        "rework_round": rework_round,
        "escalated": escalate,
        "debt_escalation": debt_escalation,
        "debt_ids": clean_debt_ids,
        "tier_uplift": tier_uplift,
        "rationale": f"band={band_u} role={role_l} floor={quality_floor} Q={chosen_q} tier={chosen['tier']} escalate={escalate}{debt_note}{quota_cap_note}",
        "prompt_sha256": prompt_sha,
        "status": "running",
        "updated_at": now_iso,
    }
    validate_routing_decision(decision)

    if visibility_store is not None:
        try:
            visibility_store.put(decision["card_key"], decision)
        except Exception as exc:
            raise RoutingVisibilityUnavailableError(
                f"Temporal visibility unavailable persisting routing state: {type(exc).__name__}"
            ) from exc

    if ledger is not None:
        ledger.append(decision)

    return decision


def resolve_routing_for_capability_tier(
    *,
    card_key: str,
    family: str,
    capability_tier: str,
    role: str = "implementer",
    routing_table_path: str | pathlib.Path | None = None,
    ledger: AgentEconomicsLedger | None = None,
) -> dict[str, Any]:
    """Map an explicitly routed capability_tier to a full scored routing decision with rationale."""
    norm = str(capability_tier or "").strip().lower()
    band = _CAPABILITY_TIER_TO_BAND.get(norm)
    if not band:
        raise MissingRoutingDecisionError(
            f"missing or unknown routed capability_tier {capability_tier!r} for {card_key or family}"
        )
    return compute_routing_decision(
        card_key=card_key or family,
        family=family,
        role=role,
        band=band,
        risk_flags=[],
        routing_table_path=routing_table_path,
        ledger=ledger,
    )


def record_routing_refusal(
    *,
    card_key: str,
    family: str,
    reason: str,
    ledger: AgentEconomicsLedger | None = None,
) -> dict[str, Any]:
    """Log a structured fail-closed routing refusal (zero default effort/model/thinking)."""
    rec: dict[str, Any] = {
        "event": "routing_refused",
        "status": "refused",
        "card_key": str(card_key or "").strip().upper(),
        "family": str(family or "").strip().upper(),
        "reason": _mask_text(str(reason or "missing_routing_decision")),
        "effort": None,
        "model": None,
        "thinking_mode": None,
        "updated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
    }
    _LOGGER.warning("routing_refused: %s", _mask_text(json.dumps(rec, sort_keys=True)))
    if ledger is not None:
        ledger.append(rec)
    return rec


async def ensure_routing_reconcile_schedule(client: Any, *, env_cfg: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """Idempotently ensure Temporal Schedule 'routing-reconcile' (15m, SKIP, agentops)."""
    cfg = dict(env_cfg) if env_cfg is not None else _cfg_mod.model_routing_env()
    sid = str(cfg["schedule_id"])
    iv = int(cfg["interval_s"])
    overlap = str(cfg["overlap_policy"]).upper()
    ns = str(cfg["namespace"])
    sched = Schedule(
        action=ScheduleActionStartWorkflow(
            RoutingDecisionWorkflow.run,
            {"reconcile": True},
            id=f"/plt/orchestrator/routing-reconcile/v01/{sid}",
            task_queue="chief-plt",
        ),
        spec=ScheduleSpec(intervals=[ScheduleIntervalSpec(every=timedelta(seconds=iv))]),
        policy=SchedulePolicy(overlap=ScheduleOverlapPolicy.SKIP),
        state=ScheduleState(paused=False),
    )
    await client.create_schedule(sid, sched)
    return {"schedule_id": sid, "interval_s": iv, "overlap_policy": overlap, "namespace": ns}


def reconcile_routing_tasks(
    tasks: list[Mapping[str, Any]],
    *,
    visibility_store: Any,
    ledger: AgentEconomicsLedger | None = None,
) -> dict[str, int]:
    """Idempotently assign missing routing decisions and escalate running tasks via Temporal visibility + ledger."""
    assigned = 0
    escalated = 0
    for t in tasks:
        ck = str(t.get("card_key") or "").strip().upper()
        if not ck:
            continue
        cur = visibility_store.get(ck)
        if not cur:
            compute_routing_decision(
                card_key=ck,
                family=str(t.get("family") or "PLT"),
                role=str(t.get("role") or ""),
                band=str(t.get("band") or ""),
                risk_flags=list(t.get("risk_flags") or []),
                visibility_store=visibility_store,
                ledger=ledger,
            )
            assigned += 1
        else:
            req_chg = int(t.get("request_changes") or 0)
            fails = int(t.get("failed_rounds") or 0)
            if (req_chg >= 2 or fails >= 2) and not cur.get("escalated"):
                compute_routing_decision(
                    card_key=ck,
                    family=str(cur.get("family") or "PLT"),
                    role=str(cur.get("role") or ""),
                    band=str(cur.get("band") or ""),
                    risk_flags=list(cur.get("flags") or []),
                    failed_rounds=fails,
                    request_changes=req_chg,
                    visibility_store=visibility_store,
                    ledger=ledger,
                )
                escalated += 1
    return {"assigned": assigned, "escalated": escalated}


def run_nightly_recalibration(
    ledger: AgentEconomicsLedger,
    *,
    min_samples: int = 20,
    drift_threshold_pct: float = 15.0,
) -> dict[str, Any]:
    """Recalibrate model/band cells when n >= min_samples; flag > drift_threshold_pct cost drift."""
    groups: dict[str, list[dict[str, Any]]] = {}
    for rec in ledger.read_all():
        key = f"{rec.get('model')}:{rec.get('band')}"
        groups.setdefault(key, []).append(rec)

    cells: dict[str, dict[str, Any]] = {}
    alarms: list[str] = []
    for key, recs in sorted(groups.items()):
        n = len(recs)
        if n < min_samples:
            cells[key] = {"samples": n, "calibrated": False, "status": "thin", "drift_alarm": False}
            continue
        avg_cost = sum(float(r.get("estimated_cost_per_step") or 0.0) for r in recs) / n
        base_cost = sum(float(r.get("baseline_cost_per_step") or r.get("estimated_cost_per_step") or 0.0) for r in recs) / n
        drift_pct = abs((avg_cost - base_cost) / base_cost * 100.0) if base_cost > 0 else 0.0
        alarm = drift_pct > drift_threshold_pct
        if alarm:
            alarms.append(key)
        cells[key] = {
            "samples": n,
            "calibrated": True,
            "status": "calibrated",
            "avg_cost_per_step": round(avg_cost, 6),
            "drift_pct": round(drift_pct, 2),
            "drift_alarm": alarm,
        }
    return {"cells": cells, "alarms": alarms}


def render_turkish_routing_telemetry(
    *,
    visibility_records: list[Mapping[str, Any]],
    ledger: AgentEconomicsLedger,
    refused_count: int = 0,
    slot: str = "15m",
    open_debt_count: int = 0,
    open_debt_max_age_h: int = 0,
) -> str:
    """Render top summary + per-run detail lines strictly from Temporal visibility records and agent_economics ledger."""
    runs: list[dict[str, Any]] = []
    seen_cards: set[str] = set()
    for obj in visibility_records:
        if isinstance(obj, Mapping):
            rec = dict(obj)
            runs.append(rec)
            seen_cards.add(str(rec.get("card_key") or ""))
    for rec in ledger.read_all():
        if str(rec.get("card_key") or "") not in seen_cards:
            runs.append(rec)

    by_effort: dict[str, int] = {}
    by_model: dict[str, int] = {}
    running_n = 0
    finished_n = 0
    for r in runs:
        eff = str(r.get("effort") or "unset")
        mod = str(r.get("model") or "unset")
        by_effort[eff] = by_effort.get(eff, 0) + 1
        by_model[mod] = by_model.get(mod, 0) + 1
        if str(r.get("status") or "").lower() == "running":
            running_n += 1
        else:
            finished_n += 1

    eff_txt = ", ".join(f"{k}:{v}" for k, v in sorted(by_effort.items())) or "yok"
    mod_txt = ", ".join(f"{k}:{v}" for k, v in sorted(by_model.items())) or "yok"
    debt_hdr = f" | borç:{int(open_debt_count)}({int(open_debt_max_age_h)}s)" if open_debt_count or open_debt_max_age_h else ""
    header = (
        f"Yönlendirme Özeti ({slot}) — çalışan: {running_n}, tamamlanan: {finished_n}, "
        f"reddedilen: {int(refused_count)}{debt_hdr} | efor({eff_txt}) | model({mod_txt})"
    )
    lines = [header]
    for r in runs:
        debt_tag = (
            f" | debt_escalation=true debt_ids={','.join(r.get('debt_ids') or [])} uplift=+{int(r.get('tier_uplift') or 0)}"
            if r.get("debt_escalation")
            else ""
        )
        lines.append(
            f"- {r.get('role')} | {r.get('family')} | {r.get('card_key')} | {r.get('model')}({r.get('provider')}) | "
            f"effort={r.get('effort')} | think={r.get('thinking_mode')}:{r.get('thinking_budget')} | "
            f"temp={r.get('temperature')} | max_out={r.get('max_output_tokens')} | ctx={r.get('context_window')} | "
            f"tier={r.get('tier')} | r={r.get('rework_round', 0)} | cost={r.get('estimated_cost_per_step')} | {r.get('status')}{debt_tag}"
        )
    return _mask_text("\n".join(lines))


@activity.defn(name="routing_compute_decision")
def routing_compute_decision(payload: dict[str, Any]) -> dict[str, Any]:
    env_cfg = _cfg_mod.model_routing_env()
    vis = _ROUTING_HOOKS.get("visibility_store")
    ledger = _ROUTING_HOOKS.get("ledger") or AgentEconomicsLedger(env_cfg["ledger_path"])
    return compute_routing_decision(
        card_key=str(payload.get("card_key") or ""),
        family=str(payload.get("family") or "PLT"),
        role=str(payload.get("role") or ""),
        band=str(payload.get("band") or ""),
        risk_flags=list(payload.get("risk_flags") or []),
        prompt_text=str(payload.get("prompt_text") or ""),
        failed_rounds=int(payload.get("failed_rounds") or 0),
        grader_hash_mismatch=bool(payload.get("grader_hash_mismatch", False)),
        request_changes=int(payload.get("request_changes") or 0),
        input_spec_sound=bool(payload.get("input_spec_sound", True)),
        visibility_store=vis,
        ledger=ledger,
    )


def _upsert_routing_search_attributes(decision: Mapping[str, Any]) -> None:
    valid = validate_routing_decision(decision)
    if not str(valid.get("band") or "").strip():
        raise InvalidRoutingAttributeError("missing required routing attribute: band")
    thinking_vals = [f"{valid['thinking_mode']}:{valid['thinking_budget']}"]
    qband = str(valid.get("quota_band") or "").strip().upper()
    quota_capped = bool(valid.get("quota_capped", False))
    if qband and (qband != "GREEN" or quota_capped):
        thinking_vals.append(f"quota_band:{qband}")
        orig_tier = str(valid.get("original_tier") or "").strip().upper()
        capped_tier = str(valid.get("capped_tier") or valid["tier"]).strip().upper()
        if orig_tier:
            thinking_vals.append(f"orig_tier:{orig_tier}")
        if capped_tier:
            thinking_vals.append(f"capped_tier:{capped_tier}")
    workflow.upsert_search_attributes(
        [
            ROUTING_TIER_SA.value_set(str(valid["tier"])),
            ROUTING_MODEL_SA.value_set(str(valid["model"])),
            ROUTING_BAND_SA.value_set(str(valid["band"])),
            ROUTING_EFFORT_SA.value_set(str(valid["effort"])),
            ROUTING_THINKING_SA.value_set(thinking_vals),
        ]
    )


@workflow.defn(name="RoutingDecisionWorkflow")
class RoutingDecisionWorkflow:
    """Native Temporal pre-dispatch routing workflow with query, signal/update escalation, and search attributes."""

    def __init__(self) -> None:
        self._cfg: dict[str, Any] = {}
        self._decision: dict[str, Any] = {}
        self._completed: bool = False

    @workflow.query
    def current_routing(self) -> dict[str, Any]:
        return dict(self._decision)

    @workflow.signal
    async def escalate(self, payload: dict[str, Any]) -> None:
        await self.apply_escalation(payload)

    @workflow.update
    async def apply_escalation(self, payload: dict[str, Any]) -> dict[str, Any]:
        merged = {
            **self._cfg,
            "failed_rounds": int(payload.get("failed_rounds") or 0),
            "grader_hash_mismatch": bool(payload.get("grader_hash_mismatch", False)),
            "request_changes": int(payload.get("request_changes") or 0),
            "input_spec_sound": bool(payload.get("input_spec_sound", True)),
        }
        res = await workflow.execute_activity(
            "routing_compute_decision",
            merged,
            start_to_close_timeout=timedelta(seconds=30),
        )
        self._decision = dict(res)
        _upsert_routing_search_attributes(self._decision)
        return dict(self._decision)

    @workflow.signal
    async def complete_green(self) -> None:
        self._decision["status"] = "finished"
        self._decision["escalated"] = False
        _upsert_routing_search_attributes(self._decision)
        self._completed = True

    @workflow.run
    async def run(self, cfg: dict[str, Any]) -> dict[str, Any]:
        self._cfg = dict(cfg)
        res = await workflow.execute_activity(
            "routing_compute_decision",
            self._cfg,
            start_to_close_timeout=timedelta(seconds=30),
        )
        self._decision = dict(res)
        _upsert_routing_search_attributes(self._decision)
        if bool(self._cfg.get("wait_for_signals", False)):
            await workflow.wait_condition(lambda: self._completed)
        return dict(self._decision)
