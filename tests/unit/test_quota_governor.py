"""Unit tests for quota-aware model routing governor."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import importlib.util
import pathlib
import pytest

from orchestrator import model_routing as MR
from orchestrator import quota_governor as QG
from orchestrator import quota_governor_wf as QGW


SAMPLE_USAGE = """Gemini Models\tWeekly Limit Remaining\t79%\t2027-01-05T23:13:42Z
Gemini Models\tFive Hour Limit Remaining\t85%\t2026-12-30T16:02:03Z
Claude and GPT models\tWeekly Limit Remaining\t99%\t2027-01-05T20:22:10Z
Claude and GPT models\tFive Hour Limit Remaining\t100%\t
"""


class FakeQuotaStore:
    def __init__(self) -> None:
        self.snapshots: list[dict] = []
        self.transitions: list[dict] = []
        self.tier_counts: dict[str, int] = {"T1": 2, "T2": 4, "T3": 1, "T4": 0}

    def insert_snapshots(self, rows) -> int:
        self.snapshots.extend(rows)
        return len(rows)

    def read_recent_snapshots(self, *, window_minutes: int = 90, pool: str = QG.QUOTA_POOL_GEMINI):
        return [r for r in self.snapshots if r["pool"] == pool]

    def read_latest_band_transition(self):
        return self.transitions[-1] if self.transitions else None

    def record_band_transition(self, state, *, alerted: bool = False) -> None:
        self.transitions.append({"ts": state["evaluated_at"], "alerted": alerted, **state})

    def read_window_tier_counts(self, *, window_minutes: int = 15):
        return dict(self.tier_counts)


def test_parse_agy_usage():
    now = datetime(2026, 12, 30, 14, 10, tzinfo=timezone.utc)
    rows = QG.parse_agy_usage(SAMPLE_USAGE, now_utc=now)
    assert len(rows) == 4
    assert rows[0]["pool"] == "Gemini Models"
    assert rows[0]["window"] == "weekly"
    assert rows[0]["remaining_pct"] == 79.0
    assert rows[0]["reset_at"] == "2027-01-05T23:13:42+00:00"
    assert rows[1]["window"] == "five_hour"
    assert rows[1]["remaining_pct"] == 85.0
    assert rows[3]["reset_at"] is None


def test_burn_pace_and_band_green_amber_red():
    now = datetime(2026, 12, 30, 14, 10, tzinfo=timezone.utc)
    reset = (now + timedelta(hours=100)).isoformat(timespec="seconds")

    # GREEN: weekly 80%, 5h 85%, pace = 0.8%/hr, burn = 0.5%/hr <= pace
    snaps_green = [
        {"ts": (now - timedelta(minutes=60)).isoformat(), "pool": QG.QUOTA_POOL_GEMINI, "window": "weekly", "remaining_pct": 80.5, "reset_at": reset},
        {"ts": (now - timedelta(minutes=30)).isoformat(), "pool": QG.QUOTA_POOL_GEMINI, "window": "weekly", "remaining_pct": 80.25, "reset_at": reset},
        {"ts": now.isoformat(), "pool": QG.QUOTA_POOL_GEMINI, "window": "weekly", "remaining_pct": 80.0, "reset_at": reset},
        {"ts": now.isoformat(), "pool": QG.QUOTA_POOL_GEMINI, "window": "five_hour", "remaining_pct": 85.0, "reset_at": reset},
    ]
    m_green = QG.compute_burn_and_pace(snaps_green, now_utc=now)
    assert not m_green["stale"]
    assert m_green["burn_rate_pct_per_hr"] == pytest.approx(0.5, abs=0.05)
    assert m_green["pace_target_pct_per_hr"] == pytest.approx(0.8, abs=0.05)
    b_green = QG.evaluate_quota_band(m_green, now_utc=now)
    assert b_green["band"] == "GREEN"

    # AMBER: burn 1.2%/hr > pace 0.8%/hr (but <= 2*pace)
    snaps_amber = [
        {"ts": (now - timedelta(minutes=60)).isoformat(), "pool": QG.QUOTA_POOL_GEMINI, "window": "weekly", "remaining_pct": 81.2, "reset_at": reset},
        {"ts": (now - timedelta(minutes=30)).isoformat(), "pool": QG.QUOTA_POOL_GEMINI, "window": "weekly", "remaining_pct": 80.6, "reset_at": reset},
        {"ts": now.isoformat(), "pool": QG.QUOTA_POOL_GEMINI, "window": "weekly", "remaining_pct": 80.0, "reset_at": reset},
        {"ts": now.isoformat(), "pool": QG.QUOTA_POOL_GEMINI, "window": "five_hour", "remaining_pct": 85.0, "reset_at": reset},
    ]
    b_amber = QG.evaluate_quota_band(QG.compute_burn_and_pace(snaps_amber, now_utc=now), now_utc=now)
    assert b_amber["band"] == "AMBER"

    # AMBER: five_hour < 40% even if burn == 0
    b_amber_5h = QG.evaluate_quota_band(
        {"stale": False, "weekly_remaining_pct": 70.0, "five_hour_remaining_pct": 35.0, "burn_rate_pct_per_hr": 0.0, "pace_target_pct_per_hr": 0.7, "hours_to_reset": 100.0},
        now_utc=now,
    )
    assert b_amber_5h["band"] == "AMBER"

    # RED: weekly < 25%
    b_red_w = QG.evaluate_quota_band(
        {"stale": False, "weekly_remaining_pct": 24.0, "five_hour_remaining_pct": 80.0, "burn_rate_pct_per_hr": 0.1, "pace_target_pct_per_hr": 0.5, "hours_to_reset": 48.0},
        now_utc=now,
    )
    assert b_red_w["band"] == "RED"

    # RED: five_hour < 15%
    b_red_5h = QG.evaluate_quota_band(
        {"stale": False, "weekly_remaining_pct": 70.0, "five_hour_remaining_pct": 14.0, "burn_rate_pct_per_hr": 0.1, "pace_target_pct_per_hr": 0.7, "hours_to_reset": 100.0},
        now_utc=now,
    )
    assert b_red_5h["band"] == "RED"

    # RED: severe burn (>2x pace)
    b_red_burn = QG.evaluate_quota_band(
        {"stale": False, "weekly_remaining_pct": 79.0, "five_hour_remaining_pct": 85.0, "burn_rate_pct_per_hr": 3.0, "pace_target_pct_per_hr": 0.5, "hours_to_reset": 158.0, "projected_hours_to_exhaustion": 26.3},
        now_utc=now,
    )
    assert b_red_burn["band"] == "RED"


def test_stale_snapshot_defaults_to_amber():
    now = datetime(2026, 12, 30, 14, 30, tzinfo=timezone.utc)
    old = (now - timedelta(minutes=25)).isoformat()
    reset = (now + timedelta(hours=100)).isoformat()
    snaps = [
        {"ts": old, "pool": QG.QUOTA_POOL_GEMINI, "window": "weekly", "remaining_pct": 90.0, "reset_at": reset},
        {"ts": old, "pool": QG.QUOTA_POOL_GEMINI, "window": "five_hour", "remaining_pct": 90.0, "reset_at": reset},
    ]
    metrics = QG.compute_burn_and_pace(snaps, now_utc=now)
    assert metrics["stale"] is True
    band = QG.evaluate_quota_band(metrics, now_utc=now)
    assert band["band"] == "AMBER"
    assert "stale_snapshot" in band["reason"]


def test_hysteresis_holds_band_for_15_minutes():
    now = datetime(2026, 12, 30, 14, 30, tzinfo=timezone.utc)
    green_metrics = {
        "stale": False, "weekly_remaining_pct": 80.0, "five_hour_remaining_pct": 85.0,
        "burn_rate_pct_per_hr": 0.1, "pace_target_pct_per_hr": 0.8, "hours_to_reset": 100.0,
    }
    held = QG.evaluate_quota_band(
        green_metrics, prev_band="AMBER", prev_band_entered_at=now - timedelta(minutes=10), now_utc=now
    )
    assert held["band"] == "AMBER"
    assert held["raw_band"] == "GREEN"
    assert held["hysteresis_held"] is True
    assert held["transitioned"] is False

    released = QG.evaluate_quota_band(
        green_metrics, prev_band="AMBER", prev_band_entered_at=now - timedelta(minutes=16), now_utc=now
    )
    assert released["band"] == "GREEN"
    assert released["hysteresis_held"] is False
    assert released["transitioned"] is True


def test_cap_and_floor_precedence_in_routing():
    # GREEN: S4 implementer stays T4, full depth
    d_green = MR.compute_routing_decision(
        card_key="PLT-900", family="PLT", role="implementer", band="S4", quota_band="GREEN"
    )
    assert d_green["original_tier"] == "T4"
    assert d_green["tier"] == "T4"
    assert d_green["capped_tier"] == "T4"
    assert d_green["quota_capped"] is False
    assert d_green["thinking_budget"] == 16384

    # AMBER: S4 implementer without floor/security -> capped at T2 (ramp step), depth scaled 0.75
    d_amber = MR.compute_routing_decision(
        card_key="PLT-901", family="PLT", role="implementer", band="S4", quota_band="AMBER"
    )
    assert d_amber["original_tier"] == "T4"
    assert d_amber["tier"] == "T2"
    assert d_amber["capped_tier"] == "T2"
    assert d_amber["quota_capped"] is True
    assert d_amber["thinking_budget"] == int(round(4096 * 0.75))
    assert "quota_band=AMBER" in d_amber["rationale"]

    # AMBER: security risk flag -> keeps T4
    d_amber_sec = MR.compute_routing_decision(
        card_key="PLT-902", family="PLT", role="implementer", band="S4", risk_flags=["security"], quota_band="AMBER"
    )
    assert d_amber_sec["tier"] == "T4"
    assert d_amber_sec["quota_capped"] is False

    # AMBER: docs/triage/labelling/sync -> forced to T1
    for role in ("docs", "triage", "labelling", "sync"):
        d_low = MR.compute_routing_decision(
            card_key="PLT-903", family="PLT", role=role, band="S3", quota_band="AMBER"
        )
        assert d_low["tier"] == "T1", f"expected T1 for {role} in AMBER"

    # RED: regular S4 implementer -> prefers T1 carbon, depth scaled 0.5
    d_red = MR.compute_routing_decision(
        card_key="PLT-904", family="PLT", role="implementer", band="S4", quota_band="RED"
    )
    assert d_red["original_tier"] == "T4"
    assert d_red["tier"] == "T1"
    assert d_red["capped_tier"] == "T1"
    assert d_red["quota_capped"] is True
    assert d_red["thinking_budget"] == 0 and d_red["thinking_mode"] == "off"  # T1 carbon runs thinking off

    # RED + gate-debt floor: floor ALWAYS beats cap -> stays T4
    d_red_debt = MR.compute_routing_decision(
        card_key="PLT-905", family="PLT", role="implementer", band="S3", debt_ids=["DEBT-PLT-1"], quota_band="RED"
    )
    assert d_red_debt["original_tier"] == "T4"
    assert d_red_debt["tier"] == "T4"
    assert d_red_debt["capped_tier"] == "T4"
    assert d_red_debt["quota_capped"] is False

    memo = MR.build_routing_memo(d_red)
    assert memo["original_tier"] == "T4"
    assert memo["quota_band"] == "RED"
    assert memo["capped_tier"] == "T1"
    assert memo["quota_capped"] is True


def test_quota_error_detection():
    assert QG.is_quota_error_text("HTTP 429 Too Many Requests")
    assert QG.is_quota_error_text("google.api_core.exceptions.ResourceExhausted: RESOURCE_EXHAUSTED")
    assert QG.is_quota_error_text("Quota exceeded for Gemini Models")
    assert not QG.is_quota_error_text("pytest failed: AssertionError in test_foo")


def test_red_transition_sends_single_alert():
    store = FakeQuotaStore()
    alerts: list[str] = []
    now = datetime(2026, 12, 30, 14, 10, tzinfo=timezone.utc)
    red_usage = "Gemini Models\tWeekly Limit Remaining\t20%\t2027-01-05T23:13:42Z\nGemini Models\tFive Hour Limit Remaining\t50%\t2026-12-30T16:02:03Z\n"

    res1 = QGW.run_quota_snapshot_once(
        store=store,
        usage_runner=lambda: QG.parse_agy_usage(red_usage, now_utc=now),
        alert_sender=alerts.append,
        now_utc=now,
    )
    assert res1["band"] == "RED"
    assert res1["alerted"] is True
    assert len(alerts) == 1

    # Second tick still in RED -> no duplicate alert
    res2 = QGW.run_quota_snapshot_once(
        store=store,
        usage_runner=lambda: QG.parse_agy_usage(red_usage, now_utc=now + timedelta(minutes=5)),
        alert_sender=alerts.append,
        now_utc=now + timedelta(minutes=5),
    )
    assert res2["band"] == "RED"
    assert res2["alerted"] is False
    assert len(alerts) == 1


def test_quota_status_report_line():
    spec = importlib.util.spec_from_file_location(
        "quota_status",
        pathlib.Path(__file__).resolve().parents[2] / "deploy" / "vm" / "status-report" / "quota_status.py",
    )
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    store = FakeQuotaStore()
    now = datetime(2026, 12, 30, 14, 10, tzinfo=timezone.utc)
    store.insert_snapshots(QG.parse_agy_usage(SAMPLE_USAGE, now_utc=now))
    line = mod.render_quota_window_status(window_minutes=15, store=store, now_utc=now)
    assert "Kota: Gemini haftalık %79, 5s %85" in line
    assert "band=RED" in line  # weekly 79% is below the time-proportional schedule
    assert "tierler(15dk): T1=2 T2=4 T3=1 T4=0" in line


def test_insufficient_history_is_never_green():
    now = datetime(2026, 12, 30, 14, 36, tzinfo=timezone.utc)
    reset = "2027-01-05T23:13:42+00:00"
    one = [
        {"ts": now.isoformat(), "pool": QG.QUOTA_POOL_GEMINI, "window": "weekly", "remaining_pct": 78.0, "reset_at": reset},
        {"ts": now.isoformat(), "pool": QG.QUOTA_POOL_GEMINI, "window": "five_hour", "remaining_pct": 78.0, "reset_at": reset},
    ]
    m = QG.compute_burn_and_pace(one, now_utc=now)
    assert m["insufficient_history"] is True
    band = QG.evaluate_quota_band(m, now_utc=now)
    # 78% weekly with about 146 hours to reset is below the time-proportional schedule.
    assert band["band"] == "RED"
    assert "weekly_below_time_proportional_schedule" in band["reason"]

    # Two snapshots spanning under 15 minutes are also insufficient.
    short = [
        {"ts": (now - timedelta(minutes=10)).isoformat(), "pool": QG.QUOTA_POOL_GEMINI, "window": "weekly", "remaining_pct": 79.0, "reset_at": reset},
        {"ts": (now - timedelta(minutes=5)).isoformat(), "pool": QG.QUOTA_POOL_GEMINI, "window": "weekly", "remaining_pct": 78.5, "reset_at": reset},
        {"ts": now.isoformat(), "pool": QG.QUOTA_POOL_GEMINI, "window": "weekly", "remaining_pct": 78.4, "reset_at": reset},
        {"ts": now.isoformat(), "pool": QG.QUOTA_POOL_GEMINI, "window": "five_hour", "remaining_pct": 78.0, "reset_at": reset},
    ]
    m2 = QG.compute_burn_and_pace(short, now_utc=now)
    assert m2["insufficient_history"] is True
    assert QG.evaluate_quota_band(m2, now_utc=now)["band"] != "GREEN"


def test_backfilled_observations_yield_red_and_override_recent_green():
    """81% at 17:00, 79% at 17:10, 78% at 17:36 TSİ: burn ~5%/hr vs pace ~0.51%/hr -> RED."""
    now = datetime(2026, 12, 30, 14, 36, tzinfo=timezone.utc)  # 17:36 TSİ
    reset = "2027-01-05T23:13:42+00:00"
    snaps = [
        {"ts": datetime(2026, 12, 30, 14, 0, tzinfo=timezone.utc).isoformat(), "pool": QG.QUOTA_POOL_GEMINI, "window": "weekly", "remaining_pct": 81.0, "reset_at": reset, "source": "backfill"},
        {"ts": datetime(2026, 12, 30, 14, 10, tzinfo=timezone.utc).isoformat(), "pool": QG.QUOTA_POOL_GEMINI, "window": "weekly", "remaining_pct": 79.0, "reset_at": reset, "source": "backfill"},
        {"ts": now.isoformat(), "pool": QG.QUOTA_POOL_GEMINI, "window": "weekly", "remaining_pct": 78.0, "reset_at": reset, "source": "live"},
        {"ts": now.isoformat(), "pool": QG.QUOTA_POOL_GEMINI, "window": "five_hour", "remaining_pct": 78.0, "reset_at": reset, "source": "live"},
    ]
    m = QG.compute_burn_and_pace(snaps, now_utc=now)
    assert m["insufficient_history"] is False
    assert m["snapshot_count"] == 3
    assert m["burn_span_minutes"] == pytest.approx(36.0, abs=0.1)
    assert m["burn_rate_pct_per_hr"] == pytest.approx(5.0, abs=0.05)
    assert m["pace_target_pct_per_hr"] == pytest.approx(0.51, abs=0.02)
    # A GREEN recorded one minute earlier from a single snapshot must not hold.
    band = QG.evaluate_quota_band(
        m,
        prev_band="GREEN",
        prev_band_entered_at=now - timedelta(minutes=1),
        now_utc=now,
    )
    assert band["raw_band"] == "RED"
    assert band["band"] == "RED"
    assert band["hysteresis_held"] is False
    assert "burn_over_2x_pace" in band["reason"]


def test_hysteresis_still_holds_relaxation_for_15_minutes():
    now = datetime(2026, 12, 30, 14, 30, tzinfo=timezone.utc)
    green_metrics = {
        "stale": False, "weekly_remaining_pct": 80.0, "five_hour_remaining_pct": 85.0,
        "burn_rate_pct_per_hr": 0.1, "pace_target_pct_per_hr": 0.8, "hours_to_reset": 100.0,
        "insufficient_history": False, "snapshot_count": 4, "burn_span_minutes": 60.0,
    }
    held = QG.evaluate_quota_band(
        green_metrics, prev_band="AMBER", prev_band_entered_at=now - timedelta(minutes=10), now_utc=now
    )
    assert held["band"] == "AMBER"
    assert held["hysteresis_held"] is True
