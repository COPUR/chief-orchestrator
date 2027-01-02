"""Per-tier quota rate budget for floored dispatches.

The effort floor still decides the tier. When the quota band is AMBER or RED,
a floored T3/T4 job that does not fit the concurrency or hourly unit budget
waits; it is not downgraded.
"""

from __future__ import annotations

import subprocess
from typing import Any, Mapping

from . import quota_governor as QG

TIER_COST = {"T1": 0.002, "T2": 0.008, "T3": 0.020, "T4": 0.045}
MODEL_TIER = {
    "gemini-4-carbon-low": "T1",
    "gemini-4-neon-medium": "T2",
    "gemini-4-neon-high": "T3",
    "gemini-4-neon-xhigh": "T4",
}

RED_CONCURRENCY = {"T4": 1, "T3": 2}
AMBER_CONCURRENCY = {"T4": 2, "T3": 4}
ESCALATING_SEVERITIES = frozenset({"major", "critical", "blocker", "blocking"})


def debt_severity_escalates(severity: str, finding: str = "") -> bool:
    sev = str(severity or "").strip().lower()
    text = str(finding or "").strip().lower()
    if sev in ESCALATING_SEVERITIES:
        return True
    if "block" in sev or "block" in text:
        return True
    return False


def concurrency_limit(band: str, tier: str) -> int | None:
    band_u = str(band or "").upper()
    tier_u = str(tier or "").upper()
    if band_u == QG.BAND_GREEN or tier_u not in ("T3", "T4"):
        return None
    table = RED_CONCURRENCY if band_u == QG.BAND_RED else AMBER_CONCURRENCY
    return int(table[tier_u])


def hourly_unit_budget(
    *,
    band: str,
    burn_rate: float,
    pace: float,
    units_last_hour: float,
    tier_units_last_hour: float,
    tier_cost: float,
) -> float | None:
    """Hourly unit budget for one tier. None means unlimited (GREEN)."""
    band_u = str(band or "").upper()
    if band_u == QG.BAND_GREEN:
        return None
    burn = float(burn_rate or 0.0)
    pace_v = float(pace or 0.0)
    tier_obs = float(tier_units_last_hour or 0.0)
    cost = float(tier_cost or 0.0)
    if burn <= 0.0 or pace_v <= 0.0:
        base = max(cost, tier_obs)
    else:
        scale = min(1.0, pace_v / burn) if burn > pace_v else 1.0
        share = tier_obs if tier_obs > 0.0 else cost
        base = share * scale
        base = max(base, cost)
    if band_u == QG.BAND_AMBER:
        base *= 2.0
    return round(base, 6)


def admit_floored(
    *,
    band: str,
    tier: str,
    floored: bool,
    running_same_tier: int,
    units_used_hour: float,
    hourly_budget: float | None,
) -> dict[str, Any]:
    tier_u = str(tier or "").upper()
    band_u = str(band or "").upper()
    if not floored or band_u == QG.BAND_GREEN or tier_u not in ("T3", "T4"):
        return {"admit": True, "reason": "not_budgeted", "wait": False}
    limit = concurrency_limit(band_u, tier_u)
    if limit is not None and int(running_same_tier) >= limit:
        return {"admit": False, "wait": True, "reason": f"concurrency:{running_same_tier}>={limit}"}
    cost = TIER_COST.get(tier_u, 0.0)
    if hourly_budget is not None and float(units_used_hour) + cost > float(hourly_budget) + 1e-9:
        return {
            "admit": False,
            "wait": True,
            "reason": f"hourly_units:{float(units_used_hour):.4f}+{cost:.4f}>{float(hourly_budget):.4f}",
        }
    return {"admit": True, "wait": False, "reason": "within_budget"}


def count_running_agy_by_tier() -> dict[str, int]:
    counts = {"T1": 0, "T2": 0, "T3": 0, "T4": 0}
    try:
        p = subprocess.run(["ps", "-eo", "args"], capture_output=True, text=True, timeout=5)
    except (OSError, subprocess.TimeoutExpired):
        return counts
    for line in p.stdout.splitlines():
        if "agy -p" not in line:
            continue
        for model, tier in MODEL_TIER.items():
            if f"--model {model}" in line:
                counts[tier] += 1
                break
    return counts


