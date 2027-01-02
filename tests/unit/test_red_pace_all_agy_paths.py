"""In RED every agy launch path charges the pace bucket, and backlog conversion counts approved undispatched drafts."""
from __future__ import annotations

import hashlib
import json

from orchestrator import kaneo_backlog as KB
from orchestrator import quota_pace as QP


def _approve(approvals, path, card):
    data = json.loads(approvals.read_text()) if approvals.exists() else {}
    data[card] = {"order_sha256": hashlib.sha256(path.read_bytes()).hexdigest()}
    approvals.write_text(json.dumps(data))


def _cards(prefix, n):
    return [
        {"card_key": f"{prefix}-{i}", "task_id": f"t{i}", "title": f"card {i}", "description": "", "priority": "", "status": "to-do"}
        for i in range(1, n + 1)
    ]


def test_red_conversion_counts_approved_undispatched_drafts(tmp_path):
    orders = tmp_path / "intake"
    orders.mkdir()
    approvals = tmp_path / "approvals.json"
    approvals.write_text("{}")
    for i in (90, 91, 92):
        p = orders / f"backlog-den-den_{i}.md"
        p.write_text(f"ORDERS v2\nCard: DEN-{i}\nFamily: DEN\n")
        _approve(approvals, p, f"DEN-{i}")
    cards = _cards("DEN", 3)
    # Outside RED the approved drafts do not hold conversion back (unchanged behaviour).
    green = KB.convert_backlog_cards("DEN", orders_dir=orders, approvals_path=approvals, cards=cards, quota_band="GREEN")
    assert green["converted"], green
    # In RED, three approved drafts never dispatched fill the per-family cap.
    orders2 = tmp_path / "intake2"
    orders2.mkdir()
    for i in (90, 91, 92):
        p = orders2 / f"backlog-den-den_{i}.md"
        p.write_text(f"ORDERS v2\nCard: DEN-{i}\nFamily: DEN\n")
        _approve(approvals, p, f"DEN-{i}")
    red = KB.convert_backlog_cards("DEN", orders_dir=orders2, approvals_path=approvals, cards=cards, quota_band="RED")
    assert red["status"] == "gate_a_backlog_pending" and red["converted"] == []
    # Once those cards are dispatched, conversion resumes in RED.
    red2 = KB.convert_backlog_cards(
        "DEN", orders_dir=orders2, approvals_path=approvals, cards=cards, quota_band="RED",
        seen_card_keys={"DEN-90", "DEN-91", "DEN-92"},
    )
    assert red2["converted"], red2


class _Store:
    def __init__(self, tokens):
        self.tokens = tokens
        self.calls = []

    def charge(self, **kw):
        self.calls.append(kw)
        admit = self.tokens >= kw["cost"]
        return {"admit": admit, "wait": not admit, "reason": "pace_admitted:x" if admit else "pace_bucket:x"}


def test_charge_launch_outside_red_admits(monkeypatch):
    from orchestrator import quota_governor as QG

    monkeypatch.setattr(QG, "get_current_quota_state", lambda **k: {"band": "GREEN"})
    st = _Store(0.0)
    v = QP.charge_launch(family="GATE-A-DEN", card_key="DEN-1", tier="T3", source="gate_a", store=st)
    assert v["admit"] and not st.calls


def test_charge_launch_in_red_waits_when_bucket_empty(monkeypatch):
    from orchestrator import quota_governor as QG

    monkeypatch.setattr(QG, "get_current_quota_state", lambda **k: {
        "band": "RED", "burn_rate_pct_per_hr": 5.0, "pace_target_pct_per_hr": 0.44})
    st = _Store(0.0)
    v = QP.charge_launch(family="GATE-A-DEN", card_key="DEN-1", tier="T3", source="gate_a", store=st)
    assert v["wait"] and st.calls and st.calls[0]["tier"] == "T3"
    st2 = _Store(10.0)
    v2 = QP.charge_launch(family="GATE-A-DEN", card_key="DEN-1", tier="T3", source="gate_a", store=st2)
    assert v2["admit"]
