"""False/stale gate debt must not push dispatches to the top tier.

Covers: audited voiding (no hard delete), per-dispatch debt cap, and escalation only on
open, real, non-trivial, non-stale debt. Owner rules kept: real debt still raises the tier
with a floor, effort is scored (no default), only neon/carbon models.
"""
from __future__ import annotations

import json
import pathlib

import pytest


def _rec(store, *, family="MSF", repo="COPUR/example-framework", card="MSF-1", gate="gate_b",
        finding="gate_b:coverage_below_85", severity="major", src="COPUR/example-framework#45"):
    return store.record_debt(family=family, repo=repo, card_key=card, gate=gate, finding=finding,
                             severity=severity, src_ref=src)


def test_file_store_void_is_audited_and_not_a_delete(tmp_path):
    from orchestrator import debt_escalation as DE

    store = DE.DebtLedgerStore(tmp_path / "debt.jsonl")
    d1 = _rec(store, finding="gate_a:truncated card context", gate="gate_a", src="gate-a:abc")
    d2 = _rec(store, finding="gate_b:ci_failed")
    out = store.mark_voided(d1["debt_id"], reason="truncation_bug_gate_a_reviewer_input", ref="PR#188")
    assert out["status"] == "voided"
    assert out["void_reason"] == "truncation_bug_gate_a_reviewer_input"
    assert out["void_ref"] == "PR#188"
    open_ids = [d["debt_id"] for d in store.open_debt_for(family="MSF")]
    assert d1["debt_id"] not in open_ids
    assert d2["debt_id"] in open_ids
    events = [json.loads(line) for line in (tmp_path / "debt.jsonl").read_text().splitlines() if line.strip()]
    # original open event is retained; the void is an appended audit event
    assert any(e.get("event") == "debt_opened" and e.get("debt_id") == d1["debt_id"] for e in events)
    voids = [e for e in events if e.get("event") == "debt_voided"]
    assert len(voids) == 1 and voids[0]["debt_id"] == d1["debt_id"] and voids[0]["void_ref"] == "PR#188"
    # idempotent: voiding again does not append a second audit event
    store.mark_voided(d1["debt_id"], reason="truncation_bug_gate_a_reviewer_input", ref="PR#188")
    events = [json.loads(line) for line in (tmp_path / "debt.jsonl").read_text().splitlines() if line.strip()]
    assert len([e for e in events if e.get("event") == "debt_voided"]) == 1


def test_void_requires_reason_and_reference(tmp_path):
    from orchestrator import debt_escalation as DE

    store = DE.DebtLedgerStore(tmp_path / "debt.jsonl")
    d1 = _rec(store)
    with pytest.raises(ValueError):
        store.mark_voided(d1["debt_id"], reason="", ref="PR#188")
    with pytest.raises(ValueError):
        store.mark_voided(d1["debt_id"], reason="truncation", ref="")


def test_pg_store_void_updates_status_without_delete_and_is_not_reopened():
    from orchestrator import debt_escalation as DE

    calls: list[str] = []

    def runner(args, sql):
        calls.append(sql)
        if "returning" in sql.lower() and "voided" in sql.lower():
            return "DEBT-MSF-00000001\n"
        return ""

    cfg = {"release": {"store": "pg", "pg_container": "c", "pg_db": "d", "pg_user": "u", "schema": "s"}}
    store = DE.PgDebtStore(cfg, psql_runner=runner)
    out = store.mark_voided("DEBT-MSF-00000001", reason="truncation_bug_gate_a_reviewer_input", ref="PR#188")
    assert out["status"] == "voided"
    joined = "\n".join(calls).lower()
    assert "delete" not in joined
    assert "status = 'voided'" in joined
    assert "void_reason" in joined and "void_ref" in joined
    _rec(store)
    joined = "\n".join(calls).lower()
    # re-recording the same finding must not silently reopen a voided record
    assert "'voided'" in joined.split("on conflict", 1)[1]


def _debt(i, severity="major", gate="gate_b", src="COPUR/example-framework#45", finding="gate_b:coverage_below_85"):
    return {"debt_id": f"DEBT-MSF-{i:08X}", "family": "MSF", "repo": "COPUR/example-framework", "card_key": "",
            "gate": gate, "finding": finding, "severity": severity, "src_ref": src, "status": "open",
            "created_at": f"2026-12-30 00:{i:02d}:00+00"}


def test_select_caps_to_highest_severity_and_defers_rest():
    from orchestrator import debt_escalation as DE

    debts = [_debt(1, "minor"), _debt(2, "major"), _debt(3, "blocker"), _debt(4, "major"), _debt(5, "major")]
    sel = DE.select_debt_for_dispatch(debts, limit=3)
    ids = [d["debt_id"] for d in sel["attached"]]
    assert len(ids) == 3
    assert ids[0] == "DEBT-MSF-00000003"  # blocker first
    assert "DEBT-MSF-00000001" not in ids  # minor loses to major
    assert sel["deferred_count"] == 2
    assert sel["escalating_ids"] == ids


