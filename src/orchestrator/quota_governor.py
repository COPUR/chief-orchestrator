"""Quota-aware model routing governor (Temporal-native + Postgres ledger).

Reads `agy usage` snapshots into `agent_economics.quota_snapshots`, computes 60-minute
burn rate against the weekly pace target, evaluates GREEN/AMBER/RED bands with 15-minute
hysteresis and 20-minute staleness fallback (AMBER), and applies band caps with strict
gate-debt/rework floor precedence.
"""

from __future__ import annotations

from collections import Counter
from datetime import datetime, timedelta, timezone
import os
import pathlib
import re
import shutil
import subprocess
import time
from typing import Any, Mapping, Sequence

QUOTA_POOL_GEMINI = "Gemini Models"
BAND_GREEN = "GREEN"
BAND_AMBER = "AMBER"
BAND_RED = "RED"
VALID_BANDS = frozenset({BAND_GREEN, BAND_AMBER, BAND_RED})

STALE_SNAPSHOT_MINUTES = 20
HYSTERESIS_MINUTES = 15
BURN_WINDOW_MINUTES = 60
WEEKLY_WINDOW_HOURS = 168.0  # Gemini weekly quota window
SCHEDULE_TOLERANCE_PCT = 1.0  # one-point snapshot rounding

AMBER_T1_ROLES = frozenset({
    "docs",
    "triage",
    "labelling",
    "labeling",
    "sync",
    "polling",
    "summary",
})
AMBER_T4_RISK_FLAGS = frozenset({"security", "data-loss", "data_loss"})

DEPTH_SCALES: dict[str, float] = {
    BAND_GREEN: 1.0,
    BAND_AMBER: 0.75,
    BAND_RED: 0.5,
}

TIER_ORDER: tuple[str, ...] = ("T1", "T2", "T3", "T4")

_QUOTA_ERROR_PATTERNS = (
    re.compile(r"\b429\b"),
    re.compile(r"resource_exhausted", re.IGNORECASE),
    re.compile(r"quota\s*(exceeded|exhausted|limit)", re.IGNORECASE),
    re.compile(r"rate\s*limit", re.IGNORECASE),
    re.compile(r"too\s+many\s+requests", re.IGNORECASE),
    re.compile(r"usage\s+limit\s+reached", re.IGNORECASE),
    re.compile(r"capacity\s+exhausted", re.IGNORECASE),
)

_RUNTIME_HOOKS: dict[str, Any] = {
    "store": None,
    "state_override": None,
}
_STATE_CACHE: dict[str, Any] = {"ts": 0.0, "state": None}
_CACHE_TTL_S = 30.0


def set_quota_governor_hooks(*, store: Any = None, state_override: Mapping[str, Any] | None = None) -> dict[str, Any]:
    prev = dict(_RUNTIME_HOOKS)
    if store is not None:
        _RUNTIME_HOOKS["store"] = store
    if state_override is not None:
        _RUNTIME_HOOKS["state_override"] = dict(state_override)
    _STATE_CACHE["ts"] = 0.0
    _STATE_CACHE["state"] = None
    return prev


def clear_quota_governor_hooks() -> None:
    _RUNTIME_HOOKS["store"] = None
    _RUNTIME_HOOKS["state_override"] = None
    _STATE_CACHE["ts"] = 0.0
    _STATE_CACHE["state"] = None


def _tier_rank(tier: str) -> int:
    t = str(tier or "").strip().upper()
    return TIER_ORDER.index(t) if t in TIER_ORDER else -1


def _parse_ts(raw: Any) -> datetime | None:
    if isinstance(raw, datetime):
        return raw if raw.tzinfo else raw.replace(tzinfo=timezone.utc)
    s = str(raw or "").strip()
    if not s:
        return None
    try:
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
        return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def _normalize_window(raw: str) -> str:
    low = str(raw or "").strip().lower()
    if "weekly" in low:
        return "weekly"
    if "five" in low or "5" in low or "five_hour" in low:
        return "five_hour"
    return re.sub(r"[^a-z0-9_]+", "_", low).strip("_") or "unknown"


def is_quota_error_text(text: str) -> bool:
    """Return True if text indicates a quota or HTTP 429 rate-limit error."""
    s = str(text or "")
    if not s:
        return False
    return any(pat.search(s) for pat in _QUOTA_ERROR_PATTERNS)


