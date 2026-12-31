"""RED pace keeper, T1 preference, and production-database isolation for tests."""

import pytest

from orchestrator import model_routing as MR
from orchestrator import quota_pace as QP
from orchestrator import test_isolation as TI


def _route(card, band, **kw):
    return MR.compute_routing_decision(
        card_key=card, family="PLT", role=kw.pop("role", "implementer"), band=band, quota_band="RED", **kw
    )


def test_red_non_floored_prefers_t1_unless_score_needs_t2():
    scored_t2 = _route("PLT-801", "S2")
    assert scored_t2["original_tier"] == "T2"
    assert scored_t2["tier"] == "T2"
    assert "red_t2_score_needs_t2" in scored_t2["rationale"]

    scored_t3 = _route("PLT-802", "S3")
    assert scored_t3["original_tier"] == "T3"
    assert scored_t3["tier"] == "T1"
    assert scored_t3["concrete_model"] == "gemini-4-carbon-low"
    assert "red_prefer_t1" in scored_t3["rationale"]

    low = _route("PLT-803", "S1", role="polling")
    assert low["tier"] == "T1"


def test_red_floored_tier_is_not_lowered():
    floored = _route(
        "PLT-804",
        "S3",
        debt_ids=["DEBT-PLT-X"],
        debt_severities={"DEBT-PLT-X": {"severity": "major", "finding": "gate_b:ci_failed"}},
    )
    assert floored["debt_escalation"] is True
    assert floored["tier"] in ("T3", "T4")


def test_tier_cost_uses_measured_burn_per_unit():
    cost_t1 = QP.tier_pct_cost("T1", burn_pct_per_hr=1.0, units_by_tier_last_hour={"T2": 0.04, "T3": 0.06})
    cost_t2 = QP.tier_pct_cost("T2", burn_pct_per_hr=1.0, units_by_tier_last_hour={"T2": 0.04, "T3": 0.06})
    assert cost_t2 == pytest.approx(cost_t1 * 4)
    assert cost_t2 == pytest.approx(0.08)


def test_refill_stays_at_target_when_burn_above_target():
    assert QP.refill_rate(0.5, 0.4) == pytest.approx(0.5)
    assert QP.refill_rate(0.5, 1.0) == pytest.approx(0.5)


def test_fairness_turn_and_bucket():
    other = QP.decide(tokens=1.0, capacity=1.0, cost=0.01, family="PLT", turn_family="DEN")
    assert other["wait"] is True and other["reason"] == "pace_fairness_turn:DEN"
    empty = QP.decide(tokens=0.001, capacity=1.0, cost=0.01, family="DEN", turn_family="DEN")
    assert empty["wait"] is True and empty["reason"].startswith("pace_bucket:")
    ok = QP.decide(tokens=0.5, capacity=1.0, cost=0.01, family="DEN", turn_family="DEN")
    assert ok["admit"] is True


def test_pace_only_applies_in_red():
    assert QP.evaluate_pace({"quota_band": "GREEN", "tier": "T2"}, consume=True)["admit"] is True
    assert QP.evaluate_pace({"quota_band": "AMBER", "tier": "T2"}, consume=True)["admit"] is True


class _FakeStore:
    def __init__(self, verdict):
        self.verdict = verdict
        self.calls = []

    def admit(self, **kw):
        self.calls.append(kw)
        return dict(self.verdict)


def test_floored_jobs_skip_pace_keeper(monkeypatch):
    from orchestrator import quota_budget as QB

    called = []
    monkeypatch.setattr(QP, "evaluate_pace", lambda *a, **k: called.append(1) or {"admit": False, "wait": True, "reason": "pace_bucket"})
    monkeypatch.setattr(QB, "count_running_agy_by_tier", lambda: {"T1": 0, "T2": 0, "T3": 0, "T4": 0})
    verdict = QB.evaluate_admission(
        {"quota_band": "RED", "tier": "T4", "debt_escalation": True, "family": "PLT", "card_key": "PLT-805"},
        consume_pace=True,
    )
    assert called == []
    assert verdict["floored"] is True


def test_test_process_cannot_write_production_schema():
    assert TI.under_test() is True
    with pytest.raises(TI.ProductionDatabaseWriteRefused):
        TI.refuse_production_write("agent_economics", "insert into agent_economics.routing_ledger (id) values (1)")
    with pytest.raises(TI.ProductionDatabaseWriteRefused):
        TI.refuse_production_write("", "INSERT INTO agent_economics.quota_floor_waits (family) VALUES ('PLT')")
    TI.refuse_production_write("agent_economics_tabc123", "insert into x values (1)")
    TI.refuse_production_write("agent_economics", "select 1 from agent_economics.routing_ledger")


def test_production_ledger_sink_is_jsonl_under_inherited_production_env(monkeypatch, tmp_path):
    from orchestrator import agent_economics_ledger as AEL

    monkeypatch.setenv("AGENT_ECONOMICS_LEDGER_BACKEND", "postgres")
    monkeypatch.setenv("AGENT_ECONOMICS_PG_SCHEMA", "agent_economics")
    monkeypatch.setenv("AGENT_ECONOMICS_LEDGER_PATH", str(tmp_path / "l.jsonl"))
    assert not isinstance(AEL.production_ledger(), AEL.PgAgentEconomicsLedger)


def test_direct_production_append_is_refused_under_pytest(monkeypatch):
    from orchestrator import agent_economics_ledger as AEL

    monkeypatch.setenv("AGENT_ECONOMICS_PG_SCHEMA", "agent_economics")
    led = AEL.PgAgentEconomicsLedger()
    with pytest.raises(TI.ProductionDatabaseWriteRefused):
        led._psql("insert into agent_economics.routing_ledger (dispatch_key) values ('x')")
