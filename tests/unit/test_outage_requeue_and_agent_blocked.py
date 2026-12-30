"""Outage requeue makes outage-failed cards eligible for the normal feed again, and an agent result
that reports blocked is recorded as the failure class agent_blocked instead of ok."""
from __future__ import annotations

import asyncio
import hashlib
import json
import pytest
import pathlib

from orchestrator import chief_feed as cf
from orchestrator import outage_requeue as oq
from orchestrator import vm_dispatch as vd


def _order(dirpath: pathlib.Path, card: str, family: str) -> tuple[pathlib.Path, str]:
    p = dirpath / f"{card.lower()}.md"
    p.write_text(f"ORDERS v2\nCard: {card}\nFamily: {family}\nBand: S2\nCapabilityTier: medium\nEffort: medium\n")
    return p, hashlib.sha256(p.read_bytes()).hexdigest()


def _setup(tmp_path, monkeypatch, cards):
    orders = tmp_path / "orders"
    orders.mkdir()
    approvals = {}
    shas = {}
    for card, fam in cards:
        _, sha = _order(orders, card, fam)
        approvals[card] = {"order_sha256": sha}
        shas[card] = sha
    ap = tmp_path / "approvals.json"
    ap.write_text(json.dumps(approvals))
    ledger = tmp_path / "ledger.json"
    (tmp_path / "holds").mkdir(exist_ok=True)
    idem = tmp_path / "idempotency.json"
    env = dict(cf._cfg_mod.chief_feed_env())
    env.update(orders_dir=str(orders), approvals_path=str(ap), ledger_path=str(ledger),
               hold_dir=str(tmp_path / "holds"))
    monkeypatch.setattr(cf._cfg_mod, "chief_feed_env", lambda: env)
    real_cfg = cf._cfg_mod.cfg

    def cfg():
        c = dict(real_cfg())
        c["vm_dispatch"] = {**(c.get("vm_dispatch") or {}), "enabled": True, "state_file": str(idem)}
        return c

    monkeypatch.setattr(cf._cfg_mod, "cfg", cfg)
    return ledger, idem, shas


def test_plan_skips_dropped_succeeded_and_already_marked(tmp_path):
    ledger = cf.DurableFeedLedger(tmp_path / "ledger.json")
    idem = {
        "A-1:x": {"card_key": "A-1", "status": "failed"},
        "A-2:x": {"card_key": "A-2", "status": "failed"},
        "A-2:x:recover-1": {"card_key": "A-2", "status": "ok"},
        "A-3:x": {"card_key": "A-3", "status": "failed"},
        "A-4:x": {"card_key": "A-4", "status": "failed"},
    }
    ledger.mark_outage_requeue("A-4", {"status": "consumed", "generation": 1})
    plan = oq.plan_outage_requeue(["A-1", "A-2", "A-3", "A-4"], drop=["A-3"], idempotency=idem, ledger=ledger)
    assert plan["requeue"] == ["A-1"]
    assert plan["already_succeeded"] == ["A-2"]
    assert plan["dropped"] == ["A-3"]
    assert plan["already_marked"] == ["A-4"]


def test_requeued_card_is_fed_once_with_fresh_attempt_key(tmp_path, monkeypatch):
    ledger_path, idem, shas = _setup(tmp_path, monkeypatch, [("MSF-71", "MSF")])
    base = f"MSF-71:{shas['MSF-71'][:12]}"
    ledger = cf.DurableFeedLedger(ledger_path)
    ledger.record(card_key="MSF-71", attempt_key=base)
    idem.write_text(json.dumps({base: {"card_key": "MSF-71", "status": "failed", "attempt_key": base}}))
    board = {"queued": [], "running": 0, "vm_dispatches": [{"card_key": "MSF-71", "attempt_key": base}]}

    # Before the requeue the seen card is not offered.
    assert asyncio.run(cf.chief_feed_next_approved_order("MSF", [], [])) is None

    ledger.mark_outage_requeue("MSF-71", {"status": "pending", "generation": 1})
    nxt = asyncio.run(cf.chief_feed_next_approved_order("MSF", [], []))
    assert nxt is not None and nxt["card_key"] == "MSF-71"
    assert nxt["attempt_key"] == base + ":outage-requeue-1"

    async def signaller(*_a, **_k):
        return None

    asyncio.run(cf.enqueue_order_to_chief_async("MSF", nxt, signaller=signaller, ledger=cf.DurableFeedLedger(ledger_path)))
    data = json.loads(ledger_path.read_text())
    assert data["outage_requeue"]["MSF-71"]["status"] == "consumed"
    # After consumption the card is seen again, so it is not fed a second time.
    assert asyncio.run(cf.chief_feed_next_approved_order("MSF", [], [])) is None
    assert board["vm_dispatches"]


