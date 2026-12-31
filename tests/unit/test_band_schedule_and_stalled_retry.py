"""Band flapping: an idle hour must not lift RED while weekly quota is behind schedule,
and leaving RED ramps through AMBER. Prioritized stalled items never expire from retry."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

from orchestrator import quota_budget as QB
from orchestrator import quota_governor as QG
from orchestrator import quota_pace as QP

RESET = datetime(2027, 1, 5, 23, 13, 42, tzinfo=timezone.utc)  # 6 Jan 02:13 TSİ
T0330 = datetime(2026, 12, 31, 0, 30, tzinfo=timezone.utc)  # 03:30 TSİ


def series(end, weekly, five, *, minutes=60, step=5):
    rows = []
    t = end - timedelta(minutes=minutes)
    while t <= end:
        for window, value in (("weekly", weekly), ("five_hour", five)):
            rows.append({
                "ts": t.isoformat(), "pool": QG.QUOTA_POOL_GEMINI, "window": window,
                "remaining_pct": float(value), "reset_at": RESET.isoformat(),
            })
        t += timedelta(minutes=step)
    return rows


def test_idle_hour_does_not_lift_red_while_weekly_is_behind_schedule():
    snaps = series(T0330, 60, 78)
    m = QG.compute_burn_and_pace(snaps, now_utc=T0330)
    assert m["burn_rate_pct_per_hr"] == 0.0
    assert m["weekly_below_schedule"] is True
    state = QG.evaluate_quota_band_from_snapshots(
        snaps, prev_band="RED", prev_band_entered_at=T0330 - timedelta(hours=7), now_utc=T0330, metrics=m)
    assert state["raw_band"] == "RED"
    assert state["band"] == "RED"
    assert "weekly_below_time_proportional_schedule" in state["reason"]


def test_behind_schedule_tightens_green_to_red():
    snaps = series(T0330, 59, 76)
    state = QG.evaluate_quota_band_from_snapshots(
        snaps, prev_band="GREEN", prev_band_entered_at=T0330 - timedelta(minutes=5), now_utc=T0330)
    assert state["band"] == "RED"


def test_on_schedule_idle_quota_is_not_forced_red():
    # 20 hours before reset the schedule is about 11.9%; 60% remaining is ahead of it.
    now = RESET - timedelta(hours=20)
    snaps = series(now, 60, 90)
    m = QG.compute_burn_and_pace(snaps, now_utc=now)
    assert m["weekly_below_schedule"] is False
    assert QG.evaluate_quota_band(m, now_utc=now)["raw_band"] == "GREEN"


def test_one_point_jitter_does_not_trip_schedule():
    now = RESET - timedelta(hours=100)  # schedule about 59.5%
    snaps = series(now, 59, 90)
    assert QG.compute_burn_and_pace(snaps, now_utc=now)["weekly_below_schedule"] is False


def test_red_relaxes_only_to_amber_then_green():
    now = RESET - timedelta(hours=20)
    snaps = series(now, 60, 90, minutes=90)
    entered = now - timedelta(minutes=60)
    state = QG.evaluate_quota_band_from_snapshots(
        snaps, prev_band="RED", prev_band_entered_at=entered, now_utc=now)
    assert state["raw_band"] == "GREEN"
    assert state["band"] == "AMBER"
    later = QG.evaluate_quota_band_from_snapshots(
        snaps, prev_band="AMBER", prev_band_entered_at=now - timedelta(minutes=5), now_utc=now)
    assert later["band"] == "AMBER"


def test_amber_ramp_keeps_concurrency_cap(monkeypatch):
    monkeypatch.setattr(QP, "concurrency_verdict", lambda **k: {
        "admit": False, "wait": True, "reason": "pace_concurrency:1>=1"})
    v = QP.evaluate_pace({"quota_band": "AMBER", "tier": "T2", "family": "PLT", "card_key": "PLT-1"}, consume=False)
    assert v["wait"] is True
    assert v["reason"].startswith("pace_ramp_concurrency")
    monkeypatch.setattr(QP, "concurrency_verdict", lambda **k: {
        "admit": True, "wait": False, "reason": "pace_concurrency_ok"})
    assert QP.evaluate_pace({"quota_band": "AMBER", "tier": "T1"}, consume=False)["admit"] is True
    assert QP.evaluate_pace({"quota_band": "GREEN", "tier": "T4"}, consume=False)["reason"] == "pace_not_red"


def _orders(tmp_path):
    d = tmp_path / "intake"
    d.mkdir()
    (d / "00-p0-stalled-17-plt-754-daily.md").write_text("ORDERS v2\nCard: PLT-754\nFamily: PLT\nPriority: high\n")
    (d / "backlog-plt-plt_15.md").write_text("ORDERS v2\nCard: PLT-15\nFamily: PLT\n")
    (d / "feature-xbf-11.md").write_text(
        "ORDERS v2\nCard: XBF-11\nFamily: XBF\nPriority: high (stalled backlog wave 2)\n")
    debt = d / ".debt-dispatched"
    debt.mkdir()
    (debt / "00-p0-stalled-16-plt-753-align-47f16fe447.md").write_text("ORDERS v2\nCard: PLT-753\nFamily: PLT\n")
    return d


def test_prioritized_stalled_cards_detected_by_prefix_or_marker(tmp_path):
    assert QB.prioritized_stalled_cards(str(_orders(tmp_path))) == {"PLT-753", "PLT-754", "XBF-11"}


class _Inner:
    def __init__(self, recent, old):
        self.schema = "agent_economics_ttest"
        self.recent = recent
        self.old = old
        self.calls = []

    def _psql(self, sql, variables=None, timeout=30):
        self.calls.append(int(variables["mins"]))
        rows = self.old if int(variables["mins"]) > 180 else self.recent
        return "\n".join(rows) + "\n"


def test_expired_stalled_pace_wait_stays_eligible(monkeypatch, tmp_path):
    orders = _orders(tmp_path)
    monkeypatch.setattr(QB, "prioritized_stalled_cards", lambda orders_dir=None: _real(orders))
    store = QB.PgBudgetStore.__new__(QB.PgBudgetStore)
    store.inner = _Inner(recent=["PLT-15"], old=["PLT-15", "PLT-754", "XBF-3"])
    cards = store.pace_waiting_cards(window_minutes=180)
    assert "PLT-754" in cards
    assert "PLT-15" in cards
    assert "XBF-3" not in cards  # ordinary cards still expire


def test_expired_stalled_floor_wait_stays_eligible(monkeypatch, tmp_path):
    orders = _orders(tmp_path)
    monkeypatch.setattr(QB, "prioritized_stalled_cards", lambda orders_dir=None: _real(orders))
    store = QB.PgBudgetStore.__new__(QB.PgBudgetStore)
    store.inner = _Inner(recent=[], old=["PLT-753", "PLT-12"])
    cards = store.waiting_cards(family="PLT", window_minutes=180)
    assert cards == {"PLT-753"}


def _real(orders):
    return _ORIG(str(orders))


_ORIG = QB.prioritized_stalled_cards

