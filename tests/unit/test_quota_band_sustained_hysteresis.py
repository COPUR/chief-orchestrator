"""Regression tests: relaxation requires sustained improved quota snapshots."""

from datetime import datetime, timedelta, timezone

import pytest

from orchestrator import quota_governor as QG
from orchestrator import quota_governor_wf as QGW


BASE = datetime(2026, 12, 30, 16, 0, tzinfo=timezone.utc)
# Constant weekly quota isolates the band transitions from burn-rate noise.
RED = (80.0, 10.0)
AMBER = (80.0, 30.0)
GREEN = (80.0, 90.0)


def at(minutes, base=BASE):
    return base + timedelta(minutes=minutes)


def snap(minutes, values, base=BASE):
    weekly, five = values
    return [
        {
            "ts": at(minutes, base).isoformat(),
            "pool": QG.QUOTA_POOL_GEMINI,
            "window": window,
            "remaining_pct": float(value),
            # 100 hours to reset: the time-proportional schedule is about 59.5%,
            # so these weekly readings (80%) are on schedule and only burn decides.
            "reset_at": at(100 * 60, base).isoformat(),
        }
        for window, value in (("weekly", weekly), ("five_hour", five))
    ]


class Store:
    def __init__(self):
        self.snapshots = []
        self.transitions = []

    def insert_snapshots(self, rows):
        self.snapshots.extend(rows)
        return len(rows)

    def read_recent_snapshots(self, *, window_minutes=90, pool=QG.QUOTA_POOL_GEMINI):
        latest = max((QG._parse_ts(r["ts"]) for r in self.snapshots), default=BASE)
        return [
            r for r in self.snapshots
            if r["pool"] == pool and QG._parse_ts(r["ts"]) >= latest - timedelta(minutes=window_minutes)
        ]

    def read_latest_band_transition(self):
        return self.transitions[-1] if self.transitions else None

    def record_band_transition(self, state, *, alerted=False):
        self.transitions.append({"ts": state["evaluated_at"], "alerted": alerted, **state})

    def read_window_tier_counts(self, *, window_minutes=15):
        return {t: 0 for t in QG.TIER_ORDER}


def tick(store, minutes, values, base=BASE, alerts=None):
    return QGW.run_quota_snapshot_once(
        store=store,
        usage_runner=lambda: snap(minutes, values, base),
        alert_sender=(alerts.append if alerts is not None else lambda _: None),
        now_utc=at(minutes, base),
    )




def seeded(values=RED):
    store = Store()
    for minute in (-20, -15, -10, -5, 0):
        tick(store, minute, values)
    return store


@pytest.fixture(autouse=True)
def reset_hooks():
    yield
    QG.clear_quota_governor_hooks()


def test_long_red_relaxes_only_after_fifteen_minutes_of_improved_snapshots():
    store = seeded()
    assert store.transitions[-1]["band"] == "RED"
    # The band has already been RED for 20 minutes, so band age alone is insufficient.
    for minute in (5, 10, 15):
        state = tick(store, minute, GREEN)
        assert state["raw_band"] == "GREEN"
        assert state["band"] == "RED"
        assert state["hysteresis_held"] is True
        assert state["transitioned"] is False

    just_before = QG.evaluate_quota_band_from_snapshots(
        store.snapshots,
        prev_band="RED",
        prev_band_entered_at=store.transitions[-1]["ts"],
        now_utc=at(19.9),
    )
    assert just_before["band"] == "RED"

    released = tick(store, 20, GREEN)
    # RED relaxes one step at a time: AMBER first.
    assert released["band"] == "AMBER"
    assert released["hysteresis_held"] is True  # raw GREEN is held at the AMBER ramp step
    assert released["transitioned"] is True
    for minute in (25, 30):
        assert tick(store, minute, GREEN)["band"] == "AMBER"
    assert tick(store, 35, GREEN)["band"] == "GREEN"


@pytest.mark.parametrize("initial", [GREEN, AMBER])
def test_tightening_to_red_is_immediate_and_restarts_recovery(initial):
    store = seeded(initial)
    alerts = []
    tightened = tick(store, 1, RED, alerts=alerts)
    assert tightened["band"] == "RED"
    assert len(alerts) == 1

    assert tick(store, 6, GREEN)["band"] == "RED"
    assert tick(store, 11, GREEN)["band"] == "RED"
    # A single RED reading cancels the pending recovery.
    assert tick(store, 16, RED)["band"] == "RED"
    for minute in (21, 26, 31):
        assert tick(store, minute, GREEN)["band"] == "RED"
    assert tick(store, 36, GREEN)["band"] == "AMBER"
    for minute in (41, 46):
        assert tick(store, minute, GREEN)["band"] == "AMBER"
    assert tick(store, 51, GREEN)["band"] == "GREEN"
    assert len(alerts) == 1


