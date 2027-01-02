"""In RED an idle host starts one T1/T2 session whenever the pace bucket is not negative."""
from __future__ import annotations

import json

import pytest

from orchestrator import quota_calibration as QC
from orchestrator import quota_pace as QP


class _Inner:
    def __init__(self, tokens=0.22, rows=None, debited=True):
        self.tokens = tokens
        self.rows = rows if rows is not None else []
        self.debited = debited
        self.sql = []

    def _psql(self, sql, **kw):
        self.sql.append(sql)
        if "json_build_object" in sql:
            return json.dumps(self.rows) + "\n" + str(self.tokens) + "\n"
        if "WITH debit" in sql:
            return "1\n" if self.debited else "0\n"
        if sql.count("SELECT tokens FROM"):
            return str(self.tokens) + "\n"
        return "1\n"


def _store(monkeypatch, tokens=0.22, rows=None, running=0, debited=True):
    monkeypatch.setattr(QP, "_current_calibration", lambda: {"tier_cost_pct": {"T1": 1.45, "T2": 0.26}, "concurrency_cap": 1})
    monkeypatch.setattr(QP.QB, "count_running_agy_by_tier", lambda: {"T1": running, "T2": 0, "T3": 0, "T4": 0})
    st = QP.PgPaceStore.__new__(QP.PgPaceStore)
    st.inner = _Inner(tokens, rows, debited)
    return st


@pytest.fixture(autouse=True)
def _schema(monkeypatch):
    monkeypatch.setattr(QP.PgPaceStore, "schema", property(lambda self: "agent_economics_ttest"))


def _admit(st, tier="T2", family="PLT", cost=0.26, consume=True):
    return st.admit(family=family, card_key=f"{family}-1", tier=tier, cost=cost, pace=0.44, burn=1.5, consume=consume)


@pytest.mark.parametrize("tier", ["T1", "T2"])
@pytest.mark.parametrize("tokens", [0.0, 0.22])
def test_idle_host_admits_one_low_tier_run_and_records_full_cost(monkeypatch, tier, tokens):
    st = _store(monkeypatch, tokens=tokens, rows=[
        {"family": "PLT", "admitted_rank": None, "requested_rank": 1, "seen_age_s": 0,
         "cost": 0.26, "budget_refused": True, "tier": tier},
    ])
    v = _admit(st, tier=tier)
    assert v["admit"] and v["reason"] == "pace_minimum_progress"
    assert v["refill_pct_per_hr"] == pytest.approx(0.44)
    debit = next(q for q in st.inner.sql if "WITH debit" in q)
    assert "tokens = GREATEST(-0.22, tokens - 0.26)" in debit
    assert "GREATEST(0, tokens" not in debit
    assert "NOT EXISTS" in debit


@pytest.mark.parametrize("tokens,running,tier", [
    (-0.01, 0, "T1"),
    (-0.01, 0, "T2"),
    (0.22, 1, "T2"),
    (0.22, 0, "T3"),
    (0.22, 0, "T4"),
])
def test_minimum_progress_does_not_bypass_debt_running_or_tier_limits(monkeypatch, tokens, running, tier):
    st = _store(monkeypatch, tokens=tokens, running=running, rows=[
        {"family": "PLT", "admitted_rank": None, "requested_rank": 1, "seen_age_s": 0,
         "cost": 0.26, "budget_refused": False, "tier": tier},
    ])
    v = _admit(st, tier=tier)
    assert not v["admit"] and v["wait"]
    assert not any("WITH debit" in q for q in st.inner.sql)


def test_idle_turn_preserves_fairness_and_prefers_affordable_runs():
    rows = [
        {"family": "DEN", "admitted_rank": 10, "requested_rank": 1, "seen_age_s": 0, "cost": 1.45, "budget_refused": True, "tier": "T1"},
        {"family": "PLT", "admitted_rank": 20, "requested_rank": 2, "seen_age_s": 0, "cost": 0.20, "budget_refused": True, "tier": "T2"},
    ]
    assert QP.choose_idle_turn(rows, tokens=0.22) == "PLT"
    assert QP.choose_idle_turn(rows, tokens=0.01) == "DEN"


def test_idle_minimum_progress_respects_other_family_turn(monkeypatch):
    st = _store(monkeypatch, tokens=0.01, rows=[
        {"family": "DEN", "admitted_rank": 10, "requested_rank": 1, "seen_age_s": 0, "cost": 1.45, "tier": "T1"},
        {"family": "PLT", "admitted_rank": 20, "requested_rank": 2, "seen_age_s": 0, "cost": 0.26, "tier": "T2"},
    ])
    v = _admit(st)
    assert not v["admit"] and v["reason"] == "pace_fairness_turn:DEN"


def test_lost_debit_race_does_not_admit(monkeypatch):
    st = _store(monkeypatch, debited=False)
    v = _admit(st)
    assert not v["admit"] and v["wait"]


def test_dry_run_does_not_debit(monkeypatch):
    st = _store(monkeypatch)
    assert _admit(st, consume=False)["admit"]
    assert not any("WITH debit" in q for q in st.inner.sql)


def test_calibration_cancels_one_point_snapshot_jitter():
    weekly = [(0, 60.0), (300, 59.0), (600, 60.0), (900, 59.0), (1200, 58.0)]
    gens = [(t, "T2", 1_000_000) for t in range(0, 1200, 60)]
    r = QC.weekly_pct_per_million(weekly, gens, start=0, end=1200)
    assert r["drop"] == 2.0
    reset = [(0, 20.0), (300, 19.0), (600, 100.0), (900, 99.0)]
    assert QC.cumulative_drop(reset)[-1][1] == 2.0