def lookup_debt_severities(debt_ids: list[str]) -> dict[str, dict[str, str]]:
    ids = [str(d).strip() for d in debt_ids if str(d).strip()]
    if not ids:
        return {}
    quoted = ",".join("'" + i.replace("'", "''") + "'" for i in ids)
    sql = (
        "SELECT debt_id, severity, finding FROM chief_release.debt_ledger "
        f"WHERE debt_id IN ({quoted});"
    )
    try:
        p = subprocess.run(
            ["docker", "exec", "-i", "ah-postgres", "psql", "-X", "-q", "-U", "kaneo", "-d", "temporal", "-At", "-F", "\x1f"],
            input=sql,
            text=True,
            capture_output=True,
            timeout=15,
        )
    except (OSError, subprocess.TimeoutExpired):
        return {}
    if p.returncode != 0:
        return {}
    out: dict[str, dict[str, str]] = {}
    for line in p.stdout.splitlines():
        parts = line.split("\x1f")
        if len(parts) >= 2:
            out[parts[0]] = {"severity": parts[1], "finding": parts[2] if len(parts) > 2 else ""}
    return out


STALLED_ORDER_PREFIX = "00-p0-stalled-"


def prioritized_stalled_cards(orders_dir: str | None = None) -> set[str]:
    """Cards whose intake order is a prioritized stalled backlog item.

    Identified by the 00-p0-stalled- intake filename prefix, or by a Priority line
    that marks the order as stalled backlog. These items stay eligible for retry
    until they actually run; the normal retry window does not expire them.
    """
    import pathlib
    import re

    if orders_dir is None:
        try:
            from . import config as _cfg

            orders_dir = _cfg.chief_feed_env()["orders_dir"]
        except Exception:
            return set()
    root = pathlib.Path(orders_dir)
    cards: set[str] = set()
    if not root.is_dir():
        return cards
    paths = list(root.glob("*.md"))
    debt = root / ".debt-dispatched"
    if debt.is_dir():
        paths += list(debt.glob("*.md"))
    for path in paths:
        if path.name.endswith(".card.md"):
            continue
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        stalled = path.name.startswith(STALLED_ORDER_PREFIX) or bool(
            re.search(r"(?im)^(?:-\s*)?Priority:.*stalled backlog", text)
        )
        if not stalled:
            continue
        m = re.search(r"(?im)^Card:\s*(\S+)", text)
        if m:
            cards.add(m.group(1).strip().upper())
    return cards