def parse_agy_usage(stdout: str, *, now_utc: datetime | None = None) -> list[dict[str, Any]]:
    """Parse tab-separated `agy usage` output into normalized snapshot dicts."""
    ts = (now_utc or datetime.now(timezone.utc)).astimezone(timezone.utc)
    ts_iso = ts.isoformat(timespec="seconds")
    rows: list[dict[str, Any]] = []
    for raw_line in str(stdout or "").splitlines():
        line = raw_line.strip()
        if not line or "\t" not in line:
            continue
        parts = [p.strip() for p in raw_line.split("\t")]
        if len(parts) < 3:
            continue
        pool = parts[0]
        window = _normalize_window(parts[1])
        pct_raw = parts[2].rstrip("%").strip()
        try:
            remaining_pct = float(pct_raw)
        except ValueError:
            continue
        reset_raw = parts[3].strip() if len(parts) >= 4 else ""
        reset_dt = _parse_ts(reset_raw)
        rows.append(
            {
                "ts": ts_iso,
                "pool": pool,
                "window": window,
                "remaining_pct": round(max(0.0, min(100.0, remaining_pct)), 4),
                "reset_at": reset_dt.isoformat(timespec="seconds") if reset_dt else None,
            }
        )
    return rows


def run_agy_usage(
    *,
    agy_bin: str | None = None,
    agy_home: str | None = None,
    timeout: int = 20,
    runner: Any = None,
    now_utc: datetime | None = None,
) -> list[dict[str, Any]]:
    """Execute `agy usage` with required SSH_CONNECTION/HOME env and parse rows."""
    from . import config as _cfg

    qenv = _cfg.quota_governor_env()
    home = str(agy_home or qenv["agy_home"] or pathlib.Path.home())
    binary = str(
        agy_bin
        or qenv["agy_bin"]
        or shutil.which("agy")
        or pathlib.Path(home) / ".local" / "bin" / "agy"
    )
    env = dict(os.environ)
    env["HOME"] = home
    env["SSH_CONNECTION"] = qenv["ssh_connection"] or "127.0.0.1 0 127.0.0.1 0"
    exec_fn = runner or subprocess.run
    proc = exec_fn([binary, "usage"], capture_output=True, text=True, timeout=timeout, env=env)
    if getattr(proc, "returncode", 1) != 0:
        err = (getattr(proc, "stderr", "") or getattr(proc, "stdout", "") or "").strip()[:240]
        raise RuntimeError(f"agy usage failed rc={getattr(proc, 'returncode', 1)}: {err}")
    return parse_agy_usage(getattr(proc, "stdout", ""), now_utc=now_utc)


