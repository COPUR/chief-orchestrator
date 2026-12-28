"""Autonomous fail-closed model & effort routing engine (PLT-274 / RULE-GOV-05 / DEC-16).

Evaluates the full model-attribute set, persists task-lifetime routing state in Redis `routing:<card>`,
logs append-only metadata (`prompt_sha256`, zero prompt body/PII) to `agent_economics`, enforces
Temporal pre-dispatch + 15m `SKIP` `routing-reconcile` schedule, runs nightly recalibration, and
renders Turkish Telegram telemetry strictly from Redis + ledger.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import hashlib
import json
import pathlib
from typing import Any, Mapping

from temporalio import activity, workflow
from temporalio.common import SearchAttributeKey

with workflow.unsafe.imports_passed_through():
    import os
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

ROUTING_TIER_SA = SearchAttributeKey.for_keyword("RoutingTier")
ROUTING_MODEL_SA = SearchAttributeKey.for_keyword("RoutingModel")
ROUTING_BAND_SA = SearchAttributeKey.for_keyword("RoutingBand")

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


class MissingRoutingDecisionError(RuntimeError):
    """Raised fail-closed when no valid routing decision exists for a dispatch."""


class InvalidRoutingAttributeError(ValueError):
    """Raised fail-closed when a required routing attribute is missing or invalid."""


class RoutingRedisUnavailableError(RuntimeError):
    """Raised fail-closed when Redis routing state cannot be read or written."""


def set_routing_runtime_hooks(*, redis_client: Any = None, ledger: Any = None) -> dict[str, Any]:
    if redis_client is not None:
        _ROUTING_HOOKS["redis_client"] = redis_client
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


def _redis_key(card_key: str) -> str:
    return f"routing:{str(card_key).strip().upper()}"


def require_routing_decision(card_key: str, *, redis_client: Any) -> dict[str, Any]:
    """Fail closed if Redis is unreachable or no valid routing decision exists for card_key."""
    try:
        raw = redis_client.get(_redis_key(card_key))
    except Exception as exc:
        raise RoutingRedisUnavailableError(f"Redis unavailable reading routing state: {type(exc).__name__}") from exc
    if not raw:
        raise MissingRoutingDecisionError(f"no routing decision found in Redis for {card_key}")
    try:
        parsed = json.loads(raw)
    except Exception as exc:
        raise InvalidRoutingAttributeError(f"corrupt routing JSON for {card_key}") from exc
    return validate_routing_decision(parsed)


def complete_routing_lifecycle(card_key: str, *, redis_client: Any) -> None:
    """Delete routing:<card> on task completion (fail closed if Redis is down)."""
    try:
        redis_client.delete(_redis_key(card_key))
    except Exception as exc:
        raise RoutingRedisUnavailableError(f"Redis unavailable cleaning up routing state: {type(exc).__name__}") from exc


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
    routing_table_path: str | pathlib.Path | None = None,
    redis_client: Any = None,
    ledger: AgentEconomicsLedger | None = None,
) -> dict[str, Any]:
    """Compute autonomous fail-closed routing decision, persist to Redis routing:<card> and agent_economics ledger."""
    table = load_routing_table(routing_table_path)
    band_u = str(band or "S2").strip().upper()
    role_l = str(role or "implementer").strip().lower()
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
        # Pick highest-quality available profile if floor exceeds all
        avail = [( _compute_quality_score(p), p) for p in table["profiles"] if p.get("provider_available", False)]
        if not avail:
            raise InvalidRoutingAttributeError("no available provider profile in routing table")
        avail.sort(key=lambda x: x[0], reverse=True)
        chosen_q, chosen = avail[0]
    else:
        # Maximize Q / cost_per_step among profiles clearing quality_floor
        candidates.sort(key=lambda x: x[0], reverse=True)
        _, chosen, chosen_q = candidates[0]

    # Rework escalation (+1 tier on 2 failed sound-input rounds, grader hash mismatch, or 2 REQUEST_CHANGES)
    escalate = input_spec_sound and (failed_rounds >= 2 or grader_hash_mismatch or request_changes >= 2)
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

    now_iso = datetime.now(timezone.utc).isoformat(timespec="seconds")
    prompt_sha = hashlib.sha256(str(prompt_text or card_key).encode("utf-8")).hexdigest()
    decision: dict[str, Any] = {
        "card_key": str(card_key).strip().upper(),
        "family": str(family or "PLT").strip().upper(),
        "role": role_l,
        "band": band_u,
        "flags": flags,
        "tier": str(chosen["tier"]),
        "model": str(chosen["model"]),
        "provider": str(chosen["provider"]),
        "effort": str(chosen["effort"]),
        "thinking_mode": str(chosen["thinking_mode"]),
        "thinking_budget": int(chosen["thinking_budget"]),
        "temperature": float(chosen["temperature"]),
        "max_output_tokens": int(chosen["max_output_tokens"]),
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
        "rationale": f"band={band_u} role={role_l} floor={quality_floor} Q={chosen_q} tier={chosen['tier']} escalate={escalate}",
        "prompt_sha256": prompt_sha,
        "status": "running",
        "updated_at": now_iso,
    }
    validate_routing_decision(decision)

    if redis_client is not None:
        try:
            ttl_s = int(_cfg_mod.model_routing_env()["redis_ttl_s"])
            redis_client.set(_redis_key(card_key), json.dumps(decision, sort_keys=True), ex=ttl_s)
        except Exception as exc:
            raise RoutingRedisUnavailableError(f"Redis unavailable persisting routing state: {type(exc).__name__}") from exc

    if ledger is not None:
        ledger.append(decision)

    return decision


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
    redis_client: Any,
    ledger: AgentEconomicsLedger | None = None,
) -> dict[str, int]:
    """Idempotently assign missing routing decisions and escalate running tasks on rework."""
    assigned = 0
    escalated = 0
    for t in tasks:
        ck = str(t.get("card_key") or "").strip().upper()
        if not ck:
            continue
        raw = redis_client.get(_redis_key(ck))
        if not raw:
            compute_routing_decision(
                card_key=ck,
                family=str(t.get("family") or "PLT"),
                role=str(t.get("role") or "implementer"),
                band=str(t.get("band") or "S2"),
                risk_flags=list(t.get("risk_flags") or []),
                redis_client=redis_client,
                ledger=ledger,
            )
            assigned += 1
        else:
            cur = json.loads(raw)
            req_chg = int(t.get("request_changes") or 0)
            fails = int(t.get("failed_rounds") or 0)
            if (req_chg >= 2 or fails >= 2) and not cur.get("escalated"):
                compute_routing_decision(
                    card_key=ck,
                    family=str(cur.get("family") or "PLT"),
                    role=str(cur.get("role") or "implementer"),
                    band=str(cur.get("band") or "S2"),
                    risk_flags=list(cur.get("flags") or []),
                    failed_rounds=fails,
                    request_changes=req_chg,
                    redis_client=redis_client,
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
        key = f"{rec.get('model', 'unknown')}:{rec.get('band', 'S2')}"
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
    redis_client: Any,
    ledger: AgentEconomicsLedger,
    refused_count: int = 0,
    slot: str = "15m",
) -> str:
    """Render top summary + per-run detail lines strictly from Redis routing:<card> and agent_economics ledger."""
    runs: list[dict[str, Any]] = []
    seen_cards: set[str] = set()
    for k in redis_client.keys("routing:*"):
        raw = redis_client.get(k)
        if raw:
            obj = json.loads(raw)
            runs.append(obj)
            seen_cards.add(str(obj.get("card_key") or ""))
    for rec in ledger.read_all():
        if str(rec.get("card_key") or "") not in seen_cards:
            runs.append(rec)

    by_effort: dict[str, int] = {}
    by_model: dict[str, int] = {}
    running_n = 0
    finished_n = 0
    for r in runs:
        eff = str(r.get("effort") or "unknown")
        mod = str(r.get("model") or "unknown")
        by_effort[eff] = by_effort.get(eff, 0) + 1
        by_model[mod] = by_model.get(mod, 0) + 1
        if str(r.get("status") or "").lower() == "running":
            running_n += 1
        else:
            finished_n += 1

    eff_txt = ", ".join(f"{k}:{v}" for k, v in sorted(by_effort.items())) or "yok"
    mod_txt = ", ".join(f"{k}:{v}" for k, v in sorted(by_model.items())) or "yok"
    header = (
        f"Yönlendirme Özeti ({slot}) — çalışan: {running_n}, tamamlanan: {finished_n}, "
        f"reddedilen: {int(refused_count)} | efor({eff_txt}) | model({mod_txt})"
    )
    lines = [header]
    for r in runs:
        lines.append(
            f"- {r.get('role')} | {r.get('family')} | {r.get('card_key')} | {r.get('model')}({r.get('provider')}) | "
            f"effort={r.get('effort')} | think={r.get('thinking_mode')}:{r.get('thinking_budget')} | "
            f"temp={r.get('temperature')} | max_out={r.get('max_output_tokens')} | ctx={r.get('context_window')} | "
            f"tier={r.get('tier')} | r={r.get('rework_round', 0)} | cost={r.get('estimated_cost_per_step')} | {r.get('status')}"
        )
    return _mask_text("\n".join(lines))


@activity.defn(name="routing_compute_decision")
def routing_compute_decision(payload: dict[str, Any]) -> dict[str, Any]:
    env_cfg = _cfg_mod.model_routing_env()
    redis_cli = _ROUTING_HOOKS.get("redis_client")
    ledger = _ROUTING_HOOKS.get("ledger") or AgentEconomicsLedger(env_cfg["ledger_path"])
    return compute_routing_decision(
        card_key=str(payload.get("card_key") or ""),
        family=str(payload.get("family") or "PLT"),
        role=str(payload.get("role") or "implementer"),
        band=str(payload.get("band") or "S2"),
        risk_flags=list(payload.get("risk_flags") or []),
        prompt_text=str(payload.get("prompt_text") or ""),
        failed_rounds=int(payload.get("failed_rounds") or 0),
        request_changes=int(payload.get("request_changes") or 0),
        redis_client=redis_cli,
        ledger=ledger,
    )


@workflow.defn(name="RoutingDecisionWorkflow")
class RoutingDecisionWorkflow:
    """Native Temporal pre-dispatch routing workflow updating RoutingTier/RoutingModel/RoutingBand."""

    @workflow.run
    async def run(self, cfg: dict[str, Any]) -> dict[str, Any]:
        res = await workflow.execute_activity(
            "routing_compute_decision",
            cfg,
            start_to_close_timeout=timedelta(seconds=30),
        )
        workflow.upsert_search_attributes(
            [
                ROUTING_TIER_SA.value_set(str(res.get("tier") or "T1")),
                ROUTING_MODEL_SA.value_set(str(res.get("model") or "unknown")),
                ROUTING_BAND_SA.value_set(str(res.get("band") or "S2")),
            ]
        )
        return res
