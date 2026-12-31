"""Rolling per-launch quota costs and bounded pace-bucket debt."""
from __future__ import annotations

import datetime
import json
import time

import pytest

from orchestrator import quota_calibration as QC
from orchestrator import quota_pace as QP

NOW = 1_800_000_000.0


def _history():
    """One shared conversation containing eight separate launches."""
    gens = []
    launches = []
    weekly = [(NOW - 12 * 3600, 60.0)]
    consumed = 0.0
    for i in range(8):
        t = NOW - (11 - i) * 3600
        tier = ("T1", "T2", "T3", "T4")[i % 4]
        tokens = {"T1": 5_000_000, "T2": 4_000_000, "T3": 8_000_000, "T4": 15_000_000}[tier]
        launches.append({"ts": t, "cid": "shared", "tier": tier})
        gens.extend([(t + 10, tier, tokens // 2), (t + 70, tier, tokens // 2)])
        consumed += tokens / 1e6 * 0.100
        weekly.append((t + 120, 60.0 - round(consumed)))
    weekly.append((NOW, 60.0 - round(consumed)))
    return weekly, {"shared": {"kind": "chief", "gens": gens}}, launches


def test_shared_conversation_is_split_into_individual_launches():
    weekly, convs, launches = _history()
    est = QC.rolling_launch_costs(weekly=weekly, convs=convs, launches=launches, now=NOW)
    assert est["lookback_h"] == 12
    assert est["source"] == "dispatch_records"
    assert est["launches"] == {"T1": 2, "T2": 2, "T3": 2, "T4": 2}
    assert est["tokens_per_launch"]["T1"] == 5_000_000
    assert est["tier_cost_pct"]["T1"] == pytest.approx(0.5, abs=0.06)
    assert est["tier_cost_pct"]["T2"] == pytest.approx(0.4, abs=0.06)
    assert est["tier_cost_pct"]["T4"] > est["tier_cost_pct"]["T1"]
    # The old conversation-wide lifetime charged all eight launches as one run.
    legacy = QC.compute_calibration(weekly=weekly, convs=convs, pace_target=0.4, now=NOW, lookback_h=12)
    assert all(v > 0 for v in est["tier_cost_pct"].values())
    assert legacy["lifetime_tokens"]["T1"] > 5 * est["tokens_per_launch"]["T1"]


def test_regression_ignores_resets():
    weekly = [(0, 70), (300, 69), (600, 68), (900, 90), (1200, 89)]
    gens = [(10, "T1", 10_000_000), (310, "T1", 10_000_000), (910, "T1", 10_000_000)]
    r = QC.regression_pct_per_million(weekly, gens, start=0, end=1200)
    assert r["drop"] == 3
    assert r["aggregate_pct_per_million"] == pytest.approx(0.1)
    assert 0.05 <= r["pct_per_million"] <= 0.15


def test_fallback_sessions_and_quiet_window_use_wider_history():
    now = NOW
    convs = {
        "a": {"kind": "chief", "gens": [(now - 20 * 3600, "T1", 10_000_000),
                                       (now - 16 * 3600, "T1", 10_000_000)]},
        "b": {"kind": "chief", "gens": [(now - 18 * 3600, "T2", 10_000_000)]},
    }
    weekly = [(now - 23 * 3600, 60), (now - 15 * 3600, 57), (now - 60, 57)]
    est = QC.rolling_launch_costs(weekly=weekly, convs=convs, launches=[], now=now)
    assert est["lookback_h"] == 24
    assert est["source"] == "conversation_sessions"
    assert est["launches"]["T1"] == 2
    assert est["tier_cost_pct"]["T1"] > 0


@pytest.mark.parametrize("tokens", [10, 100_000_000_000])
def test_costs_are_bounded(tokens):
    weekly, convs, launches = _history()
    gens = convs["shared"]["gens"]
    gens[0] = (gens[0][0], gens[0][1], tokens)
    est = QC.estimate_launch_costs(weekly=weekly, convs=convs, launches=launches, now=NOW)
    for tier in QC.TIERS:
        assert QC.MIN_LAUNCH_COST_PCT <= est["tier_cost_pct"][tier] <= QC.MAX_LAUNCH_COST_PCT


def test_sanity_check_scales_estimated_sum_to_observed_drop(monkeypatch):
    weekly, convs, launches = _history()
    monkeypatch.setattr(QC, "regression_pct_per_million", lambda *a, **k: {
        "pct_per_million": 0.05, "drop": 2.0, "tokens": 64_000_000})
    est = QC.estimate_launch_costs(weekly=weekly, convs=convs, launches=launches, now=NOW)
    assert est["estimated_sum_before"] == pytest.approx(3.2)
    assert est["allowed_sum"] == pytest.approx(3.0)
    assert est["estimated_sum"] <= 3.0 + 1e-6
    assert est["sanity_scale"] < 1
    total = sum(est["tier_cost_pct"][l["tier"]] for l in launches)
    assert total <= 3.0 + 1e-6


def _store(tmp_path, data=None):
    path = tmp_path / "var" / "agent-economics" / "quota_pace_calibration.json"
    st = QC.FileCalibrationStore(path)
    if data is not None:
        st.write(data)
    return st


def test_temporal_recalibration_replaces_legacy_costs_and_keeps_concurrency(tmp_path, monkeypatch):
    weekly, convs, launches = _history()
    st = _store(tmp_path, {"weekly_pct_per_million": 0.02, "tier_cost_pct": {"T1": 1.1}, "concurrency_cap": 1})
    dp = tmp_path / "var" / "vm_dispatch" / "idempotency.json"
    dp.parent.mkdir(parents=True)
    dp.write_text(json.dumps({
        str(i): {
            "timestamp_tsi": datetime.datetime.fromtimestamp(l["ts"], datetime.timezone.utc).isoformat(),
            "conversation_id": l["cid"],
            "routing_decision": {"tier": l["tier"]},
        } for i, l in enumerate(launches)
    }))
    series = list(weekly)
    monkeypatch.setattr(st, "weekly_series", lambda *, hours: [(t, r) for t, r in series if t >= NOW - hours * 3600])
    monkeypatch.setattr(QC, "load_conversations", lambda *a, **k: convs)
    monkeypatch.setattr(QC, "concurrency_cap", lambda **k: 1)

    data = QC.recalibrate(pace_target=0.4, store=st, now=NOW, cdir=tmp_path)
    saved = st.latest(max_age_minutes=0)
    assert data["stored"]
    assert saved["launch_cost_estimation"]["source"] == "dispatch_records"
    assert saved["tier_cost_pct"]["T1"] == pytest.approx(0.5, abs=0.06)
    assert saved["concurrency_cap"] == 1

    # If the next window cannot estimate anything, keep the corrected costs.
    monkeypatch.setattr(QC, "rolling_launch_costs", lambda **k: None)
    again = QC.recalibrate(pace_target=0.4, store=st, now=NOW, cdir=tmp_path)
    assert again["tier_cost_pct"] == saved["tier_cost_pct"]
    assert again["launch_cost_estimation"]["retained"] is True


class _Inner:
    def __init__(self, tokens):
        self.tokens = tokens
        self.sql = []

    def _psql(self, sql, **kw):
        self.sql.append(sql)
        if "SELECT 'trickle_cooldown='" in sql:
            return "trickle_cooldown=0" 
        if "json_build_object" in sql:
            return json.dumps([]) + chr(10) + str(self.tokens)
        return "1"


@pytest.fixture
def pace_env(monkeypatch):
    monkeypatch.setattr(QP.PgPaceStore, "schema", property(lambda self: "agent_economics_ttest"))
    monkeypatch.setattr(QP, "_current_calibration", lambda: {"tier_cost_pct": {"T1": 0.14}, "concurrency_cap": 1})
    monkeypatch.setattr(QP.QB, "count_running_agy_by_tier", lambda: {"T1": 0, "T2": 0, "T3": 0, "T4": 0})


@pytest.mark.parametrize("cal", [None, {"tier_cost_pct": {"T1": 0.14}}])
def test_refill_is_weekly_target_regardless_of_short_window_burn(monkeypatch, cal):
    from orchestrator import quota_governor as QG

    monkeypatch.setattr(QP, "_current_calibration", lambda: cal)
    now = datetime.datetime(2026, 12, 31, 13, 0, tzinfo=datetime.timezone.utc)
    reset = now + datetime.timedelta(hours=132.5)
    metrics = QG.compute_burn_and_pace([
        {"pool": QG.QUOTA_POOL_GEMINI, "window": "weekly", "ts": now.isoformat(),
         "remaining_pct": 53, "reset_at": reset.isoformat()}
    ], now_utc=now)
    assert metrics["pace_target_pct_per_hr"] == pytest.approx(0.4)
    assert QP.refill_rate(metrics["pace_target_pct_per_hr"], 3.0) == pytest.approx(0.4)
    assert QP.refill_rate(0, 3.0) == 0


@pytest.mark.parametrize("balance,reason", [(-1.34, "pace_trickle"), (0.01, "pace_minimum_progress")])
def test_existing_and_new_debt_are_capped(pace_env, balance, reason):
    inner = _Inner(balance)
    st = QP.PgPaceStore.__new__(QP.PgPaceStore)
    st.inner = inner
    v = st.admit(family="DEN", card_key="DEN-1", tier="T1", cost=1.19, pace=0.4, burn=2.0, consume=True)
    assert v["admit"] and v["reason"] == reason
    assert v["refill_pct_per_hr"] == 0.4
    refill = next(q for q in inner.sql if "ON CONFLICT (id)" in q)
    assert "GREATEST(-0.2, agent_economics_ttest.quota_pace_bucket.tokens)" in refill
    debit = next(q for q in inner.sql if "WITH debit" in q)
    assert "tokens = GREATEST(-0.2, tokens - 1.19)" in debit


def test_direct_charge_also_caps_debt(pace_env):
    inner = _Inner(-1.34)
    st = QP.PgPaceStore.__new__(QP.PgPaceStore)
    st.inner = inner
    st.charge(family="DEN", card_key="DEN-1", tier="T1", cost=0.1, pace=0.4, burn=2.0, source="direct")
    assert "GREATEST(-0.2, agent_economics_ttest.quota_pace_bucket.tokens)" in inner.sql[0]
    positive = QP.PgPaceStore.__new__(QP.PgPaceStore)
    positive.inner = _Inner(0.3)
    positive.charge(family="DEN", card_key="DEN-1", tier="T1", cost=0.1, pace=0.4, burn=2.0, source="direct")
    assert "tokens = GREATEST(-0.2, tokens - 0.1)" in positive.inner.sql[1]
    assert QP.bucket_floor(0) == 0
