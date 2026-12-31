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


def _current_calibration() -> Mapping[str, Any] | None:
    try:
        from . import quota_calibration as QC

        return QC.latest_calibration()
    except Exception:
        return None


def refill_rate(pace_target: float, burn: float) -> float:
    """%/h refill.

    With calibrated lifetime costs every admission already pays the expected weekly % of
    its whole run, so the bucket refills at the pace target. Slowing it further would
    penalise past burn twice and stall the families. Without calibration the refill slows
    proportionally when the 60-minute burn is above target.
    """
    pace = max(0.0, float(pace_target or 0.0))
    cal = _current_calibration()
    if cal and cal.get("tier_cost_pct"):
        return pace
    if burn > pace > 0.0:
        return pace * (pace / burn)
    return pace


def bucket_capacity(pace: float, cost: float) -> float:
    """Bucket capacity, large enough for every calibrated tier.

    A cheap request (for example a Gate A review) must not truncate the budget saved for
    a more expensive run.
    """
    capacity = max(float(pace or 0.0) * BUCKET_HOURS, float(cost))
    cal = _current_calibration()
    for v in ((cal or {}).get("tier_cost_pct") or {}).values():
        try:
            capacity = max(capacity, float(v))
        except (TypeError, ValueError):
            continue
    return capacity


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


REQUEST_STALE_MINUTES = 7  # a requester not seen for one 5-minute feed tick plus slack yields its turn


def choose_turn(
    rows: list[Mapping[str, Any]],
    *,
    tokens: float,
    refill_per_hr: float,
) -> str | None:
    """Round-robin turn among live requesters that can launch now.

    rows: pending families (requested, not admitted since) with keys
    family, admitted_rank (seconds; None if never admitted), requested_rank (seconds),
    seen_age_s, cost (last requested tier cost), budget_refused (last decision was a budget refusal).

    A holder that cannot launch yields at once: its request went stale (it never came back),
    it was refused by the tier budget, or it cannot afford its tier. The next family in
    round-robin order that can afford its own job takes the turn. A skipped family keeps its
    admitted_at and requested_at, so it keeps its priority for the next turn.
    """
    live = [r for r in rows if float(r.get("seen_age_s") or 0.0) <= REQUEST_STALE_MINUTES * 60]
    live.sort(key=lambda r: (
        r.get("admitted_rank") is not None,
        float(r.get("admitted_rank") or 0.0),
        float(r.get("requested_rank") or 0.0),
        str(r.get("family") or ""),
    ))
    for r in live:
        if r.get("budget_refused"):
            continue
        cost = float(r.get("cost") or 0.0)
        if tokens + 1e-9 >= cost:
            return str(r.get("family") or "").upper()
        # Cannot afford its tier now. It keeps the turn only if it will be able to afford it
        # before any cheaper waiting family could launch; otherwise it yields to that family.
        cheaper = [float(o.get("cost") or 0.0) for o in live if o is not r and not o.get("budget_refused")]
        affordable_cheaper = [c for c in cheaper if tokens + 1e-9 >= c]
        if affordable_cheaper:
            continue
        return str(r.get("family") or "").upper()
    return None


def calibrated_cost(tier: str, *, source: str = "feed", calibration: Mapping[str, Any] | None = None) -> float | None:
    """Expected lifetime weekly-% cost of one run at this tier, from the stored calibration."""
    if calibration is None:
        try:
            from . import quota_calibration as QC

            calibration = QC.latest_calibration()
        except Exception:
            calibration = None
    if not calibration:
        return None
    costs = calibration.get("tier_cost_pct") or {}
    key = "GATE_A" if str(source or "").startswith(("gate_a", "intake")) else str(tier or "").upper()
    val = costs.get(key)
    if val is None and key == "GATE_A":
        val = costs.get(str(tier or "").upper())
    try:
        val = float(val)
    except (TypeError, ValueError):
        return None
    return val if val > 0 else None


def concurrency_verdict(*, calibration: Mapping[str, Any] | None = None, running: int | None = None) -> dict[str, Any] | None:
    """RED concurrency cap from calibration. None when no calibrated cap exists."""
    if calibration is None:
        try:
            from . import quota_calibration as QC

            calibration = QC.latest_calibration()
        except Exception:
            calibration = None
    if not calibration or calibration.get("concurrency_cap") is None:
        return None
    cap = max(1, int(calibration.get("concurrency_cap") or 1))
    if running is None:
        try:
            running = sum(int(v or 0) for v in QB.count_running_agy_by_tier().values())
        except Exception:
            return None
    if int(running) >= cap:
        return {"admit": False, "wait": True, "reason": f"pace_concurrency:{int(running)}>={cap}", "concurrency_cap": cap, "running": int(running)}
    return {"admit": True, "wait": False, "reason": "pace_concurrency_ok", "concurrency_cap": cap, "running": int(running)}