def compute_burn_and_pace(
    snapshots: Sequence[Mapping[str, Any]],
    *,
    now_utc: datetime | None = None,
    pool: str = QUOTA_POOL_GEMINI,
    burn_window_minutes: int = BURN_WINDOW_MINUTES,
    stale_minutes: int = STALE_SNAPSHOT_MINUTES,
) -> dict[str, Any]:
    """Compute weekly burn rate (%/hr over 60m), pace target (%/hr), and staleness."""
    now = (now_utc or datetime.now(timezone.utc)).astimezone(timezone.utc)
    weekly_rows: list[tuple[datetime, Mapping[str, Any]]] = []
    five_hr_rows: list[tuple[datetime, Mapping[str, Any]]] = []

    for row in snapshots:
        if str(row.get("pool") or "").strip() != pool:
            continue
        dt = _parse_ts(row.get("ts"))
        if dt is None:
            continue
        win = _normalize_window(str(row.get("window") or ""))
        if win == "weekly":
            weekly_rows.append((dt, row))
        elif win == "five_hour":
            five_hr_rows.append((dt, row))

    weekly_rows.sort(key=lambda x: x[0])
    five_hr_rows.sort(key=lambda x: x[0])

    if not weekly_rows:
        return {
            "pool": pool,
            "stale": True,
            "age_minutes": None,
            "weekly_remaining_pct": None,
            "five_hour_remaining_pct": None,
            "burn_rate_pct_per_hr": 0.0,
            "pace_target_pct_per_hr": 0.0,
            "hours_to_reset": None,
            "projected_hours_to_exhaustion": None,
            "latest_ts": None,
            "reset_at": None,
            "snapshot_count": 0,
            "burn_span_minutes": 0.0,
            "insufficient_history": True,
        }

    latest_dt, latest_w = weekly_rows[-1]
    age_minutes = max(0.0, (now - latest_dt).total_seconds() / 60.0)
    stale = age_minutes > float(stale_minutes)
    weekly_pct = float(latest_w["remaining_pct"])
    five_hr_pct = float(five_hr_rows[-1][1]["remaining_pct"]) if five_hr_rows else None

    reset_dt = _parse_ts(latest_w.get("reset_at"))
    hours_to_reset: float | None = None
    pace_target = 0.0
    if reset_dt is not None:
        hours_to_reset = max(0.01, (reset_dt - now).total_seconds() / 3600.0)
        pace_target = weekly_pct / hours_to_reset

    # Burn uses whatever history is available inside the last 60 minutes.
    # Fewer than 3 weekly snapshots, or a span under 15 minutes, is insufficient
    # history: the band may not be GREEN (see evaluate_quota_band).
    cutoff = latest_dt - timedelta(minutes=max(1, int(burn_window_minutes)))
    window_rows = [(dt, r) for dt, r in weekly_rows if dt >= cutoff]
    burn_rate = 0.0
    span_minutes = 0.0
    if len(window_rows) >= 2:
        first_dt, first_r = window_rows[0]
        elapsed_s = (latest_dt - first_dt).total_seconds()
        span_minutes = max(0.0, elapsed_s / 60.0)
        if elapsed_s >= 60.0:
            delta = float(first_r["remaining_pct"]) - weekly_pct
            if delta > 0.0:
                burn_rate = delta / (elapsed_s / 3600.0)
    snapshot_count = len(window_rows)
    insufficient_history = snapshot_count < 3 or span_minutes < 15.0

    projected_hrs = (weekly_pct / burn_rate) if burn_rate > 0.0 else None

    # Time-proportional schedule: the share of the weekly quota that should remain
    # if it were spent evenly until the reset. Below it, the week is ahead of pace
    # even when the last hour happened to be idle.
    schedule_remaining = None
    weekly_below_schedule = False
    if hours_to_reset is not None:
        schedule_remaining = 100.0 * min(1.0, float(hours_to_reset) / WEEKLY_WINDOW_HOURS)
        weekly_below_schedule = weekly_pct + SCHEDULE_TOLERANCE_PCT < schedule_remaining

    return {
        "pool": pool,
        "stale": stale,
        "age_minutes": round(age_minutes, 2),
        "weekly_remaining_pct": round(weekly_pct, 4),
        "five_hour_remaining_pct": round(five_hr_pct, 4) if five_hr_pct is not None else None,
        "burn_rate_pct_per_hr": round(burn_rate, 4),
        "pace_target_pct_per_hr": round(pace_target, 4),
        "hours_to_reset": round(hours_to_reset, 4) if hours_to_reset is not None else None,
        "projected_hours_to_exhaustion": round(projected_hrs, 4) if projected_hrs is not None else None,
        "schedule_remaining_pct": round(schedule_remaining, 4) if schedule_remaining is not None else None,
        "weekly_below_schedule": weekly_below_schedule,
        "latest_ts": latest_dt.isoformat(timespec="seconds"),
        "reset_at": reset_dt.isoformat(timespec="seconds") if reset_dt else None,
        "snapshot_count": snapshot_count,
        "burn_span_minutes": round(span_minutes, 2),
        "insufficient_history": insufficient_history,
    }


