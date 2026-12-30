"""Card families get their own feed schedules; Kaneo backlog cards become Gate A orders; idle reasons are truthful."""
from __future__ import annotations

import hashlib
import json

from orchestrator import chief_feed as CF
from orchestrator import kaneo_backlog as KB
from orchestrator import status_report as SR
from orchestrator.gate_a_automation import RepoRegistry, evaluate_checklist_gaps
from orchestrator import gate_a_worker as GAW


def test_every_card_family_has_a_feed_schedule_on_a_served_queue():
    fams = CF.resolve_active_feed_families()
    for f in ("ORCH", "AOUI", "SMD", "XBF", "ELMS", "LP"):
        assert f in fams
    specs = CF.build_chief_feed_schedule_specs(families=fams)
    assert specs["ORCH"]["task_queue"] == "chief-plt"
    assert specs["SMD"]["schedule_id"] == "chief-feed-smd"
    assert specs["XBF"]["task_queue"] == "chief-plt"
    assert specs["AOUI"]["task_queue"] == "chief-plt"
    assert specs["ELMS"]["task_queue"] == "chief-lend"
    assert specs["LP"]["task_queue"] == "chief-lend"
    assert specs["CBDC"]["task_queue"] == "chief-cbdc"
    assert KB.host_chief("ORCH") == "PLT" and KB.host_chief("LP") == "LEND" and KB.host_chief("DEN") == "DEN"


def _approve(approvals, path, card):
    data = json.loads(approvals.read_text()) if approvals.exists() else {}
    data[card] = {"order_sha256": hashlib.sha256(path.read_bytes()).hexdigest()}
    approvals.write_text(json.dumps(data))


def test_card_family_feed_selects_its_orders_by_card_prefix(tmp_path):
    orders = tmp_path / "orders"
    orders.mkdir()
    approvals = tmp_path / "approvals.json"
    a = orders / "aoui-7.md"
    a.write_text("ORDERS v2\nCard: AOUI-7\nFamily: PLT\nBand: S2\n")
    _approve(approvals, a, "AOUI-7")
    o = orders / "backlog-orch-orch_9.md"
    o.write_text("ORDERS v2\nCard: ORCH-9\nFamily: ORCH\nBand: S2\n")
    _approve(approvals, o, "ORCH-9")
    kw = dict(orders_dir=orders, approvals_path=approvals, order_hold_prefixes=(), approval_hold_phrases=(), held_cards=(), released_cards=())
    assert CF.find_next_approved_order_for_family("AOUI", **kw)["card_key"] == "AOUI-7"
    assert CF.find_next_approved_order_for_family("ORCH", **kw)["card_key"] == "ORCH-9"
    assert CF.find_next_approved_order_for_family("SMD", **kw) is None


def test_backlog_conversion_writes_gate_a_drafts_once_and_respects_pending_cap(tmp_path):
    orders = tmp_path / "intake"
    orders.mkdir()
    approvals = tmp_path / "approvals.json"
    approvals.write_text("{}")
    cards = [
        {"card_key": "ORCH-9", "task_id": "t9", "title": "ADR PR: Scale and volume testing as a mandatory quality gate", "description": "Make scale tests mandatory.", "priority": "", "status": "to-do"},
        {"card_key": "ORCH-10", "task_id": "t10", "title": "Install scale-testing skill", "description": "", "priority": "", "status": "to-do"},
        {"card_key": "ORCH-11", "task_id": "t11", "title": "Static I/O rules", "description": "", "priority": "", "status": "planned"},
        {"card_key": "ORCH-12", "task_id": "t12", "title": "I/O budget harness", "description": "", "priority": "", "status": "planned"},
    ]
    res = KB.convert_backlog_cards("ORCH", orders_dir=orders, approvals_path=approvals, cards=cards)
    assert res["converted"] == ["ORCH-9", "ORCH-10"]
    again = KB.convert_backlog_cards("ORCH", orders_dir=orders, approvals_path=approvals, cards=cards)
    assert again["converted"] == ["ORCH-11"]  # pending cap is 3 drafts per family
    third = KB.convert_backlog_cards("ORCH", orders_dir=orders, approvals_path=approvals, cards=cards)
    assert third["status"] == "gate_a_backlog_pending" and third["converted"] == []
    order = orders / "backlog-orch-orch_9.md"
    text = order.read_text()
    assert "Card: ORCH-9" in text and "Family: ORCH" in text and "Repository: COPUR/chief-orchestrator" in text
    assert "Effort:" in text and "Band:" in text
    draft = GAW._parse_draft_file(order, hashlib.sha256(order.read_bytes()).hexdigest())
    reg = RepoRegistry.from_config_dict({})
    assert evaluate_checklist_gaps(draft, repo_registry=reg) == []
    card_text = (orders / "backlog-orch-orch_9.card.md").read_text()
    assert "@negative" in card_text and "@idempotency" in card_text and "COSMIC / ISO 19761" in card_text


def test_conversion_skips_cards_that_already_have_orders_or_were_dispatched(tmp_path):
    orders = tmp_path / "intake"
    orders.mkdir()
    (orders / "smd-10-abc.md").write_text("Card: SMD-10\nORDERS v2\n")
    approvals = tmp_path / "approvals.json"
    approvals.write_text("{}")
    cards = [
        {"card_key": "SMD-10", "task_id": "a", "title": "x", "description": "", "priority": "", "status": "to-do"},
        {"card_key": "SMD-17", "task_id": "b", "title": "y", "description": "", "priority": "", "status": "to-do"},
        {"card_key": "SMD-18", "task_id": "c", "title": "z", "description": "", "priority": "", "status": "to-do"},
    ]
    res = KB.convert_backlog_cards("SMD", orders_dir=orders, approvals_path=approvals, cards=cards, seen_card_keys={"SMD-17"})
    assert res["converted"] == ["SMD-18"]


def _p(**kw):
    base = {"family": "ORCH", "running_now": [], "runs": [], "queue_depth": None, "board_state": "yok", "queued": 29}
    base.update(kw)
    return base


def test_idle_reason_never_says_empty_when_cards_are_queued(monkeypatch):
    monkeypatch.setattr(SR, "_quota_waiting_family", lambda fam: False)
    s = SR._idle(_p(feed_schedule=False, unconverted_cards=29))
    assert "kuyruk boş" not in s
    assert "besleme zamanlaması yok" in s and "kart var, sipariş yok (29)" in s
    s = SR._idle(_p(family="SMD", queued=42, feed_schedule=True, approved_waiting=2, unconverted_cards=36))
    assert "2 onaylı sipariş dispatch bekliyor" in s and "kart var, sipariş yok (36)" in s
    monkeypatch.setattr(SR, "_quota_waiting_family", lambda fam: True)
    s = SR._idle(_p(family="OPF", queued=79, feed_schedule=True, approved_waiting=3, gate_a_pending=1, unconverted_cards=0))
    assert "kota bekliyor (3 onaylı sipariş)" in s and "Gate A bekliyor (1 sipariş)" in s
    monkeypatch.setattr(SR, "_quota_waiting_family", lambda fam: False)
    assert SR._idle(_p(family="MSF", queued=0, feed_schedule=True, approved_waiting=0, gate_a_pending=0, held_orders=0, unconverted_cards=0)) == "evet (kuyruk boş)"
    assert "engelli (3 sipariş)" in SR._idle(_p(family="AOUI", queued=9, feed_schedule=True, held_orders=3, unconverted_cards=6))
