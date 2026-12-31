"""RED pace keeper charges the expected lifetime cost of a run and caps concurrent sessions."""
from __future__ import annotations

from orchestrator import quota_calibration as QC
from orchestrator import quota_pace as QP


def _gen(ts, tier, tok):
    return (ts, tier, tok)


def test_weekly_pct_per_million_ignores_resets():
    weekly = [(0, 70.0), (600, 69.0), (1200, 75.0), (1800, 73.0)]  # reset between 69 and 75
    gens = [_gen(t, "T1", 1_000_000) for t in range(0, 1800, 60)]
    r = QC.weekly_pct_per_million(weekly, gens, start=0, end=1800)
    assert r["drop"] == 3.0
    assert r["pct_per_million"] == 3.0 / (r["tokens"] / 1e6)


def test_lifetime_uses_finished_runs_and_dominant_tier():
    now = 100_000
    convs = {
        "a": {"kind": "chief", "gens": [_gen(1000, "T1", 6_000_000), _gen(1100, "T1", 6_000_000), _gen(1200, "T2", 1_000_000)]},
        "b": {"kind": "chief", "gens": [_gen(2000, "T1", 10_000_000)]},
        "c": {"kind": "chief", "gens": [_gen(3000, "T2", 2_000_000)]},
        "d": {"kind": "chief", "gens": [_gen(3100, "T2", 4_000_000)]},
        "running": {"kind": "chief", "gens": [_gen(now - 60, "T2", 50_000_000)]},
        "g": {"kind": "gate_a", "gens": [_gen(4000, "T3", 300_000)]},
    }
    life = QC.lifetime_tokens_by_tier(convs, now=now)
    assert life["lifetime_tokens"]["T1"] == 11_500_000
    assert life["lifetime_tokens"]["T2"] == 3_000_000
    assert life["gate_a_tokens"] == 300_000


def test_concurrency_cap_minimum_one():
    # one session burns more than the target: cap stays 1 so work never fully stops
    assert QC.concurrency_cap(pace_target=0.44, pct_per_million=0.048, session_tokens_per_hr=24e6) == 1
    assert QC.concurrency_cap(pace_target=0.44, pct_per_million=0.048, session_tokens_per_hr=3e6) == 3
    assert QC.concurrency_cap(pace_target=0.44, pct_per_million=None, session_tokens_per_hr=3e6) is None


def test_calibrated_cost_prefers_lifetime_and_gate_a_cost():
    cal = {"tier_cost_pct": {"T1": 0.6, "T2": 0.08, "GATE_A": 0.018}}
    assert QP.calibrated_cost("T1", calibration=cal) == 0.6
    assert QP.calibrated_cost("T3", source="gate_a", calibration=cal) == 0.018
    assert QP.calibrated_cost("T4", calibration=cal) is None


def test_concurrency_verdict_blocks_when_cap_reached():
    cal = {"concurrency_cap": 1}
    assert QP.concurrency_verdict(calibration=cal, running=1)["wait"] is True
    assert QP.concurrency_verdict(calibration=cal, running=0)["admit"] is True
    assert QP.concurrency_verdict(calibration={}, running=5) is None


class _Store:
    def __init__(self):
        self.calls = []

    def admit(self, **kw):
        self.calls.append(kw)
        return {"admit": True, "wait": False, "reason": "pace_admitted"}

    def charge(self, **kw):
        self.calls.append(kw)
        return {"admit": True, "wait": False, "reason": "pace_admitted:x"}


def test_evaluate_pace_waits_at_concurrency_cap(monkeypatch):
    from orchestrator import quota_governor as QG

    monkeypatch.setattr(QG, "get_current_quota_state", lambda **k: {
        "band": "RED", "burn_rate_pct_per_hr": 4.0, "pace_target_pct_per_hr": 0.44})
    monkeypatch.setattr(QP, "calibrated_cost", lambda tier, **k: 0.6 if tier == "T1" else 0.08)
    monkeypatch.setattr(QP, "concurrency_verdict", lambda **k: {
        "admit": False, "wait": True, "reason": "pace_concurrency:2>=1"})
    st = _Store()
    v = QP.evaluate_pace({"quota_band": "RED", "tier": "T1", "family": "DEN", "card_key": "DEN-1"}, consume=True, store=st)
    assert v["wait"] and v["reason"].startswith("pace_concurrency:") and not st.calls

    monkeypatch.setattr(QP, "concurrency_verdict", lambda **k: {"admit": True, "wait": False, "reason": "ok"})
    v2 = QP.evaluate_pace({"quota_band": "RED", "tier": "T1", "family": "DEN", "card_key": "DEN-1"}, consume=True, store=st)
    assert v2["admit"] and st.calls[0]["cost"] == 0.6


def test_charge_launch_waits_at_concurrency_cap(monkeypatch):
    from orchestrator import quota_governor as QG

    monkeypatch.setattr(QG, "get_current_quota_state", lambda **k: {
        "band": "RED", "burn_rate_pct_per_hr": 4.0, "pace_target_pct_per_hr": 0.44})
    monkeypatch.setattr(QP, "concurrency_verdict", lambda **k: {
        "admit": False, "wait": True, "reason": "pace_concurrency:1>=1"})
    st = _Store()
    v = QP.charge_launch(family="GATE-A-LEND", card_key="ELMS-195", tier="T3", source="gate_a", store=st)
    assert v["wait"] and not st.calls


def test_red_pauses_ba_drafts_even_with_open_debt(monkeypatch):
    from orchestrator import chief_feed as CF
    from orchestrator import quota_governor as QG

    monkeypatch.setattr(QG, "get_current_quota_state", lambda **k: {"band": "RED"})
    monkeypatch.setattr(CF, "_read_open_debts", lambda *a, **k: [{"debt_id": "DEBT-X", "severity": "major"}])
    out = CF.ba_mvp_iteration_generate({"family": "LEND"})
    assert out["status"] == "paused_quota_red"


def test_calibrated_bucket_refills_at_target_and_keeps_savings(monkeypatch):
    monkeypatch.setattr(QP, "_current_calibration", lambda: {"tier_cost_pct": {"T1": 1.12, "T2": 0.2, "GATE_A": 0.02}})
    assert QP.refill_rate(0.44, 3.0) == 0.44
    assert QP.bucket_capacity(0.44, 0.02) == 1.12

    monkeypatch.setattr(QP, "_current_calibration", lambda: None)
    assert QP.refill_rate(0.5, 1.0) == 0.5  # always the weekly target
    assert QP.bucket_capacity(0.44, 0.02) == 0.44
