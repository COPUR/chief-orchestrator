"""Regressions: orphaned duplicate debt, orchestrator-internal debt, and debt status at routing time."""
from __future__ import annotations

import json

import pytest

REPO = "COPUR/example-framework"
FUTURE = "2999-01-01T00:00:00+00:00"

# Duplicate debt whose canonical was resolved as no_longer_reported while the duplicate's own PR
# still reported the finding.
REAL_CASES = [
    ('CON', 'COPUR/EV_PnC_Consent_decision', 24, 36, 'gate_b:ci_pending', 'DEBT-CON-665DB554', 'DEBT-CON-C87C07B7'),
    ('CON', 'COPUR/EV_PnC_Consent_decision', 54, 36, 'gate_b:ci_pending', 'DEBT-CON-0A9136C6', 'DEBT-CON-C87C07B7'),
    ('DEN', 'COPUR/daily-ev-news-agent', 128, 107, 'gate_b:ci_failed', 'DEBT-DEN-E248BC10', 'DEBT-DEN-2324F4BD'),
    ('LEND', 'COPUR/enhanced-loan-management', 26, 40, 'gate_b:ci_pending', 'DEBT-LEND-4312B6E2', 'DEBT-LEND-5517EA0C'),
    ('MSF', 'COPUR/MasruFi_Framework', 44, 52, 'gate_b:ci_pending', 'DEBT-MSF-02573A08', 'DEBT-MSF-D41D2B79'),
    ('MSF', 'COPUR/MasruFi_Framework', 45, 52, 'gate_b:ci_pending', 'DEBT-MSF-4D9C47C8', 'DEBT-MSF-D41D2B79'),
    ('OPF', 'COPUR/OPF_Agentive_Platform_V4', 34, 20, 'gate_b:ci_pending', 'DEBT-OPF-52612276', 'DEBT-OPF-DC9ECFC0'),
]


def _store(tmp_path):
    from orchestrator import debt_escalation as DE
    return DE.DebtLedgerStore(tmp_path / "debt.jsonl")


def _rec(store, family="MSF", repo=REPO, pr=1, finding="gate_b:ci_pending", gate="gate_b", card="", src=None):
    return store.record_debt(family=family, repo=repo, card_key=card, gate=gate, finding=finding,
                             severity="major", src_ref=src or f"{repo}#{pr}")


def _open(store, family="MSF"):
    return {d["debt_id"] for d in store.open_debt_for(family=family)}


def _b(repo, pr, reasons=(), ts=FUTURE):
    return {"repo": repo, "pr_number": pr, "status": "debt_recorded" if reasons else "merged",
            "reasons": list(reasons), "timestamp_utc": ts}


def _run(store, tmp_path, *, families=("MSF",), history=(), approvals=None, states=None, apply=True):
    from orchestrator import debt_reconcile as DR
    states = states or {}
    return DR.reconcile_debt(
        store, families=list(families) if families is not None else None, apply=apply,
        audit_path=tmp_path / "audit.jsonl",
        pr_info=lambda r, n: states.get((r, n), {"state": "open"}),
        gate_b_history=list(history), gate_a_approvals=approvals or {},
    )


def _legacy(store, case):
    fam, repo, dup_pr, can_pr, finding, dup_id, can_id = case
    can = _rec(store, fam, repo, can_pr, finding)
    dup = _rec(store, fam, repo, dup_pr, finding)
    assert (dup["debt_id"], can["debt_id"]) == (dup_id, can_id)
    store.mark_resolved(dup_id, reason="duplicate", ref=can_id, duplicate_of=can_id)
    store.mark_resolved(can_id, reason="no_longer_reported", ref=f"{repo}#{can_pr}")
    return dup, can


@pytest.mark.parametrize("case", REAL_CASES, ids=[c[5] for c in REAL_CASES])
def test_real_duplicate_rerecorded_on_its_own_pr_is_promoted(tmp_path, case):
    store = _store(tmp_path)
    dup, can = _legacy(store, case)
    fam, repo, dup_pr, can_pr, finding, dup_id, can_id = case
    assert _open(store, fam) == set()

    _rec(store, fam, repo, dup_pr, finding)
    assert _open(store, fam) == {dup_id}
    promoted = store._file_state()[dup_id]
    assert not promoted.get("duplicate_of")
    assert not promoted.get("resolve_reason")

    code = finding.split(":", 1)[1]
    history = [_b(repo, can_pr, []), _b(repo, dup_pr, [code])]
    _run(store, tmp_path, families=[fam], history=history)
    assert _open(store, fam) == {dup_id}