class PgBudgetStore:
    def __init__(self) -> None:
        self.inner = QG.PgQuotaStore()

    def record_wait(self, *, family: str, card_key: str, tier: str, band: str, reason: str) -> None:
        sql = (
            f"INSERT INTO {self.inner.schema}.quota_floor_waits (family, card_key, tier, band, reason) "
            f"VALUES (:'family', :'card', :'tier', :'band', :'reason');"
        )
        self.inner._psql(sql, variables={
            "family": family,
            "card": card_key,
            "tier": tier,
            "band": band,
            "reason": reason[:300],
        })

    def waiting_cards(self, *, family: str = "", window_minutes: int = 90) -> set[str]:
        fam = str(family or "").strip().upper()
        sql = (
            f"SELECT DISTINCT upper(card_key) FROM {self.inner.schema}.quota_floor_waits w "
            f"WHERE ts >= now() - (:'mins' || ' minutes')::interval "
            f"AND (:'fam' = '' OR upper(family) = :'fam') "            f"AND NOT EXISTS (SELECT 1 FROM {self.inner.schema}.ledger_exclusions x "
            f"WHERE x.source_table = 'quota_floor_waits' AND x.row_id = w.id) "
            f"AND NOT EXISTS ("
            f"  SELECT 1 FROM {self.inner.schema}.routing_ledger l "
            f"  WHERE upper(l.card_key) = upper(w.card_key) "
            f"  AND l.recorded_at > w.ts "
            f"  AND COALESCE(l.event, '') <> 'routing_refused'"
            f"  AND NOT EXISTS (SELECT 1 FROM {self.inner.schema}.ledger_exclusions x "
            f"  WHERE x.source_table = 'routing_ledger' AND x.row_id = l.id)"
            f");"
        )
        out = self.inner._psql(sql, variables={"mins": str(int(window_minutes)), "fam": fam})
        cards: set[str] = set()
        import re
        for line in out.splitlines():
            token = line.strip().upper()
            if re.fullmatch(r"[A-Z][A-Z0-9]*-[0-9]+", token):
                cards.add(token)
        # Prioritized stalled items do not expire: include them however old their last wait is.
        stalled = prioritized_stalled_cards()
        if stalled:
            try:
                out_all = self.inner._psql(sql, variables={"mins": str(365 * 24 * 60), "fam": fam})
            except Exception:
                out_all = ""
            for line in out_all.splitlines():
                token = line.strip().upper()
                if token in stalled:
                    cards.add(token)
        return cards

    def pace_waiting_cards(self, *, window_minutes: int = 180) -> set[str]:
        """Cards whose latest pace-keeper decision was a wait and that never started an agent since.

        A pace wait (family turn or bucket) releases the card from the chief queue, and the feed
        ledger already marks it fed, so without this the card is never retried.
        """
        s = self.inner.schema
        sql = (
            f"SELECT DISTINCT upper(e.card_key) FROM {s}.quota_pace_events e "
            f"WHERE NOT e.admitted AND e.ts >= now() - (:'mins' || ' minutes')::interval "
            f"AND NOT EXISTS (SELECT 1 FROM {s}.quota_pace_events a WHERE upper(a.card_key) = upper(e.card_key) "
            f"  AND a.admitted AND a.ts > e.ts) "
            f"AND NOT EXISTS (SELECT 1 FROM {s}.quota_pace_events n WHERE upper(n.card_key) = upper(e.card_key) "
            f"  AND NOT n.admitted AND n.ts > e.ts) "
            f"AND NOT EXISTS (SELECT 1 FROM {s}.routing_ledger l WHERE upper(l.card_key) = upper(e.card_key) "
            f"  AND l.recorded_at > e.ts AND l.status = 'dispatched' "
            f"  AND NOT EXISTS (SELECT 1 FROM {s}.ledger_exclusions x WHERE x.source_table = 'routing_ledger' AND x.row_id = l.id))"
        )
        try:
            out = self.inner._psql(sql, variables={"mins": str(int(window_minutes))})
        except Exception:
            return set()
        import re
        cards: set[str] = set()
        for line in out.splitlines():
            token = line.strip().upper()
            if re.fullmatch(r"[A-Z][A-Z0-9]*-[0-9]+", token):
                cards.add(token)
        # Prioritized stalled items do not expire: include them however old their last wait is.
        stalled = prioritized_stalled_cards()
        if stalled:
            try:
                out_all = self.inner._psql(sql, variables={"mins": str(365 * 24 * 60)})
            except Exception:
                out_all = ""
            for line in out_all.splitlines():
                token = line.strip().upper()
                if token in stalled:
                    cards.add(token)
        return cards

    def count_waiting(self, *, window_minutes: int = 60) -> int:
        sql = (
            f"SELECT count(DISTINCT card_key) FROM {self.inner.schema}.quota_floor_waits w "
            f"WHERE ts >= now() - (:'mins' || ' minutes')::interval "
            f"AND NOT EXISTS (SELECT 1 FROM {self.inner.schema}.ledger_exclusions x "
            f"WHERE x.source_table = 'quota_floor_waits' AND x.row_id = w.id);"
        )
        out = self.inner._psql(sql, variables={"mins": str(int(window_minutes))}).strip()
        try:
            return int(out.splitlines()[0])
        except (ValueError, IndexError):
            return 0

    def units_last_hour(self) -> dict[str, float]:
        sql = (
            f"SELECT COALESCE(tier, ''), COALESCE(sum(estimated_cost), 0) "
            f"FROM {self.inner.schema}.routing_ledger "
            f"WHERE recorded_at >= now() - interval '60 minutes' "
            f"AND COALESCE(event, '') <> 'routing_refused' "            f"AND NOT EXISTS (SELECT 1 FROM {self.inner.schema}.ledger_exclusions x "
            f"WHERE x.source_table = 'routing_ledger' AND x.row_id = {self.inner.schema}.routing_ledger.id) "
            f"GROUP BY 1;"
        )
        out = self.inner._psql(sql)
        units = {"T1": 0.0, "T2": 0.0, "T3": 0.0, "T4": 0.0}
        for line in out.splitlines():
            parts = line.split("\x1f")
            if len(parts) >= 2 and parts[0].strip().upper() in units:
                units[parts[0].strip().upper()] = float(parts[1] or 0.0)
        return units


FLOORED_RESERVATION_S = 60  # an admitted floored run may not have started its agy process yet
FLOORED_RESERVATION_REASON = "floored_launch_reservation"


