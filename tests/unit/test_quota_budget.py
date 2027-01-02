"""Token bucket, wait-not-downgrade, and severity-gated debt escalation."""

from orchestrator import model_routing as MR
from orchestrator import quota_budget as QB


def test_red_concurrency_and_hourly_budget():
    assert QB.concurrency_limit("RED", "T4") == 1
    assert QB.concurrency_limit("RED", "T3") == 2
    assert QB.concurrency_limit("AMBER", "T4") == 2
    assert QB.concurrency_limit("AMBER", "T3") == 4
    assert QB.concurrency_limit("GREEN", "T4") is None

    budget = QB.hourly_unit_budget(
        band="RED",
        burn_rate=2.4,
        pace=0.51,
        units_last_hour=1.0,
        tier_units_last_hour=0.18,
        tier_cost=0.045,
    )
    assert budget is not None
    assert budget >= 0.045
    assert budget < 0.18 or budget == 0.045

    blocked = QB.admit_floored(
        band="RED", tier="T4", floored=True, running_same_tier=1,
        units_used_hour=0.0, hourly_budget=1.0,
    )
    assert blocked["admit"] is False and blocked["wait"] is True

    ok = QB.admit_floored(
        band="RED", tier="T4", floored=True, running_same_tier=0,
        units_used_hour=0.0, hourly_budget=1.0,
    )
    assert ok["admit"] is True

    unfloored = QB.admit_floored(
        band="RED", tier="T2", floored=False, running_same_tier=9,
        units_used_hour=9.0, hourly_budget=0.01,
    )
    assert unfloored["admit"] is True


def test_floored_job_waits_instead_of_downgrade():
    decision = MR.compute_routing_decision(
        card_key="PLT-990",
        family="PLT",
        role="implementer",
        band="S3",
        debt_ids=["DEBT-MAJOR-1"],
        debt_severities={"DEBT-MAJOR-1": {"severity": "major", "finding": "gate_b:coverage_below_85"}},
        quota_band="RED",
    )
    assert decision["debt_escalation"] is True
    assert decision["tier"] == decision["original_tier"]
    assert decision["tier"] in ("T3", "T4")
    verdict = QB.admit_floored(
        band="RED",
        tier=decision["tier"],
        floored=True,
        running_same_tier=2,
        units_used_hour=0.0,
        hourly_budget=1.0,
    )
    assert verdict["wait"] is True
    assert decision["tier"] != "T2" or decision["original_tier"] == "T2"


def test_minor_debt_does_not_raise_tier_but_major_does():
    minor = MR.compute_routing_decision(
        card_key="PLT-991",
        family="PLT",
        role="implementer",
        band="S2",
        debt_ids=["DEBT-MINOR-1"],
        debt_severities={"DEBT-MINOR-1": {"severity": "minor", "finding": "style"}},
        quota_band="GREEN",
    )
    major = MR.compute_routing_decision(
        card_key="PLT-992",
        family="PLT",
        role="implementer",
        band="S2",
        debt_ids=["DEBT-MAJOR-2"],
        debt_severities={"DEBT-MAJOR-2": {"severity": "major", "finding": "gate_b:manifest_broken"}},
        quota_band="GREEN",
    )
    assert minor["debt_escalation"] is False
    assert "severity_below_major" in minor["rationale"]
    assert "DEBT-MINOR-1:minor" in minor["rationale"]
    assert major["debt_escalation"] is True
    assert MR.tier_rank(major["tier"]) > MR.tier_rank(minor["tier"])

    blocking = MR.compute_routing_decision(
        card_key="PLT-993",
        family="PLT",
        role="implementer",
        band="S2",
        debt_ids=["DEBT-INFO-1"],
        debt_severities={"DEBT-INFO-1": {"severity": "info", "finding": "gate_b:open_blockers"}},
        quota_band="GREEN",
    )
    assert blocking["debt_escalation"] is True