@pytest.mark.parametrize("case", REAL_CASES, ids=[c[5] for c in REAL_CASES])
def test_real_orphaned_duplicate_is_repaired_by_reconciliation(tmp_path, case):
    store = _store(tmp_path)
    _legacy(store, case)
    fam, repo, dup_pr, can_pr, finding, dup_id, can_id = case
    history = [_b(repo, can_pr, []), _b(repo, dup_pr, [finding.split(":", 1)[1]])]

    _run(store, tmp_path, families=[fam], history=history, apply=False)
    assert _open(store, fam) == set()

    _run(store, tmp_path, families=None, history=history)
    assert _open(store, fam) == {dup_id}
    before = store.path.read_text()
    _run(store, tmp_path, families=None, history=history)
    assert store.path.read_text() == before


@pytest.mark.parametrize("case", REAL_CASES, ids=[c[5] for c in REAL_CASES])
def test_real_case_single_run_never_links_to_a_superseded_canonical(tmp_path, case):
    store = _store(tmp_path)
    fam, repo, dup_pr, can_pr, finding, dup_id, can_id = case
    _rec(store, fam, repo, can_pr, finding)
    _rec(store, fam, repo, dup_pr, finding)
    history = [_b(repo, can_pr, []), _b(repo, dup_pr, [finding.split(":", 1)[1]])]
    _run(store, tmp_path, families=[fam], history=history)
    state = store._file_state()
    assert state[can_id]["status"] == "resolved"
    assert state[can_id]["resolve_reason"] == "no_longer_reported"
    assert state[dup_id]["status"] == "open"
    for rec in state.values():
        if rec["status"] == "duplicate":
            assert state[rec["duplicate_of"]]["status"] == "open"


def test_duplicate_rerecording_stays_duplicate_only_while_canonical_is_open(tmp_path):
    store = _store(tmp_path)
    can = _rec(store, pr=1)
    dup = _rec(store, pr=2)
    store.mark_resolved(dup["debt_id"], reason="duplicate", ref=can["debt_id"], duplicate_of=can["debt_id"])
    _rec(store, pr=2)
    assert _open(store) == {can["debt_id"]}

    void = _rec(store, pr=3)
    store.mark_voided(void["debt_id"], reason="invalid", ref="audit")
    _rec(store, pr=3)
    assert void["debt_id"] not in _open(store)


def test_orphaned_duplicates_are_closed_or_grouped_by_their_own_state(tmp_path):
    store = _store(tmp_path)
    can = _rec(store, pr=1)
    live1, live2 = _rec(store, pr=2), _rec(store, pr=3)
    gone, closed = _rec(store, pr=4), _rec(store, pr=5)
    for d in (live1, live2, gone, closed):
        store.mark_resolved(d["debt_id"], reason="duplicate", ref=can["debt_id"], duplicate_of=can["debt_id"])
    store.mark_resolved(can["debt_id"], reason="no_longer_reported", ref=f"{REPO}#1")

    history = [_b(REPO, n, ["ci_pending"]) for n in (2, 3, 5)] + [_b(REPO, 4, [])]
    _run(store, tmp_path, history=history, states={(REPO, 5): {"state": "closed"}})
    state = store._file_state()
    live = {live1["debt_id"], live2["debt_id"]}
    opened = _open(store)
    assert len(opened) == 1 and opened <= live
    promoted = next(iter(opened))
    other = next(iter(live - opened))
    assert state[other]["status"] == "duplicate"
    assert state[other]["duplicate_of"] == promoted
    assert state[gone["debt_id"]]["status"] == "resolved"
    assert state[gone["debt_id"]]["resolve_reason"] == "no_longer_reported"
    assert state[closed["debt_id"]]["status"] == "resolved"
    assert state[closed["debt_id"]]["resolve_reason"] == "source_pr_closed"


