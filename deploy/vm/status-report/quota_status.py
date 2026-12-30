"""Status-report integration for quota governor telemetry (15m and daily reports).

Standalone data/formatter helper so the main report renderer can include a quota line
without merge conflicts.
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from orchestrator import quota_governor as QG


def get_quota_window_data(
    *,
    window_minutes: int = 15,
    store: Any = None,
    now_utc: datetime | None = None,
) -> dict[str, Any]:
    """Read current quota band, burn vs pace, and routing tier counts for the window."""
    st = store or QG.PgQuotaStore()
    now = (now_utc or datetime.now(timezone.utc)).astimezone(timezone.utc)
    try:
        snaps = st.read_recent_snapshots(window_minutes=90, pool=QG.QUOTA_POOL_GEMINI)
        prev = st.read_latest_band_transition()
        metrics = QG.compute_burn_and_pace(snaps, now_utc=now, pool=QG.QUOTA_POOL_GEMINI)
        state = QG.evaluate_quota_band(
            metrics,
            prev_band=prev.get("band") if prev else None,
            prev_band_entered_at=prev.get("ts") if prev else None,
            now_utc=now,
        )
    except Exception as exc:
        state = QG.evaluate_quota_band(
            {"stale": True, "weekly_remaining_pct": None, "five_hour_remaining_pct": None},
            now_utc=now,
        )
        state["reason"] = f"stale_snapshot:{type(exc).__name__}"
    try:
        tiers = st.read_window_tier_counts(window_minutes=window_minutes)
    except Exception:
        tiers = {t: 0 for t in QG.TIER_ORDER}
    return {
        "window_minutes": int(window_minutes),
        "tier_counts": tiers,
        **state,
    }


def render_quota_window_status(
    *,
    window_minutes: int = 15,
    store: Any = None,
    now_utc: datetime | None = None,
) -> str:
    """Render a compact quota telemetry line for the 15-minute or daily Telegram report."""
    data = get_quota_window_data(window_minutes=window_minutes, store=store, now_utc=now_utc)
    w = data.get("weekly_remaining_pct")
    f = data.get("five_hour_remaining_pct")
    w_s = f"%{w:.0f}" if w is not None else "yok"
    f_s = f"%{f:.0f}" if f is not None else "yok"
    burn = float(data.get("burn_rate_pct_per_hr") or 0.0)
    pace = float(data.get("pace_target_pct_per_hr") or 0.0)
    tiers = data.get("tier_counts") or {}
    tier_str = " ".join(f"{t}={int(tiers.get(t, 0))}" for t in QG.TIER_ORDER)
    label = f"{window_minutes}dk" if window_minutes < 1440 else "günlük"
    stale_tag = " (bayat)" if data.get("stale") else ""
    return (
        f"Kota: Gemini haftalık {w_s}, 5s {f_s} | band={data['band']}{stale_tag} | "
        f"yakım={burn:.2f}%/sa (hedef={pace:.2f}%/sa) | tierler({label}): {tier_str}"
    )
