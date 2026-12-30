"""RED-band pace keeper for non-floored dispatches.

A Postgres token bucket refills at the weekly pace target (%/h). Each admitted
non-floored dispatch spends the measured %/h cost of its tier: the observed
60-minute burn divided across the tier-weighted dispatches of that hour. When the
60-minute burn is above target the refill slows by target/burn, so the projected
weekly burn converges back to target.

Families take turns: among families that asked in the last REQUEST_TTL_MINUTES and
have not been admitted since, the one admitted least recently goes first. A family
whose turn it is not waits for the next feed tick, so families progress slowly
instead of one family draining the bucket.

Floored (gate-debt / rework) jobs never pass through this keeper; their floors and
per-tier budgets are unchanged.
"""

from __future__ import annotations

from typing import Any, Mapping

from . import quota_budget as QB

REQUEST_TTL_MINUTES = 15
BUCKET_HOURS = 1.0  # bucket holds at most one hour of pace
DEFAULT_PCT_PER_UNIT = 1.0  # used until burn and dispatch history exist


def tier_pct_cost(tier: str, *, burn_pct_per_hr: float, units_by_tier_last_hour: Mapping[str, float]) -> float:
    """Measured %/h cost of one dispatch at this tier."""
    units_total = sum(float(v or 0.0) for v in units_by_tier_last_hour.values())
    if burn_pct_per_hr > 0.0 and units_total > 0.0:
        scale = float(burn_pct_per_hr) / units_total
    else:
        scale = DEFAULT_PCT_PER_UNIT
    return round(QB.TIER_COST.get(str(tier).upper(), 0.008) * scale, 6)


def refill_rate(pace_target: float, burn: float) -> float:
    """%/h refill. Slows proportionally when the 60-minute burn is above target."""
    pace = max(0.0, float(pace_target or 0.0))
    if burn > pace > 0.0:
        return pace * (pace / burn)
    return pace


def decide(
    *,
    tokens: float,
    capacity: float,
    cost: float,
    family: str,
    turn_family: str | None,
) -> dict[str, Any]:
    """Pure decision: fairness first, then bucket."""
    fam = str(family or "").upper()
    if turn_family and turn_family.upper() != fam:
        return {"admit": False, "wait": True, "reason": f"pace_fairness_turn:{turn_family.upper()}"}
    if tokens + 1e-9 < cost:
        return {"admit": False, "wait": True, "reason": f"pace_bucket:{tokens:.4f}<{cost:.4f}"}
    return {"admit": True, "wait": False, "reason": "pace_admitted"}