@pytest.mark.parametrize("finding", [
    "cap_rework_exhausted_top_tier pr#127 head abcdef123456; reasons: ci_pending",
    "cap_rework_exhausted_top_tier pr#98 head abcdef123456",
    "gate_b:cap_rework_exhausted_top_tier",
    "orchestrator_internal_failure",
    "gate_b:orchestrator_internal_failure",
])
def test_internal_debt_is_not_resolved_by_later_gate_b_decision(tmp_path, finding):
    store = _store(tmp_path)
    internal = _rec(store, pr=98, finding=finding)
    reported = _rec(store, pr=98, finding="gate_b:ci_failed")
    history = [_b(REPO, 98, [])]
    _run(store, tmp_path, history=history)
    assert _open(store) == {internal["debt_id"]}
    assert reported["debt_id"] not in _open(store)

    _run(store, tmp_path, history=history, states={(REPO, 98): {"state": "merged", "landed": False}})
    assert _open(store) == {internal["debt_id"]}
    _run(store, tmp_path, history=history, states={(REPO, 98): {"state": "merged", "landed": True}})
    assert store._file_state()[internal["debt_id"]]["resolve_reason"] == "source_pr_merged"


def test_internal_debt_wrongly_resolved_is_reopened_once(tmp_path):
    store = _store(tmp_path)
    ids = []
    for fam, pr in (("DEN", 127), ("OPF", 98)):
        d = _rec(store, fam, pr=pr, finding=f"cap_rework_exhausted_top_tier pr#{pr} head abcdef123456")
        store.mark_resolved(d["debt_id"], reason="no_longer_reported", ref=f"{REPO}#{pr}")
        ids.append((fam, d["debt_id"]))
    legit = _rec(store, "DEN", pr=130, finding="cap_rework_exhausted_top_tier pr#130 head abcdef123456")
    store.mark_resolved(legit["debt_id"], reason="source_pr_closed", ref=f"{REPO}#130")

    _run(store, tmp_path, families=["DEN", "OPF"], apply=False)
    assert not _open(store, "DEN") and not _open(store, "OPF")
    _run(store, tmp_path, families=None)
    assert _open(store, "DEN") == {ids[0][1]}
    assert _open(store, "OPF") == {ids[1][1]}
    _run(store, tmp_path, families=None,
         history=[_b(REPO, 127, []), _b(REPO, 98, [])])
    assert _open(store, "DEN") == {ids[0][1]}
    assert _open(store, "OPF") == {ids[1][1]}


@pytest.fixture()
def routing(tmp_path, monkeypatch):
    from orchestrator import agent_economics_ledger as AEL
    from orchestrator import chief_feed as CF
    from orchestrator import debt_reconcile as DR

    store = _store(tmp_path)
    recorded = []

    def record(decision, **meta):
        from orchestrator import agent_economics_ledger as ledger
        if decision.get("event") == "routing_refused":
            recorded.append(dict(decision))
        else:
            recorded.append(ledger.complete_live_routing(decision))
        return {"inserted": True}

    monkeypatch.setattr(AEL, "record_dispatch_routing", record)
    CF.set_chief_feed_runtime_hooks(debt_store=store)
    CF._RUNTIME_HOOKS["recheck_dispatch_debt"] = True
    CF._RUNTIME_HOOKS["pr_state_lookup"] = lambda r, n: "open"
    env = {"store": store, "recorded": recorded, "history": [], "approvals": {}}
    # Reconciliation hooks supply the same evidence sources; dynamic values are read below.
    DR.set_debt_reconcile_hooks(gate_b_history=env["history"], gate_a_approvals=env["approvals"])
    yield env
    DR.clear_debt_reconcile_hooks()


def _dispatch(env, tmp_path, debt_ids, *, family="LEND", extra=""):
    from temporalio.testing import ActivityEnvironment
    from orchestrator import agent_economics_ledger as AEL
    from orchestrator import model_routing as MR

    order = tmp_path / "order.md"
    order.write_text(f"ORDERS v2\nCard: {family}-181\nFamily: {family}\nBand: S3\nDebtEscalation: true\n{extra}\nbody\n")
    decision = MR.compute_routing_decision(card_key=f"{family}-181", family=family, role="implementer",
                                           band="S3", debt_ids=list(debt_ids))
    return ActivityEnvironment().run(AEL.routing_record_dispatch, {
        "family": family, "card_key": f"{family}-181", "attempt_key": "a1", "order_path": str(order),
        "repo": REPO, "role": "implementer", "band": "S3", "debt_ids": list(debt_ids),
        "routing_decision": decision,
    })