MINIMUM_PROGRESS_TIERS = ("T1", "T2")
STARTUP_RESERVATION_S = 60  # an admitted run may not have started its agy process yet


def _no_running_sessions() -> bool:
    try:
        return sum(int(v or 0) for v in QB.count_running_agy_by_tier().values()) == 0
    except Exception:
        return False


def choose_idle_turn(rows: list[Mapping[str, Any]], *, tokens: float) -> str | None:
    """Turn for the single minimum T1/T2 session while the host is idle and bucket >= 0.

    Families whose run fits in the bucket go first, so the bucket does not borrow needlessly.
    If none fits, the least recently admitted T1/T2 family may borrow. Earlier budget refusals
    do not exclude a family here.
    """
    live = [
        r for r in rows
        if float(r.get("seen_age_s") or 0.0) <= REQUEST_STALE_MINUTES * 60
        and str(r.get("tier") or "T1").upper() in MINIMUM_PROGRESS_TIERS
    ]
    live.sort(key=lambda r: (
        r.get("admitted_rank") is not None,
        float(r.get("admitted_rank") or 0.0),
        float(r.get("requested_rank") or 0.0),
        str(r.get("family") or ""),
    ))
    affordable = [r for r in live if tokens + 1e-9 >= float(r.get("cost") or 0.0)]
    pool = affordable or live
    return str(pool[0].get("family") or "").upper() if pool else None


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
        capacity = bucket_capacity(pace, cost)
        ttl = int(REQUEST_TTL_MINUTES)
        tier_u = str(tier or "").upper().replace("'", "")
        minimum_progress = tier_u in MINIMUM_PROGRESS_TIERS and _no_running_sessions()
        required = 0.0 if minimum_progress else float(cost)
        sql = (
            "BEGIN;"
            f"SELECT pg_advisory_xact_lock(hashtext('{s}.quota_pace'));"
            f"INSERT INTO {s}.quota_pace_bucket (id, tokens, updated_at) VALUES (1, {capacity}, now()) "
            "ON CONFLICT (id) DO UPDATE SET "
            f"tokens = LEAST({capacity}, {s}.quota_pace_bucket.tokens + "
            f"GREATEST(0, EXTRACT(EPOCH FROM (now() - {s}.quota_pace_bucket.updated_at)) / 3600.0 * {rate})), "
            "updated_at = now();"
            f"INSERT INTO {s}.quota_pace_turns (family, requested_at, last_seen_at, request_cost) "
            f"VALUES ('{fam}', now(), now(), {float(cost)}) "
            "ON CONFLICT (family) DO UPDATE SET requested_at = CASE "
            f"WHEN {s}.quota_pace_turns.requested_at < now() - interval '{ttl} minutes' THEN now() "
            f"WHEN {s}.quota_pace_turns.admitted_at IS NOT NULL "
            f"AND {s}.quota_pace_turns.admitted_at >= {s}.quota_pace_turns.requested_at THEN now() "
            f"ELSE {s}.quota_pace_turns.requested_at END, "
            f"last_seen_at = now(), request_cost = {float(cost)}, "
            f"budget_refused = CASE WHEN {s}.quota_pace_turns.budget_refused AND "
            f"(SELECT tokens FROM {s}.quota_pace_bucket WHERE id = 1) + 1e-9 < {required} THEN true ELSE false END;"
            f"SELECT COALESCE(json_agg(json_build_object("
            f"'tier', COALESCE((SELECT e.tier FROM {s}.quota_pace_events e "
            f"WHERE e.family = {s}.quota_pace_turns.family ORDER BY e.ts DESC, e.id DESC LIMIT 1), ''), "
            "'family', family, "
            "'admitted_rank', EXTRACT(EPOCH FROM admitted_at), "
            "'requested_rank', EXTRACT(EPOCH FROM requested_at), "
            "'seen_age_s', EXTRACT(EPOCH FROM (now() - COALESCE(last_seen_at, requested_at))), "
            "'cost', COALESCE(request_cost, 0), "
            "'budget_refused', budget_refused"
            f")), '[]'::json) FROM {s}.quota_pace_turns "
            f"WHERE requested_at >= now() - interval '{ttl} minutes' "
            "AND (admitted_at IS NULL OR admitted_at < requested_at);"
            f"SELECT tokens FROM {s}.quota_pace_bucket WHERE id = 1;"
            "COMMIT;"
        )
        out = self.inner._psql(sql)
        lines = [ln.strip() for ln in out.splitlines() if ln.strip()]
        tokens = float(lines[-1])
        rows_raw = next((ln for ln in reversed(lines[:-1]) if ln.startswith("[")), "[]")
        import json as _json
        rows = _json.loads(rows_raw)
        for r in rows:
            if r.get("admitted_rank") is not None:
                r["admitted_rank"] = float(r["admitted_rank"])
        turn_family = choose_turn(rows, tokens=tokens, refill_per_hr=rate)
        verdict = decide(tokens=tokens, capacity=capacity, cost=cost, family=fam, turn_family=turn_family)
        borrowed = False
        if minimum_progress and tokens >= 0.0:
            for r in rows:
                if str(r.get("family") or "").upper() == fam:
                    r["tier"] = tier_u
            turn_family = choose_idle_turn(rows, tokens=tokens) or fam
            if turn_family != fam:
                verdict = {"admit": False, "wait": True, "reason": f"pace_fairness_turn:{turn_family}"}
            elif tokens + 1e-9 >= float(cost):
                verdict = {"admit": True, "wait": False, "reason": "pace_admitted"}
            else:
                borrowed = True
                verdict = {"admit": True, "wait": False, "reason": "pace_minimum_progress"}
        if consume and verdict["admit"]:
            # The debit is conditional and atomic: concurrent families see the same idle host,
            # but only one may take the minimum-progress slot. A borrowed run records its full
            # lifetime cost, so the bucket goes negative and later runs wait while it refills
            # at the target rate.
            need = "0" if borrowed else repr(float(cost))
            reserve_s = int(STARTUP_RESERVATION_S)
            out = self.inner._psql(
                "BEGIN;"
                f"SELECT pg_advisory_xact_lock(hashtext('{s}.quota_pace'));"
                f"WITH debit AS ("
                f"UPDATE {s}.quota_pace_bucket SET tokens = tokens - {float(cost)}, updated_at = now() "
                f"WHERE id = 1 AND tokens + 1e-9 >= {need} "
                + (
                    f"AND NOT EXISTS (SELECT 1 FROM {s}.quota_pace_turns "
                    f"WHERE admitted_at > clock_timestamp() - interval '{reserve_s} seconds') "
                    f"AND NOT EXISTS (SELECT 1 FROM {s}.quota_pace_events "
                    f"WHERE admitted AND ts > clock_timestamp() - interval '{reserve_s} seconds') "
                    if minimum_progress else ""
                )
                + "RETURNING tokens), turn AS ("
                f"UPDATE {s}.quota_pace_turns SET admitted_at = now(), budget_refused = false "
                f"WHERE family = '{fam}' AND EXISTS (SELECT 1 FROM debit) RETURNING family) "
                "SELECT count(*) FROM turn;"
                "COMMIT;"
            )
            result = [ln.strip() for ln in out.splitlines() if ln.strip()]
            if not result or result[-1] != "1":
                verdict = {"admit": False, "wait": True, "reason": f"pace_concurrency:reservation:{float(tokens):.4f}"}
        if consume and not verdict["admit"] and str(verdict["reason"]).startswith(("pace_bucket:", "hourly_")):
            try:
                self.inner._psql(
                    f"UPDATE {s}.quota_pace_turns SET budget_refused = true WHERE family = '{fam}';"
                )
            except Exception:
                pass
        if consume and verdict["admit"]:
            pass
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


    def charge(
        self,
        *,
        family: str,
        card_key: str,
        tier: str,
        cost: float,
        pace: float,
        burn: float,
        source: str,
    ) -> dict[str, Any]:
        """Debit a non-feed launch from the shared bucket. No family turn is recorded."""
        s = self.schema
        fam = str(family or "").upper().replace("'", "")
        rate = refill_rate(pace, burn)
        capacity = bucket_capacity(pace, cost)
        out = self.inner._psql(
            "BEGIN;"
            f"SELECT pg_advisory_xact_lock(hashtext('{s}.quota_pace'));"
            f"INSERT INTO {s}.quota_pace_bucket (id, tokens, updated_at) VALUES (1, {capacity}, now()) "
            "ON CONFLICT (id) DO UPDATE SET "
            f"tokens = LEAST({capacity}, {s}.quota_pace_bucket.tokens + "
            f"GREATEST(0, EXTRACT(EPOCH FROM (now() - {s}.quota_pace_bucket.updated_at)) / 3600.0 * {rate})), "
            "updated_at = now();"
            f"SELECT tokens FROM {s}.quota_pace_bucket WHERE id = 1;"
            "COMMIT;"
        )
        lines = [ln.strip() for ln in out.splitlines() if ln.strip()]
        tokens = float(lines[-1])
        admit = tokens + 1e-9 >= float(cost)
        if admit:
            debited = self.inner._psql(
                "BEGIN;"
                f"SELECT pg_advisory_xact_lock(hashtext('{s}.quota_pace'));"
                f"UPDATE {s}.quota_pace_bucket SET tokens = tokens - {float(cost)}, updated_at = now() "
                f"WHERE id = 1 AND tokens + 1e-9 >= {float(cost)} RETURNING 1;"
                "COMMIT;"
            )
            admit = any(ln.strip() == "1" for ln in debited.splitlines())
        src = str(source or "launch").replace("'", "")
        reason = f"pace_admitted:{src}" if admit else f"pace_bucket:{tokens:.4f}<{float(cost):.4f}:{src}"
        card = str(card_key or "").replace("'", "")
        try:
            self.inner._psql(
                f"INSERT INTO {s}.quota_pace_events (family, card_key, tier, cost_pct, tokens, burn, pace, admitted, reason) "
                f"VALUES ('{fam}', '{card}', '{str(tier).upper()}', {float(cost)}, {float(tokens)}, {float(burn)}, "
                f"{float(pace)}, {'true' if admit else 'false'}, '{reason}');"
            )
        except Exception:
            pass
        return {"admit": admit, "wait": not admit, "reason": reason, "tokens": tokens, "cost_pct": cost}