def evaluate_quota_band(
    metrics: Mapping[str, Any],
    *,
    prev_band: str | None = None,
    prev_band_entered_at: datetime | str | None = None,
    now_utc: datetime | None = None,
    hysteresis_minutes: int = HYSTERESIS_MINUTES,
) -> dict[str, Any]:
    """Evaluate GREEN/AMBER/RED band with 15m hysteresis and stale -> AMBER fallback."""
    now = (now_utc or datetime.now(timezone.utc)).astimezone(timezone.utc)
    stale = bool(metrics.get("stale", True))
    weekly = metrics.get("weekly_remaining_pct")
    five_hr = metrics.get("five_hour_remaining_pct")
    burn = float(metrics.get("burn_rate_pct_per_hr") or 0.0)
    pace = float(metrics.get("pace_target_pct_per_hr") or 0.0)
    hrs_reset = metrics.get("hours_to_reset")
    proj_hrs = metrics.get("projected_hours_to_exhaustion")

    reasons: list[str] = []
    if stale or weekly is None:
        raw_band = BAND_AMBER
        reasons.append("stale_snapshot")
    else:
        weekly_f = float(weekly)
        five_hr_f = float(five_hr) if five_hr is not None else 100.0
        # RED: weekly < 25%, or five-hour < 15%, or severe projected exhaustion
        # (>2x pace, i.e. exhausting in < half the time to reset, or < 24h before reset).
        # Moderate over-pace (pace < burn <= 2*pace) enters AMBER so AMBER stays reachable.
        red_reasons: list[str] = []
        if weekly_f < 25.0:
            red_reasons.append(f"weekly_below_25({weekly_f:.1f}%)")
        if five_hr_f < 15.0:
            red_reasons.append(f"five_hour_below_15({five_hr_f:.1f}%)")
        if burn > 0.0 and hrs_reset is not None:
            if pace > 0.0 and burn > 2.0 * pace:
                red_reasons.append(f"burn_over_2x_pace({burn:.2f}>{2.0 * pace:.2f})")
            elif proj_hrs is not None and float(proj_hrs) < min(float(hrs_reset), 24.0):
                red_reasons.append(f"projected_exhaustion_imminent({float(proj_hrs):.1f}h)")

        amber_reasons: list[str] = []
        if pace > 0.0 and burn > pace:
            amber_reasons.append(f"burn_over_pace({burn:.2f}>{pace:.2f})")
        if weekly_f < 50.0:
            amber_reasons.append(f"weekly_below_50({weekly_f:.1f}%)")
        if five_hr_f < 40.0:
            amber_reasons.append(f"five_hour_below_40({five_hr_f:.1f}%)")

        if bool(metrics.get("weekly_below_schedule")):
            sched = metrics.get("schedule_remaining_pct")
            red_reasons.append(
                f"weekly_below_time_proportional_schedule({weekly_f:.1f}%<{float(sched):.1f}%)"
                if sched is not None else "weekly_below_time_proportional_schedule"
            )

        if red_reasons:
            raw_band = BAND_RED
            reasons.extend(red_reasons)
        elif amber_reasons:
            raw_band = BAND_AMBER
            reasons.extend(amber_reasons)
        else:
            raw_band = BAND_GREEN
            reasons.append("within_pace")

        if bool(metrics.get("insufficient_history")) and raw_band == BAND_GREEN:
            raw_band = BAND_AMBER
            reasons.append(
                f"insufficient_history(snapshots={metrics.get('snapshot_count')},"
                f"span_min={metrics.get('burn_span_minutes')})"
            )

    prev_u = str(prev_band or "").strip().upper()
    prev_dt = _parse_ts(prev_band_entered_at)
    hysteresis_held = False
    effective_band = raw_band

    severity = {BAND_GREEN: 0, BAND_AMBER: 1, BAND_RED: 2}
    if prev_u in VALID_BANDS and prev_u != raw_band and prev_dt is None and severity[raw_band] < severity[prev_u]:
        # An unknown entry time cannot prove that the minimum hold has elapsed.
        effective_band = prev_u
        hysteresis_held = True
        reasons.append(f"hysteresis_hold({prev_u},raw={raw_band},entry_time_unknown)")
    if prev_u in VALID_BANDS and prev_u != raw_band and prev_dt is not None:
        held_minutes = (now - prev_dt).total_seconds() / 60.0
        # Hold only a relaxation (toward GREEN). A move to a stricter band applies immediately,
        # so a GREEN recorded from a single snapshot cannot mask RED burn for 15 minutes.
        relaxing = severity.get(raw_band, 0) < severity.get(prev_u, 0)
        if relaxing and held_minutes < float(hysteresis_minutes):
            effective_band = prev_u
            hysteresis_held = True
            reasons.append(f"hysteresis_hold({prev_u},raw={raw_band},{held_minutes:.1f}m<{hysteresis_minutes}m)")

    transitioned = prev_u in VALID_BANDS and effective_band != prev_u
    return {
        "band": effective_band,
        "raw_band": raw_band,
        "prev_band": prev_u if prev_u in VALID_BANDS else None,
        "transitioned": transitioned,
        "hysteresis_held": hysteresis_held,
        "stale": stale,
        "weekly_remaining_pct": weekly,
        "five_hour_remaining_pct": five_hr,
        "burn_rate_pct_per_hr": round(burn, 4),
        "pace_target_pct_per_hr": round(pace, 4),
        "hours_to_reset": hrs_reset,
        "projected_hours_to_exhaustion": proj_hrs,
        "reason": "; ".join(reasons),
        "evaluated_at": now.isoformat(timespec="seconds"),
    }