def test_select_excludes_stale_voided_and_trivial_from_escalation():
    from orchestrator import debt_escalation as DE

    debts = [
        _debt(1, src="COPUR/example-framework#10"),  # PR closed -> stale
        _debt(2, src="COPUR/example-framework#11"),  # PR merged -> stale
        _debt(3, src="COPUR/example-framework#45"),  # PR open -> real
        dict(_debt(4), status="voided"),
        _debt(5, severity="trivial"),
    ]
    states = {("COPUR/example-framework", 10): "closed", ("COPUR/example-framework", 11): "merged",
              ("COPUR/example-framework", 45): "open"}
    sel = DE.select_debt_for_dispatch(debts, limit=3, pr_state=lambda repo, num: states.get((repo, num)))
    assert [d["debt_id"] for d in sel["attached"]] == ["DEBT-MSF-00000003"]
    assert sel["escalating_ids"] == ["DEBT-MSF-00000003"]
    assert sel["stale_count"] == 2

    only_stale = DE.select_debt_for_dispatch(debts[:2] + [debts[3], debts[4]], limit=3,
                                             pr_state=lambda repo, num: states.get((repo, num)))
    assert only_stale["attached"] == []
    assert only_stale["escalating_ids"] == []


def test_unknown_pr_state_is_not_treated_as_stale():
    from orchestrator import debt_escalation as DE

    sel = DE.select_debt_for_dispatch([_debt(1)], limit=3, pr_state=lambda repo, num: None)
    assert sel["escalating_ids"] == ["DEBT-MSF-00000001"]


def test_attach_limit_is_configurable_and_defaults_small(monkeypatch):
    from orchestrator import debt_escalation as DE

    assert DE.debt_attach_limit({}) == 3
    assert DE.debt_attach_limit({"debt": {"attach_limit": 5}}) == 5
    with pytest.raises(ValueError):
        DE.debt_attach_limit({"debt": {"attach_limit": 0}})


def _approved_order(tmp_path, band="S3"):
    orders = tmp_path / "orders"
    orders.mkdir(exist_ok=True)
    p = orders / "msf-rework.md"
    p.write_text(
        "ORDERS v2\nCard: MSF-66\nFamily: MSF\nRepository: COPUR/example-framework\n"
        f"Band: {band}\nCapabilityTier: high\nEffort: high\nScope: rework\n",
        encoding="utf-8",
    )
    return {"card_key": "MSF-66", "order_path": str(p), "repo": "COPUR/example-framework", "band": band}


def test_dispatch_with_only_stale_debt_is_scored_normally(tmp_path):
    from orchestrator import chief_feed as CF
    from orchestrator import debt_escalation as DE
    from orchestrator import model_routing as MR

    store = DE.DebtLedgerStore(tmp_path / "debt.jsonl")
    _rec(store, src="COPUR/example-framework#10")
    order = _approved_order(tmp_path, band="S3")
    out = CF.attach_open_debt_to_approved_order(
        "MSF", order, debt_store=store, pr_state=lambda repo, num: "closed" if num == 10 else "open"
    )
    normal = MR.compute_routing_decision(card_key="MSF-66", family="MSF", role="implementer", band="S3")
    routed = out.get("routing_decision") or normal
    assert routed["debt_escalation"] is False
    assert routed["tier"] == normal["tier"] == "T3"
    assert not out.get("debt_ids")
    assert "Debt to clear:" not in pathlib.Path(out["order_path"]).read_text(encoding="utf-8")


def test_dispatch_caps_attached_debt_and_real_debt_still_escalates(tmp_path):
    from orchestrator import chief_feed as CF
    from orchestrator import debt_escalation as DE

    store = DE.DebtLedgerStore(tmp_path / "debt.jsonl")
    for i in range(8):
        _rec(store, card="MSF-66", finding=f"gate_b:finding_{i}", src="COPUR/example-framework#45")
    order = _approved_order(tmp_path, band="S2")
    out = CF.attach_open_debt_to_approved_order(
        "MSF", order, debt_store=store, pr_state=lambda repo, num: "open"
    )
    assert len(out["debt_ids"]) == 3
    routed = out["routing_decision"]
    assert routed["debt_escalation"] is True
    assert routed["tier_uplift"] >= 1
    assert routed["thinking_mode"] == "on" and routed["effort"] != "low"
    assert "neon" in routed["concrete_model"] or "carbon" in routed["concrete_model"]
    text = pathlib.Path(out["order_path"]).read_text(encoding="utf-8")
    assert sum(1 for d in out["debt_ids"] if d in text) == 3


def test_voided_debt_does_not_escalate(tmp_path):
    from orchestrator import chief_feed as CF
    from orchestrator import debt_escalation as DE

    store = DE.DebtLedgerStore(tmp_path / "debt.jsonl")
    d = _rec(store, gate="gate_a", finding="gate_a:card context truncated mid-step", src="gate-a:x")
    store.mark_voided(d["debt_id"], reason="truncation_bug_gate_a_reviewer_input", ref="PR#188")
    order = _approved_order(tmp_path, band="S3")
    out = CF.attach_open_debt_to_approved_order("MSF", order, debt_store=store)
    assert not out.get("debt_ids")
    assert out.get("routing_decision") is None or out["routing_decision"]["debt_escalation"] is False
