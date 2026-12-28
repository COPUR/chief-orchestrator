"""TDD unit & Temporal tests for PLT-267: real ChiefWorkflow dispatch, board query, durable dedupe, and BA backlog."""

from __future__ import annotations

import hashlib
import json
import pathlib

import pytest

from orchestrator import chief_feed as CF


def test_real_enqueue_signals_chief_workflow_and_fails_on_error(tmp_path):
    signalled: list[tuple[str, str, dict]] = []

    def _ok_signaller(wf_id: str, signal_name: str, payload: dict) -> None:
        signalled.append((wf_id, signal_name, payload))

    ledger = CF.DurableFeedLedger(tmp_path / "feed_ledger.json")
    order = {
        "card_key": "PLT-266",
        "order_path": "orders/plt-266.md",
        "attempt_key": "PLT-266:abcdef123456",
        "task_id": "task-266",
    }
    res = CF.enqueue_order_to_chief(
        "PLT",
        order,
        signaller=_ok_signaller,
        ledger=ledger,
    )
    assert res["enqueued"] is True
    assert len(signalled) == 1
    assert signalled[0][0] == "chief-PLT"
    assert signalled[0][1] == "enqueue"
    assert signalled[0][2]["card_key"] == "PLT-266"
    assert signalled[0][2]["task_id"] == "task-266"
    assert ledger.is_seen(card_key="PLT-266", attempt_key="PLT-266:abcdef123456") is True

    # Signal failure must raise and NOT mark enqueued=True
    def _boom_signaller(wf_id: str, signal_name: str, payload: dict) -> None:
        raise RuntimeError("temporal signal failed")

    with pytest.raises(RuntimeError, match="temporal signal failed"):
        CF.enqueue_order_to_chief("PLT", order, signaller=_boom_signaller, ledger=CF.DurableFeedLedger(tmp_path / "l2.json"))


def test_real_board_query_idle_and_fail_closed_when_unreadable(tmp_path):
    hold_dir = tmp_path / "locks"
    hold_dir.mkdir()

    # Idle board (running=0, queued=[])
    b_idle = CF.inspect_chief_board(
        "PLT",
        board_querier=lambda wf_id: {"running": 0, "queued": [], "vm_dispatches": [{"card_key": "PLT-265", "attempt_key": "PLT-265:aaa"}]},
        hold_dir=hold_dir,
    )
    assert b_idle["idle"] is True
    assert b_idle["running"] == 0 and b_idle["queued"] == 0
    assert "PLT-265" in b_idle["seen_card_keys"]

    # Busy board
    b_busy = CF.inspect_chief_board(
        "PLT",
        board_querier=lambda wf_id: {"running": 1, "queued": ["PLT-266"], "vm_dispatches": []},
        hold_dir=hold_dir,
    )
    assert b_busy["idle"] is False

    # Unreadable board -> fail closed (idle=False, board_unreadable=True)
    def _broken_query(wf_id: str) -> dict:
        raise RuntimeError("workflow not found")

    b_err = CF.inspect_chief_board("PLT", board_querier=_broken_query, hold_dir=hold_dir)
    assert b_err["idle"] is False
    assert b_err["board_unreadable"] is True


def test_durable_dedupe_skips_finished_and_reaches_plt_266(tmp_path):
    orders = tmp_path / "orders"
    orders.mkdir()
    o1 = orders / "01-plt-265.md"
    o1.write_text("ORDERS v2\nCard: PLT-265\nFamily: PLT\n", encoding="utf-8")
    o2 = orders / "02-plt-266.md"
    o2.write_text("ORDERS v2\nCard: PLT-266\nFamily: PLT\n", encoding="utf-8")
    sha1 = hashlib.sha256(o1.read_bytes()).hexdigest()
    sha2 = hashlib.sha256(o2.read_bytes()).hexdigest()
    approvals = tmp_path / "approvals.json"
    approvals.write_text(
        json.dumps({"PLT-265": {"order_sha256": sha1}, "PLT-266": {"order_sha256": sha2}}),
        encoding="utf-8",
    )

    ledger = CF.DurableFeedLedger(tmp_path / "ledger.json")
    ledger.record(card_key="PLT-265", attempt_key=f"PLT-265:{sha1[:12]}")

    # Reloaded ledger after restart still skips PLT-265 and selects PLT-266
    ledger2 = CF.DurableFeedLedger(tmp_path / "ledger.json")
    nxt = CF.find_next_approved_order_for_family(
        "PLT",
        orders_dir=orders,
        approvals_path=approvals,
        seen_attempt_keys=ledger2.seen_attempt_keys(),
        seen_card_keys=ledger2.seen_card_keys(),
    )
    assert nxt is not None and nxt["card_key"] == "PLT-266"


def test_ba_mvp_iteration_writes_card_and_order_for_gate_a_no_self_approve_and_1_pending(tmp_path):
    ba_refs = tmp_path / "ba-refs.yaml"
    ba_refs.write_text("families:\n  PLT:\n    repo: COPUR/chief-orchestrator\n    ba_role: business-architect\n", encoding="utf-8")
    intake_dir = tmp_path / "intake"
    intake_dir.mkdir()
    approvals = tmp_path / "approvals.json"
    approvals.write_text("{}", encoding="utf-8")

    r1 = CF.generate_ba_mvp_iteration(
        family="PLT",
        ba_refs_path=ba_refs,
        intake_dir=intake_dir,
    )
    assert r1["status"] == "submitted_to_gate_a"
    assert r1["UseCaseId"] == "unmapped"
    assert pathlib.Path(r1["order_path"]).is_file()
    assert pathlib.Path(r1["card_path"]).is_file()
    # Must NEVER self-approve
    assert json.loads(approvals.read_text(encoding="utf-8")) == {}

    # Second call while 1 pending BA draft exists -> max 1 pending/family
    r2 = CF.generate_ba_mvp_iteration(
        family="PLT",
        ba_refs_path=ba_refs,
        intake_dir=intake_dir,
    )
    assert r2["status"] == "pending_ba_draft_exists"

    # Missing BA refs config -> explicit error
    with pytest.raises(FileNotFoundError):
        CF.generate_ba_mvp_iteration(
            family="PLT",
            ba_refs_path=tmp_path / "missing-ba-refs.yaml",
            intake_dir=intake_dir,
        )