def evaluate_quota_band_from_snapshots(
    snapshots: Sequence[Mapping[str, Any]],
    *,
    prev_band: str | None = None,
    prev_band_entered_at: datetime | str | None = None,
    now_utc: datetime | None = None,
    hysteresis_minutes: int = HYSTERESIS_MINUTES,
    metrics: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Require both a minimum band age and sustained improved snapshots before relaxing.

    The recovery interval is derived from persisted snapshots, so every worker and the
    scheduled evaluator agree without storing additional state. Tightening is immediate.
    """
    now = (now_utc or datetime.now(timezone.utc)).astimezone(timezone.utc)
    m = metrics if metrics is not None else compute_burn_and_pace(snapshots, now_utc=now, pool=QUOTA_POOL_GEMINI)
    state = evaluate_quota_band(
        m,
        prev_band=prev_band,
        prev_band_entered_at=prev_band_entered_at,
        now_utc=now,
        hysteresis_minutes=hysteresis_minutes,
    )
    prev_u = str(prev_band or "").strip().upper()
    raw = state["raw_band"]
    severity = {BAND_GREEN: 0, BAND_AMBER: 1, BAND_RED: 2}
    by_severity = {v: k for k, v in severity.items()}
    if (
        prev_u not in VALID_BANDS
        or severity[raw] >= severity[prev_u]
        or state["hysteresis_held"]
        or hysteresis_minutes <= 0
    ):
        return state

    entered = _parse_ts(prev_band_entered_at)
    rows: list[tuple[datetime, Mapping[str, Any]]] = []
    for row in snapshots:
        if str(row.get("pool") or "").strip() != QUOTA_POOL_GEMINI:
            continue
        dt = _parse_ts(row.get("ts"))
        if dt is not None:
            rows.append((dt, row))
    times = sorted(
        {dt for dt, row in rows if _normalize_window(str(row.get("window") or "")) == "weekly"},
        reverse=True,
    )

    effective = prev_u
    stable_minutes = 0.0
    if not state["stale"] and times and entered is not None:
        latest = times[0]
        worst = severity[raw]
        newer = latest
        for t in times:
            # Recorded transition times are truncated to whole seconds.
            if t < entered.replace(microsecond=0):
                break
            if (newer - t).total_seconds() > 600.0:
                # Two or more missing 5-minute observations break continuity.
                break
            past = [row for dt, row in rows if dt <= t]
            historical = evaluate_quota_band(
                compute_burn_and_pace(past, now_utc=t, pool=QUOTA_POOL_GEMINI),
                now_utc=t,
            )["raw_band"]
            candidate = max(worst, severity[historical])
            if candidate >= severity[prev_u]:
                break
            worst = candidate
            newer = t
            stable_minutes = (latest - t).total_seconds() / 60.0
            if stable_minutes >= float(hysteresis_minutes):
                effective = by_severity[worst]
                break

    # Preserve the documented stale-data fallback only after the minimum band age;
    # stale data is handled by evaluate_quota_band above.
    if state["stale"]:
        return state

    # Gradual ramp: RED relaxes at most one step, to AMBER. GREEN needs its own
    # sustained recovery from AMBER, so leaving RED never opens full concurrency at once.
    if prev_u == BAND_RED and effective == BAND_GREEN:
        effective = BAND_AMBER
        state["reason"] += "; ramp_one_step(RED->AMBER)"

    state["band"] = effective
    state["hysteresis_held"] = effective != raw
    state["transitioned"] = effective != prev_u
    if effective != raw:
        state["reason"] += (
            f"; hysteresis_hold({prev_u},raw={raw},stable={stable_minutes:.1f}m,"
            f"required={hysteresis_minutes}m)"
        )
    return state


def apply_quota_cap(
    *,
    scored_tier: str,
    quota_band: str,
    role: str,
    risk_flags: Sequence[str] = (),
    has_floor: bool = False,
    floor_tier: str | None = None,
) -> dict[str, Any]:
    """Apply quota band cap to scored tier. A gate-debt/rework floor always beats a cap."""
    orig = str(scored_tier or "").strip().upper()
    band = str(quota_band or "").strip().upper()
    if orig not in TIER_ORDER:
        raise ValueError(f"invalid scored_tier: {scored_tier!r}")
    if band not in VALID_BANDS:
        raise ValueError(f"invalid quota_band: {quota_band!r}")

    role_l = str(role or "").strip().lower()
    flags_l = {str(f).strip().lower() for f in (risk_flags or ()) if str(f).strip()}

    cap_reason = "no_cap"
    if band == BAND_GREEN:
        cap_tier = "T4"
    elif band == BAND_AMBER:
        if role_l in AMBER_T1_ROLES or bool(flags_l & AMBER_T1_ROLES):
            cap_tier = "T1"
            cap_reason = "amber_low_complexity_role_t1"
        elif has_floor or bool(flags_l & AMBER_T4_RISK_FLAGS):
            cap_tier = "T4"
            cap_reason = "amber_t4_allowed_floor_or_risk"
        else:
            # Ramp step after RED: non-floored work stays on T1/T2 until GREEN.
            cap_tier = "T2"
            cap_reason = "amber_ramp_cap_t2"
    else:  # RED
        if has_floor:
            cap_tier = "T4"
            cap_reason = "red_t4_allowed_floor"
        elif orig == "T2":
            # The score chose T2 because T1 carbon does not meet the quality floor.
            cap_tier = "T2"
            cap_reason = "red_t2_score_needs_t2"
        else:
            # Non-floored T1, or T3/T4 capped down: prefer T1 carbon in RED.
            cap_tier = "T1"
            cap_reason = "red_prefer_t1"

    scored_rank = _tier_rank(orig)
    cap_rank = _tier_rank(cap_tier)
    capped_rank = min(scored_rank, cap_rank)
    floor_applied = False

    if has_floor:
        eff_floor = str(floor_tier or orig).strip().upper()
        floor_rank = _tier_rank(eff_floor)
        if floor_rank > capped_rank:
            capped_rank = floor_rank
            floor_applied = True
            cap_reason = f"{cap_reason}_floor_preserved({eff_floor})"

    capped_tier = TIER_ORDER[capped_rank]
    return {
        "original_tier": orig,
        "quota_band": band,
        "cap_tier": cap_tier,
        "capped_tier": capped_tier,
        "quota_capped": capped_tier != orig,
        "floor_applied": floor_applied,
        "depth_scale": DEPTH_SCALES[band],
        "reason": cap_reason,
    }


def scale_thinking_and_output(
    thinking_mode: str,
    thinking_budget: int,
    max_output_tokens: int,
    quota_band: str,
) -> tuple[str, int, int]:
    """Scale thinking budget and max output tokens according to the active quota band."""
    band = str(quota_band or BAND_GREEN).strip().upper()
    scale = DEPTH_SCALES.get(band, 1.0)
    mode = str(thinking_mode or "off")
    tb = int(thinking_budget or 0)
    mo = int(max_output_tokens or 2048)
    if scale >= 1.0:
        return mode, tb, mo
    scaled_tb = int(round(tb * scale)) if tb > 0 else 0
    scaled_mo = max(1024, int(round(mo * scale)))
    return mode, scaled_tb, scaled_mo


class PgQuotaStore:
    """Append-only Postgres store for quota snapshots and band history in agent_economics."""

    def __init__(
        self,
        *,
        schema: str | None = None,
        container: str | None = None,
        db: str | None = None,
        user: str | None = None,
    ) -> None:
        from . import agent_economics_ledger as _ael

        env = _ael._pg_env()
        self.schema = schema or env["schema"] or "agent_economics"
        self.container = container or env["container"] or "ah-postgres"
        self.db = db or env["db"] or "agent_economics"
        self.user = user or env["user"] or "agent_economics_writer"

    def _psql(self, sql: str, variables: Mapping[str, str] | None = None, timeout: int = 30) -> str:
        from .test_isolation import refuse_production_write

        refuse_production_write(self.schema, sql, db=self.db)
        cmd = [
            "docker",
            "exec",
            "-i",
            self.container,
            "psql",
            "-X",
            "-q",
            "-v",
            "ON_ERROR_STOP=1",
            "-U",
            self.user,
            "-d",
            self.db,
            "-At",
            "-F",
            "\x1f",
        ]
        for k, v in (variables or {}).items():
            cmd += ["-v", f"{k}={v}"]
        p = subprocess.run(cmd, input=sql, text=True, capture_output=True, timeout=timeout)
        if p.returncode != 0:
            raise RuntimeError(f"psql quota store failed rc={p.returncode}: {(p.stderr or p.stdout).strip()[:240]}")
        return p.stdout

    def insert_snapshots(self, rows: Sequence[Mapping[str, Any]]) -> int:
        inserted = 0
        for row in rows:
            sql = (
                f'INSERT INTO {self.schema}.quota_snapshots (ts, pool, "window", remaining_pct, reset_at, source) '
                f"VALUES (:'ts'::timestamptz, :'pool', :'win', :'pct'::double precision, "
                f"NULLIF(:'reset_at', '')::timestamptz, :'source');"
            )
            self._psql(
                sql,
                variables={
                    "ts": str(row.get("ts") or datetime.now(timezone.utc).isoformat(timespec="seconds")),
                    "pool": str(row["pool"]),
                    "win": str(row["window"]),
                    "pct": str(float(row["remaining_pct"])),
                    "reset_at": str(row.get("reset_at") or ""),
                    "source": str(row.get("source") or "live"),
                },
            )
            inserted += 1
        return inserted

    def read_recent_snapshots(
        self,
        *,
        window_minutes: int = 90,
        pool: str = QUOTA_POOL_GEMINI,
    ) -> list[dict[str, Any]]:
        sql = (
            f'SELECT ts, pool, "window", remaining_pct, COALESCE(reset_at::text, \'\') '
            f"FROM {self.schema}.quota_snapshots "
            f"WHERE pool = :'pool' AND ts >= now() - (:'mins' || ' minutes')::interval "
            f"ORDER BY ts ASC;"
        )
        out = self._psql(sql, variables={"pool": pool, "mins": str(max(1, int(window_minutes)))})
        rows: list[dict[str, Any]] = []
        for line in out.splitlines():
            if not line.strip():
                continue
            parts = line.split("\x1f")
            if len(parts) < 5:
                continue
            rows.append(
                {
                    "ts": parts[0],
                    "pool": parts[1],
                    "window": parts[2],
                    "remaining_pct": float(parts[3]),
                    "reset_at": parts[4] or None,
                }
            )
        return rows

    def read_latest_band_transition(self) -> dict[str, Any] | None:
        sql = (
            f"SELECT ts, band, COALESCE(prev_band, ''), COALESCE(raw_band, ''), "
            f"COALESCE(weekly_remaining_pct::text, ''), COALESCE(five_hour_remaining_pct::text, ''), "
            f"COALESCE(burn_rate_pct_per_hr::text, '0'), COALESCE(pace_target_pct_per_hr::text, '0'), "
            f"COALESCE(hours_to_reset::text, ''), COALESCE(reason, ''), alerted "
            f"FROM {self.schema}.quota_band_history "
            f"ORDER BY ts DESC, id DESC LIMIT 1;"
        )
        out = self._psql(sql).strip()
        if not out:
            return None
        parts = out.splitlines()[0].split("\x1f")
        if len(parts) < 11:
            return None
        return {
            "ts": parts[0],
            "band": parts[1],
            "prev_band": parts[2] or None,
            "raw_band": parts[3] or parts[1],
            "weekly_remaining_pct": float(parts[4]) if parts[4] else None,
            "five_hour_remaining_pct": float(parts[5]) if parts[5] else None,
            "burn_rate_pct_per_hr": float(parts[6]) if parts[6] else 0.0,
            "pace_target_pct_per_hr": float(parts[7]) if parts[7] else 0.0,
            "hours_to_reset": float(parts[8]) if parts[8] else None,
            "reason": parts[9],
            "alerted": parts[10].lower() in ("t", "true", "1"),
        }

    def record_band_transition(self, state: Mapping[str, Any], *, alerted: bool = False) -> None:
        sql = (
            f"INSERT INTO {self.schema}.quota_band_history "
            f"(ts, band, prev_band, raw_band, weekly_remaining_pct, five_hour_remaining_pct, "
            f"burn_rate_pct_per_hr, pace_target_pct_per_hr, hours_to_reset, reason, alerted) "
            f"VALUES (:'ts'::timestamptz, :'band', NULLIF(:'prev_band', ''), :'raw_band', "
            f"NULLIF(:'weekly', '')::double precision, NULLIF(:'five_hr', '')::double precision, "
            f":'burn'::double precision, :'pace'::double precision, "
            f"NULLIF(:'hrs', '')::double precision, :'reason', :'alerted'::boolean);"
        )
        self._psql(
            sql,
            variables={
                "ts": str(state.get("evaluated_at") or datetime.now(timezone.utc).isoformat(timespec="seconds")),
                "band": str(state["band"]),
                "prev_band": str(state.get("prev_band") or ""),
                "raw_band": str(state.get("raw_band") or state["band"]),
                "weekly": "" if state.get("weekly_remaining_pct") is None else str(state["weekly_remaining_pct"]),
                "five_hr": "" if state.get("five_hour_remaining_pct") is None else str(state["five_hour_remaining_pct"]),
                "burn": str(float(state.get("burn_rate_pct_per_hr") or 0.0)),
                "pace": str(float(state.get("pace_target_pct_per_hr") or 0.0)),
                "hrs": "" if state.get("hours_to_reset") is None else str(state["hours_to_reset"]),
                "reason": str(state.get("reason") or "")[:400],
                "alerted": "true" if alerted else "false",
            },
        )

    def read_window_tier_counts(self, *, window_minutes: int = 15) -> dict[str, int]:
        sql = (
            f"SELECT COALESCE(tier, 'unknown'), count(*) "
            f"FROM {self.schema}.routing_ledger "
            f"WHERE recorded_at >= now() - (:'mins' || ' minutes')::interval "
            f"AND COALESCE(event, '') <> 'routing_refused' "            f"AND NOT EXISTS (SELECT 1 FROM {self.schema}.ledger_exclusions x "
            f"WHERE x.source_table = 'routing_ledger' AND x.row_id = {self.schema}.routing_ledger.id) "
            f"GROUP BY 1;"
        )
        out = self._psql(sql, variables={"mins": str(max(1, int(window_minutes)))})
        counts = {t: 0 for t in TIER_ORDER}
        for line in out.splitlines():
            if not line.strip():
                continue
            parts = line.split("\x1f")
            if len(parts) >= 2:
                t = parts[0].strip().upper()
                if t in counts:
                    counts[t] = int(parts[1])
        return counts


def _governor_runtime_active() -> bool:
    if _RUNTIME_HOOKS.get("state_override") is not None or _RUNTIME_HOOKS.get("store") is not None:
        return True
    from . import config as _cfg

    qenv = _cfg.quota_governor_env()
    if qenv["disabled"] in ("1", "true", "yes"):
        return False
    return bool(qenv["pg_db"] or qenv["enabled"] in ("1", "true", "yes"))


def get_current_quota_state(*, now_utc: datetime | None = None, use_cache: bool = True) -> dict[str, Any] | None:
    """Return the current evaluated quota state, or None when governor is inactive (unit tests)."""
    override = _RUNTIME_HOOKS.get("state_override")
    if override is not None:
        return dict(override)
    if not _governor_runtime_active():
        return None
    now_mono = time.monotonic()
    if use_cache and _STATE_CACHE["state"] is not None and (now_mono - float(_STATE_CACHE["ts"])) < _CACHE_TTL_S:
        return dict(_STATE_CACHE["state"])
    store = _RUNTIME_HOOKS.get("store") or PgQuotaStore()
    try:
        snaps = store.read_recent_snapshots(window_minutes=90, pool=QUOTA_POOL_GEMINI)
        prev = store.read_latest_band_transition()
        metrics = compute_burn_and_pace(snaps, now_utc=now_utc, pool=QUOTA_POOL_GEMINI)
        state = evaluate_quota_band_from_snapshots(
            snaps,
            prev_band=prev.get("band") if prev else None,
            prev_band_entered_at=prev.get("ts") if prev else None,
            now_utc=now_utc,
            metrics=metrics,
        )
    except Exception as exc:
        state = evaluate_quota_band(
            {"stale": True, "weekly_remaining_pct": None, "five_hour_remaining_pct": None},
            now_utc=now_utc,
        )
        state["reason"] = f"stale_snapshot:store_error({type(exc).__name__})"
    _STATE_CACHE["ts"] = now_mono
    _STATE_CACHE["state"] = dict(state)
    return state


def render_quota_window_status(
    *,
    window_minutes: int = 15,
    store: Any = None,
    now_utc: datetime | None = None,
) -> str:
    """Render a compact quota telemetry line for the 15-minute or daily Telegram report."""
    st = store or PgQuotaStore()
    now = (now_utc or datetime.now(timezone.utc)).astimezone(timezone.utc)
    try:
        snaps = st.read_recent_snapshots(window_minutes=90, pool=QUOTA_POOL_GEMINI)
        prev = st.read_latest_band_transition()
        metrics = compute_burn_and_pace(snaps, now_utc=now, pool=QUOTA_POOL_GEMINI)
        state = evaluate_quota_band_from_snapshots(
            snaps,
            prev_band=prev.get("band") if prev else None,
            prev_band_entered_at=prev.get("ts") if prev else None,
            now_utc=now,
            metrics=metrics,
        )
    except Exception as exc:
        state = evaluate_quota_band(
            {"stale": True, "weekly_remaining_pct": None, "five_hour_remaining_pct": None},
            now_utc=now,
        )
        state["reason"] = f"stale_snapshot:{type(exc).__name__}"
    try:
        tiers = st.read_window_tier_counts(window_minutes=window_minutes)
    except Exception:
        tiers = {t: 0 for t in TIER_ORDER}
    w = state.get("weekly_remaining_pct")
    f = state.get("five_hour_remaining_pct")
    w_s = f"%{w:.0f}" if w is not None else "yok"
    f_s = f"%{f:.0f}" if f is not None else "yok"
    burn = float(state.get("burn_rate_pct_per_hr") or 0.0)
    pace = float(state.get("pace_target_pct_per_hr") or 0.0)
    tier_str = " ".join(f"{t}={int(tiers.get(t, 0))}" for t in TIER_ORDER)
    label = f"{window_minutes}dk" if window_minutes < 1440 else "günlük"
    stale_tag = " (bayat)" if state.get("stale") else ""
    return (
        f"Kota: Gemini haftalık {w_s}, 5s {f_s} | band={state['band']}{stale_tag} | "
        f"yakım={burn:.2f}%/sa (hedef={pace:.2f}%/sa) | tierler({label}): {tier_str}"
        f" | bekleyen_floored={_waiting_floored(window_minutes)}"
    )


def _waiting_floored(window_minutes: int) -> int:
    try:
        from . import quota_budget as _qb
        return int(_qb.PgBudgetStore().count_waiting(window_minutes=window_minutes))
    except Exception:
        return 0