def evaluate_pace(decision: Mapping[str, Any], *, consume: bool, store: Any = None) -> dict[str, Any]:
    """Pace verdict for a non-floored dispatch. Outside RED it always admits."""
    band = str(decision.get("quota_band") or "GREEN").upper()
    if band == "AMBER":
        # Ramp step after RED: non-floored work keeps the calibrated concurrency cap.
        conc = concurrency_verdict()
        if conc is not None and conc.get("wait"):
            return {**conc, "reason": str(conc["reason"]).replace("pace_concurrency", "pace_ramp_concurrency", 1)}
        return {"admit": True, "wait": False, "reason": "ramp_amber"}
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
    cal_cost = calibrated_cost(tier, source="feed")
    cost = cal_cost if cal_cost is not None else tier_pct_cost(tier, burn_pct_per_hr=burn, units_by_tier_last_hour=units)
    if pace <= 0.0:
        return {"admit": True, "wait": False, "reason": "pace_target_unknown"}
    conc = concurrency_verdict()
    if conc is not None and conc.get("wait"):
        return {**conc, "burn": burn, "pace": pace, "cost_pct": cost}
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


def charge_launch(
    *,
    family: str,
    card_key: str,
    tier: str,
    source: str,
    store: Any = None,
) -> dict[str, Any]:
    """Charge one non-feed agy launch (Gate A review, drafter, digest) to the RED pace bucket.

    Outside RED it always admits. In RED the launch spends its tier cost from the same bucket the
    feed uses, without taking a round-robin family turn. When the bucket cannot afford it the
    launch waits (never fails); the caller retries later. If pace state is unavailable the launch
    proceeds, as for feed dispatches.
    """
    from . import quota_governor as QG

    try:
        state = QG.get_current_quota_state() or {}
    except Exception as exc:
        return {"admit": True, "wait": False, "reason": f"pace_state_unavailable:{type(exc).__name__}"}
    band = str(state.get("band") or "GREEN").upper()
    if band == "AMBER":
        conc = concurrency_verdict()
        if conc is not None and conc.get("wait"):
            return {**conc, "reason": str(conc["reason"]).replace("pace_concurrency", "pace_ramp_concurrency", 1)}
        return {"admit": True, "wait": False, "reason": "ramp_amber"}
    if band != "RED":
        return {"admit": True, "wait": False, "reason": "pace_not_red"}
    burn = float(state.get("burn_rate_pct_per_hr") or 0.0)
    pace = float(state.get("pace_target_pct_per_hr") or 0.0)
    if pace <= 0.0:
        return {"admit": True, "wait": False, "reason": "pace_target_unknown"}
    try:
        units = QB.PgBudgetStore().units_last_hour()
    except Exception:
        units = {}
    tier_u = str(tier or "").upper()
    cal_cost = calibrated_cost(tier_u, source=source)
    cost = cal_cost if cal_cost is not None else tier_pct_cost(tier_u, burn_pct_per_hr=burn, units_by_tier_last_hour=units)
    conc = concurrency_verdict()
    if conc is not None and conc.get("wait"):
        return {**conc, "cost_pct": cost}
    try:
        st = store or PgPaceStore()
        verdict = st.charge(family=family, card_key=card_key, tier=tier_u, cost=cost, pace=pace, burn=burn, source=source)
    except Exception as exc:
        return {"admit": True, "wait": False, "reason": f"pace_state_unavailable:{type(exc).__name__}"}
    return verdict
