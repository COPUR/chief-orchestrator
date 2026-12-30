"""Pace keeper turn blocking: a holder that cannot launch yields at once."""
from orchestrator import quota_pace as QP


def row(family, *, admitted=None, requested=0.0, seen_age=0.0, cost=0.02, refused=False):
    return {
        "family": family,
        "admitted_rank": admitted,
        "requested_rank": requested,
        "seen_age_s": seen_age,
        "cost": cost,
        "budget_refused": refused,
    }


def test_lend_refused_and_never_returns_yields_to_next_family():
    # LEND asked first and was never admitted, then stopped coming back (seen 16 min ago).
    rows = [
        row("LEND", admitted=None, requested=100.0, seen_age=16 * 60, cost=0.08),
        row("DEN", admitted=50.0, requested=200.0, seen_age=10, cost=0.02),
        row("CBDC", admitted=80.0, requested=210.0, seen_age=10, cost=0.02),
    ]
    assert QP.choose_turn(rows, tokens=0.05, refill_per_hr=0.1) == "DEN"


def test_lend_stale_after_one_missed_feed_tick():
    rows = [
        row("LEND", admitted=None, requested=100.0, seen_age=8 * 60, cost=0.02),
        row("OPF", admitted=50.0, requested=200.0, seen_age=5, cost=0.02),
    ]
    assert QP.choose_turn(rows, tokens=0.5, refill_per_hr=0.1) == "OPF"


def test_opf_unaffordable_t2_yields_to_affordable_t1():
    rows = [
        row("OPF", admitted=10.0, requested=100.0, seen_age=5, cost=0.11),
        row("SMD", admitted=20.0, requested=110.0, seen_age=5, cost=0.02),
    ]
    turn = QP.choose_turn(rows, tokens=0.04, refill_per_hr=0.1)
    assert turn == "SMD"
    verdict = QP.decide(tokens=0.04, capacity=0.5, cost=0.02, family="SMD", turn_family=turn)
    assert verdict["admit"] is True


def test_budget_refused_holder_yields():
    rows = [
        row("LEND", admitted=None, requested=100.0, seen_age=5, cost=0.02, refused=True),
        row("CON", admitted=20.0, requested=110.0, seen_age=5, cost=0.02),
    ]
    assert QP.choose_turn(rows, tokens=0.5, refill_per_hr=0.1) == "CON"


def test_skipped_family_keeps_priority_for_next_turn():
    # OPF was skipped while it could not afford T2; once tokens cover T2 it is first again
    # because skipping did not change its admitted_at.
    rows = [
        row("OPF", admitted=10.0, requested=100.0, seen_age=5, cost=0.11),
        row("SMD", admitted=20.0, requested=110.0, seen_age=5, cost=0.02),
    ]
    assert QP.choose_turn(rows, tokens=0.04, refill_per_hr=0.1) == "SMD"
    rows_after = [
        row("OPF", admitted=10.0, requested=100.0, seen_age=5, cost=0.11),
        row("SMD", admitted=300.0, requested=110.0, seen_age=5, cost=0.02),
    ]
    assert QP.choose_turn(rows_after, tokens=0.2, refill_per_hr=0.1) == "OPF"


def test_holder_that_can_launch_keeps_turn():
    rows = [
        row("OPF", admitted=10.0, requested=100.0, seen_age=5, cost=0.02),
        row("SMD", admitted=20.0, requested=110.0, seen_age=5, cost=0.02),
    ]
    assert QP.choose_turn(rows, tokens=0.5, refill_per_hr=0.1) == "OPF"
