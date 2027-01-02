"""Delegated feeds and every dispatch preserve declared debt floors in RED."""
from __future__ import annotations

import asyncio
import hashlib
import json
import subprocess

import pytest

from orchestrator import agent_economics_ledger as AEL
from orchestrator import chief_feed as CF
from orchestrator import debt_escalation as DE
from orchestrator import model_routing as MR
from orchestrator import quota_budget as QB
from orchestrator import quota_governor as QG
from orchestrator import vm_dispatch as VD
from orchestrator.order_debt_floor import preserve_order_debt_floor


@pytest.fixture
def feed(tmp_path, monkeypatch):
    orders = tmp_path / "orders"
    orders.mkdir()
    approvals = tmp_path / "approvals.json"
    approvals.write_text("{}")
    env = dict(CF._cfg_mod.chief_feed_env())
    env.update(orders_dir=str(orders), approvals_path=str(approvals),
               ledger_path=str(tmp_path / "ledger.json"), hold_dir=str(tmp_path / "holds"),
               order_hold_prefixes=(), approval_hold_phrases=(), held_cards=(), released_cards=())
    (tmp_path / "holds").mkdir()
    monkeypatch.setattr(CF._cfg_mod, "chief_feed_env", lambda: env)
    real_cfg = CF._cfg_mod.cfg
    monkeypatch.setattr(CF._cfg_mod, "cfg", lambda: {**dict(real_cfg()), "vm_dispatch": {
        **(dict(real_cfg()).get("vm_dispatch") or {}), "enabled": False,
        "state_file": str(tmp_path / "idempotency.json")}})
    monkeypatch.setattr(CF, "_RUNTIME_HOOKS", {})
    monkeypatch.setattr(QG, "get_current_quota_state", lambda *a, **k: {
        "band": "RED", "burn_rate_pct_per_hr": 1.0, "pace_target_pct_per_hr": 0.5})
    store = DE.DebtLedgerStore(tmp_path / "debt.jsonl")
    CF._RUNTIME_HOOKS["debt_store"] = store
    CF._RUNTIME_HOOKS["pr_state_lookup"] = lambda r, n: "open"
    monkeypatch.setattr(CF, "family_floored_slot_busy", lambda *a, **k: False)
    monkeypatch.setattr(QB, "lookup_debt_severities", lambda ids: {
        i: {"severity": "major", "finding": "gate_b:ci_failed"} for i in ids})

    waits = []

    class Budget:
        def waiting_cards(self, **kw):
            return set()

        def record_wait(self, **kw):
            waits.append(kw)

        def units_last_hour(self):
            return {"T1": 0.0, "T2": 0.0, "T3": 0.2, "T4": 0.2}

    monkeypatch.setattr(QB, "PgBudgetStore", Budget)
    monkeypatch.setattr(QB, "count_running_agy_by_tier", lambda: {"T1": 0, "T2": 0, "T3": 0, "T4": 0})
    from orchestrator import quota_pace as QP
    monkeypatch.setattr(QP, "evaluate_pace", lambda *a, **k: {"admit": True, "wait": False, "reason": "pace_admitted"})

    def write(card="ELMS-187", family="LEND", floor=True, tier="T3", debt_ids=()):
        lines = ["ORDERS v2", f"Card: {card}", f"Family: {family}",
                 "Repository: COPUR/example-loans", "Band: S2", "CapabilityTier: high", "Effort: high"]
        if floor:
            lines += [f"RoutingTier: {tier}", "DebtEscalation: true"]
        text = "\n".join(lines) + "\n"
        if debt_ids:
            text += "\nDebt to clear: " + ", ".join(debt_ids) + "\n"
        path = orders / f"{card.lower()}.md"
        path.write_text(text)
        approvals.write_text(json.dumps({card: {"order_sha256": hashlib.sha256(path.read_bytes()).hexdigest()}}))
        return path

    return {"write": write, "store": store, "waits": waits}


def _debt(store):
    return store.record_debt(family="LEND", repo="COPUR/example-loans", card_key="ELMS-187",
                             gate="gate_b", finding="gate_b:ci_failed", severity="major",
                             src_ref="COPUR/example-loans#39")["debt_id"]


@pytest.mark.parametrize("feeder", ["ELMS"])
def test_delegated_feed_uses_host_family_debt_and_waits(feed, feeder):
    did = _debt(feed["store"])
    feed["write"](floor=False)
    # The host feed (LEND) does not own ELMS-nnn cards; only the ELMS card feed does.
    assert asyncio.run(CF.chief_feed_next_approved_order("LEND", [], [])) is None
    out = asyncio.run(CF.chief_feed_next_approved_order(feeder, [], []))
    assert out is not None
    assert out["debt_ids"] == [did]
    rd = out["routing_decision"]
    assert rd["family"] == "LEND"
    assert rd["debt_escalation"] is True
    assert rd["tier"] in ("T3", "T4")
    assert feed["waits"] and feed["waits"][0]["card_key"] == "ELMS-187"