class PgPaceStore:
    """Pace bucket and family turns in Postgres (agent_economics)."""

    def __init__(self) -> None:
        from .quota_governor import PgQuotaStore

        self.inner = PgQuotaStore()

    @property
    def schema(self) -> str:
        return self.inner.schema

    def admit(
        self,
        *,
        family: str,
        card_key: str,
        tier: str,
        cost: float,
        pace: float,
        burn: float,
        consume: bool,
    ) -> dict[str, Any]:
        """Atomically evaluate fairness + bucket. consume=False is a dry run (feed scan)."""
        s = self.schema
        fam = str(family or "").upper().replace("'", "")
        rate = refill_rate(pace, burn)
        capacity = max(float(pace or 0.0) * BUCKET_HOURS, float(cost))
        ttl = int(REQUEST_TTL_MINUTES)
        sql = (
            "BEGIN;"
            f"SELECT pg_advisory_xact_lock(hashtext('{s}.quota_pace'));"
            f"INSERT INTO {s}.quota_pace_bucket (id, tokens, updated_at) VALUES (1, {capacity}, now()) "
            "ON CONFLICT (id) DO UPDATE SET "
            f"tokens = LEAST({capacity}, {s}.quota_pace_bucket.tokens + "
            f"GREATEST(0, EXTRACT(EPOCH FROM (now() - {s}.quota_pace_bucket.updated_at)) / 3600.0 * {rate})), "
            "updated_at = now();"
            f"INSERT INTO {s}.quota_pace_turns (family, requested_at) VALUES ('{fam}', now()) "
            "ON CONFLICT (family) DO UPDATE SET requested_at = CASE "
            f"WHEN {s}.quota_pace_turns.requested_at < now() - interval '{ttl} minutes' THEN now() "
            f"WHEN {s}.quota_pace_turns.admitted_at IS NOT NULL "
            f"AND {s}.quota_pace_turns.admitted_at >= {s}.quota_pace_turns.requested_at THEN now() "
            f"ELSE {s}.quota_pace_turns.requested_at END;"
            f"SELECT COALESCE((SELECT family FROM {s}.quota_pace_turns "
            f"WHERE requested_at >= now() - interval '{ttl} minutes' "
            "AND (admitted_at IS NULL OR admitted_at < requested_at) "
            "ORDER BY admitted_at NULLS FIRST, requested_at, family LIMIT 1), '-');"
            f"SELECT tokens FROM {s}.quota_pace_bucket WHERE id = 1;"
            "COMMIT;"
        )
        out = self.inner._psql(sql)
        lines = [ln.strip() for ln in out.splitlines() if ln.strip()]
        tokens = float(lines[-1])
        turn_raw = lines[-2] if len(lines) >= 2 else "-"
        turn_family = None if turn_raw == "-" else turn_raw
        verdict = decide(tokens=tokens, capacity=capacity, cost=cost, family=fam, turn_family=turn_family)
        if consume and verdict["admit"]:
            self.inner._psql(
                "BEGIN;"
                f"SELECT pg_advisory_xact_lock(hashtext('{s}.quota_pace'));"
                f"UPDATE {s}.quota_pace_bucket SET tokens = GREATEST(0, tokens - {float(cost)}), updated_at = now() WHERE id = 1;"
                f"UPDATE {s}.quota_pace_turns SET admitted_at = now() WHERE family = '{fam}';"
                "COMMIT;"
            )
        if consume:
            reason = str(verdict["reason"]).replace("'", "")
            card = str(card_key or "").replace("'", "")
            try:
                self.inner._psql(
                    f"INSERT INTO {s}.quota_pace_events (family, card_key, tier, cost_pct, tokens, burn, pace, admitted, reason) "
                    f"VALUES ('{fam}', '{card}', '{str(tier).upper()}', {float(cost)}, {float(tokens)}, {float(burn)}, "
                    f"{float(pace)}, {'true' if verdict['admit'] else 'false'}, '{reason}');"
                )
            except Exception:
                pass
        verdict.update({"tokens": tokens, "cost_pct": cost, "refill_pct_per_hr": rate, "turn_family": turn_family})
        return verdict


def evaluate_pace(decision: Mapping[str, Any], *, consume: bool, store: Any = None) -> dict[str, Any]:
    """Pace verdict for a non-floored dispatch. Outside RED it always admits."""
    band = str(decision.get("quota_band") or "GREEN").upper()
    if band != "RED":
        return {"admit": True, "wait": False, "reason": "pace_not_red"}
    from . import quota_governor as QG

    tier = str(decision.get("tier") or "").upper()
    state = QG.get_current_quota_state() or {}
    burn = float(state.get("burn_rate_pct_per_hr") or 0.0)
    pace = float(state.get("pace_target_pct_per_hr") or 0.0)
    try:
        units = QB.PgBudgetStore().units_last_hour()
    except Exception:
        units = {}
    cost = tier_pct_cost(tier, burn_pct_per_hr=burn, units_by_tier_last_hour=units)
    if pace <= 0.0:
        return {"admit": True, "wait": False, "reason": "pace_target_unknown"}
    try:
        st = store or PgPaceStore()
        verdict = st.admit(
            family=str(decision.get("family") or ""),
            card_key=str(decision.get("card_key") or ""),
            tier=tier,
            cost=cost,
            pace=pace,
            burn=burn,
            consume=consume,
        )
    except Exception as exc:
        # Do not starve families when the pace state is unavailable; the tier caps still apply.
        return {"admit": True, "wait": False, "reason": f"pace_state_unavailable:{type(exc).__name__}"}
    verdict.update({"burn": burn, "pace": pace})
    return verdict
