"""Single feed owner per card, idempotent enqueue, pace-wait retry, Gate A debt kept, report truth."""
from __future__ import annotations

import datetime as dt
import os

from orchestrator import chief_feed as CF
from orchestrator import debt_reconcile as DR
from orchestrator import kaneo_backlog as KB
from orchestrator import status_report as SR


def test_card_owner_feed_rules():
    assert CF.card_owner_feed("ELMS-187", "LEND") == "ELMS"
    assert CF.card_owner_feed("ELMS-8", "CBDC") == "CBDC"
    assert CF.card_owner_feed("LP-21", "LEND") == "LP"
    assert CF.card_owner_feed("ORCH-10", "ORCH") == "ORCH"
    assert CF.card_owner_feed("PLT-761", "BDAT-BA") == "BDAT-BA"
    assert CF.card_owner_feed("PLT-750", "PLT") == "PLT"
    assert CF.card_owner_feed("LEND-3", "LEND") == "LEND"


def test_bdat_ba_has_repo_mapping():
    assert KB.FAMILY_DEFAULT_REPO["BDAT-BA"].startswith("COPUR/")
    assert KB.FAMILY_DEFAULT_REPO["PLT-BA"].startswith("COPUR/")


def test_gate_a_approval_does_not_supersede_findings():
    d = {"gate": "gate_a", "card_key": "SMD-1", "created_at": "2026-12-30T18:24:26+00:00"}
    approvals = {"SMD-1": {"approved_at": "2026-12-30T18:24:27+00:00"}}
    assert DR.superseded_ref(d, gate_b_index={}, gate_a_approvals=approvals) is None


def test_enqueue_is_idempotent_by_card_key(tmp_path):
    ledger = CF.DurableFeedLedger(tmp_path / "ledger.json")
    ledger.record(card_key="ELMS-187", attempt_key="ELMS-187:abc")
    calls = []

    async def sig(*a):
        calls.append(a)

    import asyncio
    res = asyncio.run(CF.enqueue_order_to_chief_async(
        "LEND", {"card_key": "ELMS-187", "attempt_key": "ELMS-187:abc", "order_path": "x"},
        signaller=sig, ledger=ledger))
    assert res["enqueued"] is False and res["duplicate"] is True
    assert calls == []
    res = asyncio.run(CF.enqueue_order_to_chief_async(
        "LEND", {"card_key": "ELMS-187", "attempt_key": "ELMS-187:abc", "order_path": "x", "feed_retry": True},
        signaller=sig, ledger=ledger))
    assert res["enqueued"] is True and len(calls) == 1


def test_duration_uses_wall_clock_when_conversation_age_is_reported(tmp_path):
    started = dt.datetime(2026, 12, 30, 18, 30, 23, tzinfo=dt.timezone.utc)
    rp = tmp_path / "r.json"
    rp.write_text("{}")
    end = started.timestamp() + 156
    os.utime(rp, (end, end))
    dur = SR._run_duration({"result_path": str(rp)}, {"duration_seconds": 8535.2}, started)
    assert dur == 156


def test_report_header_shows_paused_feeds():
    now = dt.datetime(2026, 12, 30, 18, 0, tzinfo=dt.timezone.utc)
    snap = SR.build_snapshot(families=["PLT"], boards={}, ledger_rows=[], dispatch_records=[],
                             kaneo_counts=None, open_debt=None, gate_a_verdicts=None, gate_b_records=None,
                             window_start=now - dt.timedelta(minutes=15), now=now)
    snap["paused_feeds"] = ["chief-feed-plt"]
    text = "\n".join(SR.render_report(snap))
    assert "duraklatıldı" in text