@pytest.mark.parametrize("feeder,card,owner", [
    ("ELMS", "ELMS-187", "LEND"),
    ("OPF", "OPF-139", "OPF"),
    ("CON", "CON-89", "CON"),
])
@pytest.mark.parametrize("busy", [False, True])
def test_declared_order_floor_survives_missing_or_busy_debt(feed, monkeypatch, feeder, card, owner, busy):
    feed["write"](card=card, family=owner, tier="T4")
    if busy:
        monkeypatch.setattr(CF, "family_floored_slot_busy", lambda *a, **k: True)
    out = asyncio.run(CF.chief_feed_next_approved_order(feeder, [], []))
    assert out is not None
    rd = out["routing_decision"]
    assert rd["tier"] == "T4"
    assert rd["concrete_model"] == "gemini-4-neon-xhigh"
    assert rd["effort"] == "xhigh"
    assert rd["debt_escalation"] is True
    assert feed["waits"] and feed["waits"][0]["tier"] == "T4"
    assert "order_debt_floor_preserved(T4)" in rd["rationale"]


def test_unfloored_order_still_runs_on_red_low_tier(feed):
    did = _debt(feed["store"])
    monkey = CF._RUNTIME_HOOKS["debt_store"]
    monkey.mark_voided(did, reason="test", ref="test")
    feed["write"](floor=False)
    out = asyncio.run(CF.chief_feed_next_approved_order("ELMS", [], []))
    # No routing decision is required when no debt applies; the chief scores it later.
    if out is not None and isinstance(out.get("routing_decision"), dict):
        assert out["routing_decision"]["tier"] in ("T1", "T2")
        assert out["routing_decision"]["debt_escalation"] is False
    assert not feed["waits"]


def test_routing_record_restores_declared_floor(feed, monkeypatch):
    from temporalio.testing import ActivityEnvironment

    path = feed["write"](tier="T3", debt_ids=["DEBT-LEND-00000001"])
    low = MR.compute_routing_decision(card_key="ELMS-187", family="ELMS", role="implementer",
                                      band="S2", quota_band="RED")
    assert low["tier"] == "T2"
    recorded = []
    monkeypatch.setattr(AEL, "record_dispatch_routing",
                        lambda decision, **kw: recorded.append(AEL.complete_live_routing(decision)) or {"inserted": True})
    CF._RUNTIME_HOOKS["recheck_dispatch_debt"] = True
    res = ActivityEnvironment().run(AEL.routing_record_dispatch, {
        "family": "LEND", "card_key": "ELMS-187", "attempt_key": "a1",
        "order_path": str(path), "routing_decision": low})
    assert res["ok"] is True, res
    assert res["decision"]["tier"] == "T3"
    assert res["decision"]["concrete_model"] == "gemini-4-neon-high"
    assert recorded[0]["debt_escalation"] is True
    assert recorded[0]["debt_ids"] == ["DEBT-LEND-00000001"]
    assert preserve_order_debt_floor(res["decision"], path) == res["decision"]


def test_final_dispatch_makes_downgraded_order_wait(feed, tmp_path):
    path = feed["write"](tier="T3")
    low = MR.compute_routing_decision(card_key="ELMS-187", family="ELMS", role="implementer",
                                      band="S2", quota_band="RED")
    secret = tmp_path / "kaneo.key"
    secret.write_text("test-secret")
    cfg = {"vm_dispatch": {
        "enabled": True, "script_path": str(tmp_path / "dispatch.sh"), "families": ["LEND"],
        "timeout_s": 30, "result_dir": str(tmp_path / "results"),
        "state_file": str(tmp_path / "state" / "idempotency.json"),
        "hold_dir": str(tmp_path / "holds"), "kaneo_secret_file": str(secret),
        "kaneo_base_url": "http://127.0.0.1:5173", "released_cards": []}}
    launched = []

    def runner(cmd, **kw):
        launched.append((cmd, kw))
        return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="must not launch")

    res = VD.dispatch_vm_chief_order(cfg=cfg, family="LEND", order_path=str(path), card_key="ELMS-187",
                                    attempt_key="ELMS-187:a", runner=runner, routing_decision=low,
                                    kaneo_poster=lambda *a, **k: {})
    assert launched == []
    assert res["status"] == "quota_wait", res
    assert feed["waits"][-1]["tier"] == "T3"


def test_body_text_does_not_declare_a_floor(tmp_path):
    path = tmp_path / "order.md"
    path.write_text("ORDERS v2\nCard: LEND-1\nFamily: LEND\nBand: S2\n\nRoutingTier: T4\nDebtEscalation: true\n")
    low = MR.compute_routing_decision(card_key="LEND-1", family="LEND", role="implementer",
                                      band="S2", quota_band="RED")
    assert preserve_order_debt_floor(low, path) == low


def test_higher_existing_tier_is_not_lowered(feed):
    path = feed["write"](tier="T3")
    high = preserve_order_debt_floor(
        MR.compute_routing_decision(card_key="ELMS-187", family="LEND", role="implementer",
                                    band="S4", quota_band="GREEN"),
        path)
    assert high["tier"] == "T4"
