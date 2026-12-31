"""RED floored T3/T4 launches are serialized across families by a shared reservation."""
from __future__ import annotations

from orchestrator import quota_budget as QB
from orchestrator import quota_pace as QP


class _Inner:
    schema = "agent_economics_ttest"

    def __init__(self, recent=0, insert_ok=True):
        self.recent = recent
        self.insert_ok = insert_ok
        self.sql = []

    def _psql(self, sql, **kw):
        self.sql.append(sql)
        if "WITH ins AS" in sql:
            return "1\n" if self.insert_ok else "0\n"
        return f"{self.recent}\n"


def _store(inner):
    st = QB.PgBudgetStore.__new__(QB.PgBudgetStore)
    st.inner = inner
    return st


def _cap1(monkeypatch):
    monkeypatch.setattr(QP, "_current_calibration", lambda: {"concurrency_cap": 1})


def test_second_floored_launch_in_same_minute_waits(monkeypatch):
    _cap1(monkeypatch)
    inner = _Inner(recent=1)
    v = QB.reserve_floored_launch(
        family="OPF", card_key="OPF-72", tier="T4", running_total=0, consume=True, store=_store(inner)
    )
    assert v["wait"] is True and v["reason"].startswith("floored_concurrency:")
    assert not any("INSERT" in s for s in inner.sql)


def test_running_session_blocks_floored_launch(monkeypatch):
    _cap1(monkeypatch)
    inner = _Inner(recent=0)
    v = QB.reserve_floored_launch(
        family="DEN", card_key="DEN-26", tier="T4", running_total=1, consume=True, store=_store(inner)
    )
    assert v["wait"] is True


def test_idle_host_reserves_slot_under_pace_lock(monkeypatch):
    _cap1(monkeypatch)
    inner = _Inner(recent=0)
    v = QB.reserve_floored_launch(
        family="DEN", card_key="DEN-26", tier="T4", running_total=0, consume=True, store=_store(inner)
    )
    assert v["admit"] is True and v["reason"] == "floored_reserved"
    ins = [s for s in inner.sql if "WITH ins AS" in s]
    assert len(ins) == 1
    assert "pg_advisory_xact_lock" in ins[0]
    assert "floored_launch_reservation" in ins[0]


def test_feed_scan_does_not_reserve(monkeypatch):
    _cap1(monkeypatch)
    inner = _Inner(recent=0)
    v = QB.reserve_floored_launch(
        family="DEN", card_key="DEN-26", tier="T4", running_total=0, consume=False, store=_store(inner)
    )
    assert v["admit"] is True
    assert not any("INSERT" in s for s in inner.sql)


def test_concurrent_reservation_loser_waits(monkeypatch):
    _cap1(monkeypatch)
    inner = _Inner(recent=0, insert_ok=False)
    v = QB.reserve_floored_launch(
        family="OPF", card_key="OPF-72", tier="T4", running_total=0, consume=True, store=_store(inner)
    )
    assert v["wait"] is True


def test_floored_tier_is_not_downgraded_by_reservation(monkeypatch):
    """A refused floored job waits; the decision tier is untouched."""
    _cap1(monkeypatch)
    monkeypatch.setattr(QB, "count_running_agy_by_tier", lambda: {"T1": 0, "T2": 0, "T3": 0, "T4": 0})
    monkeypatch.setattr(QB.PgBudgetStore, "units_last_hour", lambda self: {"T1": 0.0, "T2": 0.0, "T3": 0.0, "T4": 0.0})
    monkeypatch.setattr(QB.QG, "get_current_quota_state", lambda: {"band": "RED", "burn_rate_pct_per_hr": 0.0, "pace_target_pct_per_hr": 0.4})
    monkeypatch.setattr(
        QB, "reserve_floored_launch",
        lambda **kw: {"admit": False, "wait": True, "reason": "floored_concurrency:1>=1"},
    )
    decision = {"quota_band": "RED", "tier": "T4", "debt_escalation": True, "family": "OPF", "card_key": "OPF-72"}
    v = QB.evaluate_admission(decision, consume_pace=True)
    assert v["wait"] is True and v["reason"] == "floored_concurrency:1>=1"
    assert v["tier"] == "T4" and decision["tier"] == "T4"