def test_minimum_band_age_is_required_even_when_intervals_differ():
    store = Store()
    tick(store, 0, RED)
    # Hysteresis override for the recovery interval cannot be avoided by a missing entry time.
    unknown = QG.evaluate_quota_band_from_snapshots(
        snap(1, GREEN),
        prev_band="RED",
        prev_band_entered_at=None,
        now_utc=at(1),
    )
    assert unknown["band"] == "RED"

    state = QG.evaluate_quota_band(
        QG.compute_burn_and_pace(snap(14, GREEN), now_utc=at(14)),
        prev_band="RED",
        prev_band_entered_at=at(0),
        now_utc=at(14),
    )
    assert state["band"] == "RED"
    assert state["hysteresis_held"] is True


def test_partial_recovery_relaxes_only_to_the_confirmed_band():
    store = seeded()
    assert tick(store, 5, AMBER)["band"] == "RED"
    assert tick(store, 10, GREEN)["band"] == "RED"
    assert tick(store, 15, GREEN)["band"] == "RED"
    assert tick(store, 20, GREEN)["band"] == "AMBER"
    for minute in (25, 30):
        assert tick(store, minute, GREEN)["band"] == "AMBER"
    assert tick(store, 35, GREEN)["band"] == "GREEN"


def test_missing_snapshots_break_recovery_continuity():
    store = seeded()
    assert tick(store, 5, GREEN)["band"] == "RED"
    # A long gap is not evidence of continuous recovery.
    assert tick(store, 20, GREEN)["band"] == "RED"
    assert tick(store, 25, GREEN)["band"] == "RED"
    assert tick(store, 30, GREEN)["band"] == "RED"
    assert tick(store, 35, GREEN)["band"] == "AMBER"
    for minute in (40, 45):
        assert tick(store, minute, GREEN)["band"] == "AMBER"
    assert tick(store, 50, GREEN)["band"] == "GREEN"


def test_dispatch_and_status_report_honor_the_same_hold(monkeypatch):
    store = seeded()
    tick(store, 5, GREEN)
    QG.set_quota_governor_hooks(store=store)
    state = QG.get_current_quota_state(now_utc=at(7), use_cache=False)
    assert state["band"] == "RED"

    class FixedDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return at(7)

    monkeypatch.setattr(QG, "datetime", FixedDatetime)
    monkeypatch.setattr(QG, "_waiting_floored", lambda _: 0)
    assert "band=RED" in QG.render_quota_window_status(store=store)


# Recorded Gemini weekly and five-hour remaining percentages, 30 Dec 2026 (TSİ).
RECORDED = [
    ("18:00:03", 78, 76),
    ("18:06:34", 77, 75),
    ("18:10:06", 76, 74),
    ("18:16:43", 76, 73),
    ("18:20:01", 77, 73),
    ("18:25:00", 77, 72),
    ("18:30:00", 76, 71),
    ("18:35:00", 76, 71),
    ("18:40:01", 75, 70),
    ("18:45:01", 75, 70),
    ("18:50:00", 75, 70),
    ("18:55:00", 75, 70),
    ("19:00:01", 76, 70),
    ("19:05:00", 75, 100),
    ("19:10:00", 76, 100),
    ("19:15:00", 75, 98),
    ("19:20:00", 75, 96),
    ("19:25:00", 76, 97),
    ("19:30:00", 75, 96),
    ("19:35:00", 75, 96),
    ("19:40:00", 75, 96),
    ("19:45:00", 76, 96),
    ("19:50:00", 76, 96),
    ("19:55:00", 75, 96),
]


def test_recorded_noisy_weekly_readings_do_not_flap():
    store = Store()
    store.insert_snapshots(QG.parse_agy_usage(
        "Gemini Models\tWeekly Limit Remaining\t79%\t2027-01-05T23:13:42Z\n",
        now_utc=datetime.fromisoformat("2026-12-30T17:10:00+03:00"),
    ))
    store.transitions.append({"ts": "2026-12-30T18:00:03+03:00", "band": "RED"})
    alerts = []
    results = {}
    for clock, weekly, five in RECORDED:
        now = datetime.fromisoformat(f"2026-12-30T{clock}+03:00")
        rows = []
        for window, value in (("weekly", weekly), ("five_hour", five)):
            rows.append({
                "ts": now.isoformat(),
                "pool": QG.QUOTA_POOL_GEMINI,
                "window": window,
                "remaining_pct": float(value),
                "reset_at": "2027-01-06T02:13:42+03:00",
            })
        results[clock] = QGW.run_quota_snapshot_once(
            store=store,
            usage_runner=lambda rows=rows: rows,
            alert_sender=alerts.append,
            now_utc=now,
        )

    # The single noisy reading at 19:10 still looks GREEN, but must not relax RED.
    assert results["19:10:00"]["raw_band"] == "RED"
    assert results["19:10:00"]["burn_rate_pct_per_hr"] == 0.0
    assert results["19:10:00"]["band"] == "RED"
    assert results["19:15:00"]["band"] == "RED"
    assert results["19:50:00"]["band"] == "RED"
    # Weekly remaining (~75%) is below the time-proportional schedule for the
    # ~150 hours left until reset, so idle burn never lifts RED.
    assert results["19:55:00"]["band"] == "RED"
    assert "weekly_below_time_proportional_schedule" in results["19:55:00"]["reason"]
    assert [(t["prev_band"], t["band"]) for t in store.transitions[1:]] == []
    assert alerts == []
