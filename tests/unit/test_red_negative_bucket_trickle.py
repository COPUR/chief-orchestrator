"""Negative RED pace bucket still allows a bounded, fair low-tier trickle."""
from __future__ import annotations

import json
import time

import pytest

from orchestrator import quota_calibration as QC
from orchestrator import quota_pace as QP


class _Inner:
    def __init__(self, tokens=-0.8, rows=None, cooling=False, debited=True):
        self.tokens = tokens
        self.rows = rows if rows is not None else []
        self.cooling = cooling
        self.debited = debited
        self.sql = []

    def _psql(self, sql, **kw):
        self.sql.append(sql)
        if "SELECT 'trickle_cooldown='" in sql:
            return "trickle_cooldown=1\n" if self.cooling else "trickle_cooldown=0\n"
        if "json_build_object" in sql:
            return json.dumps(self.rows) + "\n" + str(self.tokens) + "\n"
        if "WITH debit" in sql:
            return "1\n" if self.debited else "0\n"
        return "1\n"


def _row(fam="DEN", tier="T1", admitted=10, age=0):
    return {"family": fam, "admitted_rank": admitted, "requested_rank": 1,
            "seen_age_s": age, "cost": 1.19, "budget_refused": True, "tier": tier}


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    monkeypatch.setattr(QP.PgPaceStore, "schema", property(lambda self: "agent_economics_ttest"))
    monkeypatch.setattr(QP, "_current_calibration", lambda: {
        "tier_cost_pct": {"T1": 1.19, "T2": 0.06}, "concurrency_cap": 1})
    monkeypatch.setattr(QP.QB, "count_running_agy_by_tier",
                        lambda: {"T1": 0, "T2": 0, "T3": 0, "T4": 0})


def _admit(inner, *, family="DEN", tier="T1", consume=True):
    st = QP.PgPaceStore.__new__(QP.PgPaceStore)
    st.inner = inner
    return st.admit(family=family, card_key=f"{family}-1", tier=tier, cost=1.19,
                    pace=0.4, burn=0.0, consume=consume)


@pytest.mark.parametrize("tier", ["T1", "T2"])
def test_negative_bucket_trickle_debits_full_cost_atomically(tier):
    inner = _Inner(rows=[_row(tier=tier)])
    v = _admit(inner, tier=tier)
    assert v["admit"] and v["reason"] == "pace_trickle"
    debit = next(q for q in inner.sql if "WITH debit" in q)
    assert "pg_advisory_xact_lock" in debit
    assert "tokens = GREATEST(-0.2, tokens - 1.19)" in debit
    assert "interval '20 minutes'" in debit
    assert "interval '60 seconds'" in debit  # shared startup reservation, including floored launches
    assert any("pace_trickle'" in q and "INSERT INTO" in q for q in inner.sql)


def test_trickle_waits_during_cooldown():
    inner = _Inner(rows=[_row()], cooling=True)
    v = _admit(inner)
    assert not v["admit"] and v["reason"].startswith("pace_trickle_cooldown:")
    assert not any("WITH debit" in q for q in inner.sql)


@pytest.mark.parametrize("tier,running", [("T1", 1), ("T3", 0), ("T4", 0)])
def test_trickle_never_starts_while_busy_or_for_high_tiers(monkeypatch, tier, running):
    monkeypatch.setattr(QP.QB, "count_running_agy_by_tier",
                        lambda: {"T1": 0, "T2": 0, "T3": 0, "T4": running})
    inner = _Inner(rows=[_row(tier=tier)])
    v = _admit(inner, tier=tier)
    assert not v["admit"]
    assert not any("WITH debit" in q for q in inner.sql)


def test_trickle_serves_least_recently_admitted_family_and_skips_stale_ones():
    rows = [_row("DEN", admitted=100), _row("OPF", admitted=50), _row("SMD", admitted=1, age=3600)]
    inner = _Inner(rows=rows)
    v = _admit(inner, family="DEN")
    assert not v["admit"] and v["reason"] == "pace_fairness_turn:OPF"
    assert _admit(_Inner(rows=rows), family="OPF")["admit"]


def test_priority_card_gets_trickle_and_others_wait(monkeypatch):
    monkeypatch.setattr(QP.PgPaceStore, "priority_wait",
                        lambda self: {"card_key": "OPF-1", "family": "OPF"})
    v = _admit(_Inner(rows=[_row("OPF", admitted=100), _row("DEN")]), family="OPF")
    assert v["admit"] and v["reason"] == "pace_trickle"
    other = _admit(_Inner(rows=[_row("DEN")]), family="DEN")
    assert not other["admit"] and other["reason"] == "pace_priority_wait:OPF-1"


def test_trickle_dry_run_and_lost_race():
    dry = _Inner(rows=[_row()])
    assert _admit(dry, consume=False)["admit"]
    assert not any("WITH debit" in q for q in dry.sql)
    lost = _admit(_Inner(rows=[_row()], debited=False))
    assert not lost["admit"] and lost["reason"].startswith("pace_concurrency:reservation:")


def _saved(tmp_path, age_s):
    path = tmp_path / "cal.json"
    data = {"weekly_pct_per_million": 0.025, "tier_cost_pct": {"T1": 1.19, "T2": 0.06},
            "concurrency_cap": 1, "written_at": time.time() - age_s}
    path.write_text(json.dumps(data))
    return QC.FileCalibrationStore(path)


def test_expired_calibration_is_retained_instead_of_default_costs(tmp_path):
    st = _saved(tmp_path, 2 * 3600)
    cal = QC.latest_calibration(store=st)
    assert cal["retained"] is True
    assert QP.calibrated_cost("T1", calibration=cal) == 1.19
    assert QP.calibrated_cost("T2", calibration=cal) == 0.06
    assert QP.concurrency_verdict(calibration=cal, running=1)["wait"] is True


def test_missing_or_corrupt_calibration_still_returns_none(tmp_path):
    st = QC.FileCalibrationStore(tmp_path / "missing.json")
    assert QC.latest_calibration(store=st) is None
    st.path.write_text("not json")
    assert QC.latest_calibration(store=st) is None


def test_quiet_six_hours_recalibrates_from_wider_window(tmp_path, monkeypatch):
    st = _saved(tmp_path, 2 * 3600)
    now = time.time()

    def series(*, hours):
        return [(now - 10 * 3600, 56.0), (now - 5 * 3600, 55.0), (now - 60, 55.0)]

    monkeypatch.setattr(st, "weekly_series", series)
    convs = {"a": {"kind": "chief", "gens": [(now - 9 * 3600, "T1", 40_000_000)]},
             "b": {"kind": "chief", "gens": [(now - 8 * 3600, "T1", 40_000_000)]}}
    monkeypatch.setattr(QC, "load_conversations", lambda *a, **k: convs)
    data = QC.recalibrate(pace_target=0.4, store=st, now=now, cdir=tmp_path)
    assert data["stored"] is True
    assert data["lookback_h"] == 12.0
    assert st.latest()["tier_cost_pct"]["T1"] == pytest.approx(0.5)


def test_no_usable_window_preserves_previous_calibration(tmp_path, monkeypatch):
    st = _saved(tmp_path, 2 * 3600)
    monkeypatch.setattr(st, "weekly_series", lambda **k: [])
    monkeypatch.setattr(QC, "load_conversations", lambda *a, **k: {})
    data = QC.recalibrate(pace_target=0.4, store=st, cdir=tmp_path)
    assert data["stored"] is False
    assert QC.latest_calibration(store=st)["tier_cost_pct"]["T1"] == 1.19