def reserve_floored_launch(
    *,
    family: str,
    card_key: str,
    tier: str,
    running_total: int,
    consume: bool,
    store: Any = None,
) -> dict[str, Any]:
    """Serialize RED floored T3/T4 launches across families.

    Feeds of different families run on their own ticks, and an admitted agy process takes a
    moment to appear in the process list. Without a shared reservation two floored T4 jobs (and
    a minimum-progress T1/T2 run) could all pass the concurrency check in the same second.
    The reservation is a row in quota_pace_events written under the same advisory lock the pace
    keeper uses, so floored and paced launches see each other. Tier floors are not changed:
    a refused job waits and is retried on a later tick.
    """
    tier_u = str(tier or "").upper()
    limit = concurrency_limit("RED", tier_u) or 1
    try:
        from . import quota_pace as _qp

        cal = _qp._current_calibration() or {}
        if cal.get("concurrency_cap") is not None:
            limit = min(limit, max(1, int(cal.get("concurrency_cap") or 1)))
    except Exception:
        pass
    st = store or PgBudgetStore()
    s = st.inner.schema
    fam = str(family or "").upper().replace("'", "")
    card = str(card_key or "").replace("'", "")
    window = int(FLOORED_RESERVATION_S)
    recent_sql = (
        f"SELECT count(*) FROM {s}.quota_pace_events WHERE admitted "
        f"AND ts > clock_timestamp() - interval '{window} seconds'"
    )
    out = st.inner._psql(
        "BEGIN;"
        f"SELECT pg_advisory_xact_lock(hashtext('{s}.quota_pace'));"
        + recent_sql + ";"
        "COMMIT;"
    )
    lines = [ln.strip() for ln in out.splitlines() if ln.strip()]
    recent = int(lines[-1]) if lines and lines[-1].isdigit() else 0
    busy = max(int(running_total or 0), recent)
    if busy >= limit:
        return {"admit": False, "wait": True, "reason": f"floored_concurrency:{busy}>={limit}", "limit": limit}
    if not consume:
        return {"admit": True, "wait": False, "reason": "floored_slot_available", "limit": limit}
    out = st.inner._psql(
        "BEGIN;"
        f"SELECT pg_advisory_xact_lock(hashtext('{s}.quota_pace'));"
        f"WITH ins AS (INSERT INTO {s}.quota_pace_events (family, card_key, tier, admitted, reason) "
        f"SELECT '{fam}', '{card}', '{tier_u}', true, '{FLOORED_RESERVATION_REASON}' "
        f"WHERE ({recent_sql}) < {int(limit)} RETURNING 1) SELECT count(*) FROM ins;"
        "COMMIT;"
    )
    lines = [ln.strip() for ln in out.splitlines() if ln.strip()]
    if not lines or lines[-1] != "1":
        return {"admit": False, "wait": True, "reason": f"floored_concurrency:reservation>={limit}", "limit": limit}
    return {"admit": True, "wait": False, "reason": "floored_reserved", "limit": limit}


def evaluate_admission(decision: Mapping[str, Any], *, consume_pace: bool = False) -> dict[str, Any]:
    band = str(decision.get("quota_band") or "GREEN").upper()
    tier = str(decision.get("tier") or "").upper()
    floored = bool(
        decision.get("debt_escalation")
        or decision.get("escalated")
        or int(decision.get("rework_round") or 0) > 0
    )
    running = count_running_agy_by_tier()
    try:
        units = PgBudgetStore().units_last_hour()
    except Exception:
        units = {"T1": 0.0, "T2": 0.0, "T3": 0.0, "T4": 0.0}
    state = QG.get_current_quota_state() or {}
    burn = float(state.get("burn_rate_pct_per_hr") or 0.0)
    pace = float(state.get("pace_target_pct_per_hr") or 0.0)
    budget = hourly_unit_budget(
        band=band,
        burn_rate=burn,
        pace=pace,
        units_last_hour=sum(units.values()),
        tier_units_last_hour=units.get(tier, 0.0),
        tier_cost=TIER_COST.get(tier, 0.02),
    )
    verdict = admit_floored(
        band=band,
        tier=tier,
        floored=floored,
        running_same_tier=int(running.get(tier, 0)),
        units_used_hour=float(units.get(tier, 0.0)),
        hourly_budget=budget,
    )
    if (
        verdict.get("admit")
        and floored
        and band == "RED"
        and tier in ("T3", "T4")
        and verdict.get("reason") == "within_budget"
    ):
        try:
            slot = reserve_floored_launch(
                family=str(decision.get("family") or ""),
                card_key=str(decision.get("card_key") or ""),
                tier=tier,
                running_total=sum(int(v or 0) for v in running.values()),
                consume=consume_pace,
            )
        except Exception:
            slot = {"admit": True, "wait": False, "reason": "floored_reservation_unavailable"}
        verdict["floored_slot"] = slot
        if slot.get("wait"):
            verdict.update({"admit": False, "wait": True, "reason": str(slot.get("reason"))})
    if verdict.get("admit") and not floored and band in ("RED", "AMBER"):
        from . import quota_pace as _qp

        pace_verdict = _qp.evaluate_pace(decision, consume=consume_pace)
        verdict["pace"] = pace_verdict
        if pace_verdict.get("wait"):
            verdict.update({"admit": False, "wait": True, "reason": str(pace_verdict.get("reason"))})
        else:
            verdict["pace_reason"] = str(pace_verdict.get("reason"))
    verdict.update({
        "band": band,
        "tier": tier,
        "floored": floored,
        "running": running,
        "units_used_hour": units.get(tier, 0.0),
        "hourly_budget": budget,
        "burn": burn,
        "pace": pace,
    })
    return verdict
