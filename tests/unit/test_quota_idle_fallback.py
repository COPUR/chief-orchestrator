"""RED idle fallback: one floored slot per family, T1/T2 alternatives, idle reason."""
from __future__ import annotations

from orchestrator import chief_feed
from orchestrator import status_report


def test_busy_slot_leaves_other_card_unfloored(monkeypatch):
    debts = [{"debt_id": "d-major", "severity": "major", "finding": "gate_b:open_blockers"}]
    monkeypatch.setattr(chief_feed, "_read_open_debts", lambda *a, **k: list(debts))
    monkeypatch.setattr(chief_feed, "_select_dispatch_debt", lambda ds, **k: (ds, {}))
    monkeypatch.setattr(chief_feed, "family_floored_slot_busy", lambda fam, ck="": True)
    order = {"card_key": "PLT-2", "band": "S4", "capability_tier": "xhigh", "prompt": "do work"}
    other = chief_feed.attach_open_debt_to_approved_order("PLT", order)
    assert other is order
    assert not other.get("debt_ids")


def test_waiting_floored_card_keeps_its_slot(monkeypatch):
    class Store:
        def waiting_cards(self, *, family="", window_minutes=90):
            return {"PLT-1"}

    import orchestrator.quota_budget as qb
    monkeypatch.setattr(qb, "PgBudgetStore", Store)
    assert chief_feed.family_floored_slot_busy("PLT", "PLT-1") is False
    assert chief_feed.family_floored_slot_busy("PLT", "PLT-9") is True


def test_idle_reason_quota_vs_empty(monkeypatch):
    base = {
        "family": "DEN",
        "running_now": [],
        "runs": [],
        "queue_depth": 0,
        "board_state": "ok",
    }
    monkeypatch.setattr(status_report, "_quota_waiting_family", lambda fam: True)
    assert status_report._idle(base) == "evet (kota bekliyor)"
    monkeypatch.setattr(status_report, "_quota_waiting_family", lambda fam: False)
    assert status_report._idle(base) == "evet (kuyruk boş)"