def test_pending_marker_survives_stale_ledger_writer(tmp_path):
    path = tmp_path / "ledger.json"
    stale = cf.DurableFeedLedger(path)
    cf.DurableFeedLedger(path).mark_outage_requeue("OPF-130", {"status": "pending", "generation": 1})
    stale.record(card_key="OPF-999", attempt_key="OPF-999:abc")
    assert "OPF-130" in cf.DurableFeedLedger(path).outage_requeue_pending()


def test_agent_blocked_result_is_detected():
    assert vd.agent_blocked_reason({"status": "SUCCESS", "structured_output": {"status": "blocked", "blocked_reason": "x"}})
    assert vd.agent_blocked_reason({"structured_output": {"status": "done", "summary": "ok"}}) == ""
    assert vd.agent_blocked_reason({"structured_output": {"status": "done",
                                                          "summary": "run_command fails with 'no such directory'"}})
    assert vd.agent_blocked_reason("not json") == ""
    assert vd.agent_blocked_reason(None) == ""


def test_blocked_agent_result_is_recorded_as_agent_blocked(tmp_path):
    import subprocess
    secret_file = tmp_path / "kaneo.key"
    secret_file.write_text("test-secret\n")
    hold_dir = tmp_path / "locks"
    hold_dir.mkdir()
    cfg = {"vm_dispatch": {
        "enabled": True,
        "script_path": "/opt/agent-host/bin/agy_dispatch.sh",
        "families": ["DEN"],
        "timeout_s": 30,
        "result_dir": str(tmp_path / "agy-results"),
        "state_file": str(tmp_path / "state" / "idempotency.json"),
        "hold_dir": str(hold_dir),
        "kaneo_secret_file": str(secret_file),
        "kaneo_base_url": "http://127.0.0.1:5173",
        "released_cards": [],
    }}
    result_dir = tmp_path / "agy-results"
    result_dir.mkdir()
    result_file = result_dir / "DEN-20261230-180000.json"
    result_file.write_text(json.dumps({
        "family": "DEN", "order": "order.md", "exit_code": 0, "conversation_id": "conv-1", "status": "ok",
        "result": {"structured_output": {"status": "blocked", "blocked_reason": "no such directory"}},
    }))

    def fake_runner(cmd, *, timeout):
        return subprocess.CompletedProcess(cmd, 0, stdout=str(result_file) + "\n", stderr="")

    comments = []

    def fake_kaneo(base_url, api_key, card_key, comment_text):
        comments.append(comment_text)
        return {"ok": True}

    with pytest.raises(vd.VmDispatchFailure) as err:
        vd.dispatch_vm_chief_order(
            cfg=cfg, family="DEN", order_path="order.md", card_key="DEN-189",
            attempt_key="DEN-189:blocked", runner=fake_runner, kaneo_poster=fake_kaneo,
        )
    stored = json.loads((tmp_path / "state" / "idempotency.json").read_text())
    rec = stored["DEN-189:blocked"]
    assert rec["status"] == "agent_blocked"
    assert "no such directory" in rec["agent_blocked_reason"]
    assert comments and "agent_blocked" in comments[0]
    assert err.value


def test_budget_waiting_requeued_card_does_not_starve_later_orders(tmp_path, monkeypatch):
    """A pending outage-requeue card that the quota budget makes wait is skipped once per scan,
    so a later approved order (for example an idea order heading to v_draft) is still offered."""
    from orchestrator import quota_budget as qb

    ledger_path, idem, shas = _setup(tmp_path, monkeypatch, [("PLT-710", "PLT"), ("PLT-793", "PLT")])
    base = f"PLT-710:{shas['PLT-710'][:12]}"
    ledger = cf.DurableFeedLedger(ledger_path)
    ledger.record(card_key="PLT-710", attempt_key=base)
    idem.write_text(json.dumps({base: {"card_key": "PLT-710", "status": "failed", "attempt_key": base}}))
    ledger.mark_outage_requeue("PLT-710", {"status": "pending", "generation": 1})

    def attach(family, order, **_k):
        if str(order.get("card_key")) == "PLT-710":
            return {**order, "routing_decision": {"tier": "T3", "quota_band": "RED", "floored": True}, "debt_ids": ["DEBT-X"]}
        return order

    waits = []

    def admission(decision):
        return {"wait": bool(decision.get("floored")), "admit": False, "tier": "T3", "band": "RED", "reason": "hourly_units"}

    monkeypatch.setattr(cf, "attach_open_debt_to_approved_order", attach)
    monkeypatch.setattr(qb, "evaluate_admission", admission)
    monkeypatch.setattr(qb.PgBudgetStore, "record_wait", lambda self, **k: waits.append(k.get("card_key")))

    nxt = asyncio.run(cf.chief_feed_next_approved_order("PLT", [], []))
    assert nxt is not None and nxt["card_key"] == "PLT-793"
    # The waiting requeue card is skipped once, not re-offered on every scan iteration.
    assert waits.count("PLT-710") == 1
    # Its pending requeue marker is kept for a later tick when the budget admits it.
    assert "PLT-710" in cf.DurableFeedLedger(ledger_path).outage_requeue_pending()