def test_open_real_debt_still_raises_dispatch_tier(routing, tmp_path):
    store = routing["store"]
    d = _rec(store, "LEND", pr=38, finding="gate_b:ci_failed", card="LEND-181")
    res = _dispatch(routing, tmp_path, [d["debt_id"]])
    assert res["ok"] is True
    assert res["decision"]["tier"] == "T4"
    assert res["decision"]["debt_escalation"] is True
    assert res["decision"]["debt_ids"] == [d["debt_id"]]


@pytest.mark.parametrize("reason", ["source_pr_merged", "source_pr_closed", "no_longer_reported", "duplicate", "cleared", "voided"])
def test_debt_closed_after_attachment_does_not_raise_tier(routing, tmp_path, reason):
    store = routing["store"]
    d = _rec(store, "LEND", pr=38, finding="gate_b:ci_failed")
    if reason == "cleared":
        store.mark_cleared(d["debt_id"], pr_ref=f"{REPO}#38")
    elif reason == "voided":
        store.mark_voided(d["debt_id"], reason="invalid", ref="audit")
    else:
        store.mark_resolved(d["debt_id"], reason=reason, ref="reconcile")
    res = _dispatch(routing, tmp_path, [d["debt_id"]])
    assert res["ok"] is True, res
    dec = res["decision"]
    assert dec["tier"] == "T3"
    assert dec["debt_escalation"] is False
    assert dec["debt_ids"] == []
    assert d["debt_id"] in dec["rationale"]
    assert routing["recorded"][-1]["debt_ids"] == []


def test_gate_a_superseded_debt_does_not_uplift_before_next_reconciliation(routing, tmp_path):
    store = routing["store"]
    d = _rec(store, "LEND", gate="gate_a", card="ELMS-181", src="gate-a:example",
             finding="gate_a:invalid_target_repo")
    routing["approvals"]["ELMS-181"] = {"approved_at": FUTURE}
    res = _dispatch(routing, tmp_path, [d["debt_id"]])
    assert res["ok"] is True, res
    # A later approval timestamp belongs to the same Gate A review; its findings remain debt.
    assert d["debt_id"] in res["decision"]["debt_ids"]
    assert res["decision"]["debt_escalation"] is True


def test_partial_supersession_keeps_only_open_debt_and_escalation(routing, tmp_path):
    store = routing["store"]
    stale = _rec(store, "LEND", pr=38, finding="gate_b:ci_pending", card="LEND-181")
    live = _rec(store, "LEND", pr=39, finding="gate_b:ci_failed", card="LEND-181")
    internal = _rec(store, "LEND", pr=38, finding="cap_rework_exhausted_top_tier pr#38 head abcdef123456", card="LEND-181")
    routing["history"].append(_b(REPO, 38, []))
    res = _dispatch(routing, tmp_path, [stale["debt_id"], live["debt_id"], internal["debt_id"]])
    assert res["ok"] is True, res
    assert res["decision"]["tier"] == "T4"
    assert res["decision"]["debt_ids"] == [live["debt_id"], internal["debt_id"]]


def test_cap_rework_keeps_its_budget_tier_when_debt_is_superseded(routing, tmp_path):
    store = routing["store"]
    d = _rec(store, "LEND", pr=38, finding="gate_b:ci_failed")
    store.mark_resolved(d["debt_id"], reason="no_longer_reported", ref="reconcile")
    res = _dispatch(routing, tmp_path, [d["debt_id"]], extra="ReworkPr: 38\nRoutingTier: T4\n")
    assert res["ok"] is True, res
    assert res["decision"]["tier"] == "T4"
    assert res["decision"]["debt_escalation"] is False


def test_routing_refuses_when_current_debt_status_cannot_be_read(routing, tmp_path, monkeypatch):
    store = routing["store"]
    d = _rec(store, "LEND", pr=38, finding="gate_b:ci_failed")

    def broken(**kwargs):
        raise RuntimeError("debt store unavailable")

    monkeypatch.setattr(store, "open_debt_for", broken)
    res = _dispatch(routing, tmp_path, [d["debt_id"]])
    assert res["ok"] is False and res["refused"] is True
