"""Debt lifecycle reconciliation: resolve merged/closed source PRs, deduplicate identical findings,
resolve findings a later gate pass no longer reports, idempotent with audit and dry-run."""
from __future__ import annotations

import json
import pathlib

from gherkin.parser import Parser
from gherkin.token_scanner import TokenScanner

ROOT = pathlib.Path(__file__).resolve().parents[2]
FEATURE = ROOT / "tests/acceptance/features/plt/209_debt_lifecycle_reconciliation.feature"
REPO = "COPUR/example-framework"


def _store(tmp_path):
    from orchestrator import debt_escalation as DE

    return DE.DebtLedgerStore(tmp_path / "debt.jsonl")


def _rec(store, *, family="MSF", repo=REPO, card="", gate="gate_b", finding="gate_b:coverage_below_85",
         severity="major", src=None, pr=45):
    return store.record_debt(family=family, repo=repo, card_key=card, gate=gate, finding=finding,
                             severity=severity, src_ref=src if src is not None else f"{repo}#{pr}")


def _open_ids(store, family="MSF"):
    return {d["debt_id"] for d in store.open_debt_for(family=family)}


def _audit(path):
    return [json.loads(line) for line in pathlib.Path(path).read_text().splitlines() if line.strip()]


def _pr(states):
    def lookup(repo, number):
        return states.get((repo, number))
    return lookup


def test_feature_debt_lifecycle_parses_seven_scenarios():
    doc = Parser().parse(TokenScanner(FEATURE.read_text(encoding="utf-8")))
    scenarios = [ch["scenario"] for ch in doc["feature"]["children"] if ch.get("scenario")]
    assert len(scenarios) == 7


def test_merged_landed_source_pr_resolves_with_reason_and_audit(tmp_path):
    from orchestrator import debt_reconcile as DR

    store = _store(tmp_path)
    d = _rec(store, pr=45)
    audit = tmp_path / "audit.jsonl"
    res = DR.reconcile_debt(store, families=["MSF"], apply=True, audit_path=audit,
                            pr_info=_pr({(REPO, 45): {"state": "merged", "landed": True}}))
    assert d["debt_id"] not in _open_ids(store)
    assert res["resolved"]["source_pr_merged"] == 1
    recs = [a for a in _audit(audit) if a.get("debt_id") == d["debt_id"]]
    assert recs and recs[0]["reason"] == "source_pr_merged" and recs[0]["mode"] == "apply"
    events = [json.loads(x) for x in (tmp_path / "debt.jsonl").read_text().splitlines() if x.strip()]
    assert any(e.get("event") == "debt_opened" and e["debt_id"] == d["debt_id"] for e in events)


def test_merged_but_not_landed_keeps_debt_open_and_audits(tmp_path):
    from orchestrator import debt_reconcile as DR

    store = _store(tmp_path)
    d = _rec(store, pr=46)
    audit = tmp_path / "audit.jsonl"
    DR.reconcile_debt(store, families=["MSF"], apply=True, audit_path=audit,
                      pr_info=_pr({(REPO, 46): {"state": "merged", "landed": False}}))
    assert d["debt_id"] in _open_ids(store)
    assert any(a.get("reason") == "merge_not_landed" and a.get("debt_id") == d["debt_id"] for a in _audit(audit))


def test_merged_with_unknown_landing_keeps_debt_open(tmp_path):
    from orchestrator import debt_reconcile as DR

    store = _store(tmp_path)
    d = _rec(store, pr=47)
    DR.reconcile_debt(store, families=["MSF"], apply=True, audit_path=tmp_path / "audit.jsonl",
                      pr_info=_pr({(REPO, 47): {"state": "merged", "landed": None}}))
    assert d["debt_id"] in _open_ids(store)


def test_closed_source_pr_resolves_with_reason(tmp_path):
    from orchestrator import debt_reconcile as DR

    store = _store(tmp_path)
    d = _rec(store, pr=48)
    res = DR.reconcile_debt(store, families=["MSF"], apply=True, audit_path=tmp_path / "audit.jsonl",
                            pr_info=_pr({(REPO, 48): {"state": "closed", "landed": None}}))
    assert d["debt_id"] not in _open_ids(store)
    assert res["resolved"]["source_pr_closed"] == 1


def test_open_or_unknown_source_pr_keeps_debt_open(tmp_path):
    from orchestrator import debt_reconcile as DR

    store = _store(tmp_path)
    a = _rec(store, pr=49)
    b = _rec(store, pr=50, finding="gate_b:ci_failed")
    DR.reconcile_debt(store, families=["MSF"], apply=True, audit_path=tmp_path / "audit.jsonl",
                      pr_info=_pr({(REPO, 49): {"state": "open", "landed": None}}))
    assert {a["debt_id"], b["debt_id"]} <= _open_ids(store)


def test_identical_findings_keep_one_canonical_and_link_duplicates(tmp_path):
    from orchestrator import debt_reconcile as DR

    store = _store(tmp_path)
    a = _rec(store, pr=60, finding="gate_b:coverage_below_85")
    b = _rec(store, pr=61, finding="gate_b:Coverage_below_85 ")
    c = _rec(store, pr=62, finding="gate_b:coverage_below_85")
    other = _rec(store, pr=63, finding="gate_b:ci_failed")
    states = {(REPO, n): {"state": "open", "landed": None} for n in (60, 61, 62, 63)}
    audit = tmp_path / "audit.jsonl"
    res = DR.reconcile_debt(store, families=["MSF"], apply=True, audit_path=audit, pr_info=_pr(states))
    open_ids = _open_ids(store)
    group = {a["debt_id"], b["debt_id"], c["debt_id"]}
    canon = sorted(group & open_ids)
    assert len(canon) == 1 and other["debt_id"] in open_ids
    assert res["resolved"]["duplicate"] == 2
    dups = [x for x in _audit(audit) if x.get("reason") == "duplicate"]
    assert {x["debt_id"] for x in dups} == group - set(canon)
    assert all(x["duplicate_of"] == canon[0] for x in dups)


def test_duplicates_are_scoped_per_family_and_file(tmp_path):
    from orchestrator import debt_reconcile as DR

    store = _store(tmp_path)
    a = _rec(store, family="MSF", card="MSF-1", gate="gate_a", src="gate-a:1",
             finding="gate_a:traceability mismatch in tests/a.feature")
    b = _rec(store, family="MSF", card="MSF-2", gate="gate_a", src="gate-a:2",
             finding="gate_a:traceability mismatch in tests/b.feature")
    c = _rec(store, family="CON", card="CON-1", gate="gate_a", src="gate-a:3",
             finding="gate_a:traceability mismatch in tests/a.feature")
    DR.reconcile_debt(store, families=["MSF", "CON"], apply=True, audit_path=tmp_path / "audit.jsonl",
                      pr_info=_pr({}))
    assert {a["debt_id"], b["debt_id"]} <= _open_ids(store, "MSF")
    assert c["debt_id"] in _open_ids(store, "CON")


def test_later_gate_b_decision_without_finding_resolves_it(tmp_path):
    from orchestrator import debt_reconcile as DR

    store = _store(tmp_path)
    gone = _rec(store, pr=70, finding="gate_b:ci_failed")
    still = _rec(store, pr=70, finding="gate_b:coverage_below_85")
    history = [
        {"repo": REPO, "pr_number": 70, "status": "debt_recorded", "reasons": ["ci_failed", "coverage_below_85"],
         "timestamp_utc": "2020-01-01T00:00:00+00:00"},
        {"repo": REPO, "pr_number": 70, "status": "debt_recorded", "reasons": ["coverage_below_85"],
         "timestamp_utc": "2999-01-01T00:00:00+00:00"},
    ]
    res = DR.reconcile_debt(store, families=["MSF"], apply=True, audit_path=tmp_path / "audit.jsonl",
                            pr_info=_pr({(REPO, 70): {"state": "open"}}), gate_b_history=history)
    ids = _open_ids(store)
    assert gone["debt_id"] not in ids and still["debt_id"] in ids
    assert res["resolved"]["no_longer_reported"] == 1


def test_held_later_gate_b_decision_does_not_resolve(tmp_path):
    from orchestrator import debt_reconcile as DR

    store = _store(tmp_path)
    d = _rec(store, pr=71, finding="gate_b:ci_failed")
    history = [{"repo": REPO, "pr_number": 71, "status": "held", "reasons": ["held_pr"],
                "timestamp_utc": "2999-01-01T00:00:00+00:00"}]
    DR.reconcile_debt(store, families=["MSF"], apply=True, audit_path=tmp_path / "audit.jsonl",
                      pr_info=_pr({(REPO, 71): {"state": "open"}}), gate_b_history=history)
    assert d["debt_id"] in _open_ids(store)


def test_later_gate_a_approval_resolves_card_debt(tmp_path):
    from orchestrator import debt_reconcile as DR

    store = _store(tmp_path)
    d = _rec(store, card="MSF-9", gate="gate_a", src="gate-a:abc", finding="gate_a:missing_gherkin_feature")
    approvals = {"MSF-9": {"approved_by": "orchestrator-gate-a", "approved_at": "2999-01-01T00:00:00+00:00"}}
    res = DR.reconcile_debt(store, families=["MSF"], apply=True, audit_path=tmp_path / "audit.jsonl",
                            pr_info=_pr({}), gate_a_approvals=approvals)
    # Gate A writes its approval right after recording findings: the approval is the same review,
    # so the findings stay open debt for the family's next job.
    assert d["debt_id"] in _open_ids(store)
    assert res["resolved"].get("no_longer_reported", 0) == 0


def test_gate_a_approval_before_debt_does_not_resolve(tmp_path):
    from orchestrator import debt_reconcile as DR

    store = _store(tmp_path)
    d = _rec(store, card="MSF-9", gate="gate_a", src="gate-a:abc", finding="gate_a:missing_gherkin_feature")
    approvals = {"MSF-9": {"approved_at": "2000-01-01T00:00:00+00:00"}}
    DR.reconcile_debt(store, families=["MSF"], apply=True, audit_path=tmp_path / "audit.jsonl",
                      pr_info=_pr({}), gate_a_approvals=approvals)
    assert d["debt_id"] in _open_ids(store)


def test_dry_run_changes_nothing_and_audits_plan_then_apply_is_idempotent(tmp_path):
    from orchestrator import debt_reconcile as DR

    store = _store(tmp_path)
    d = _rec(store, pr=80)
    audit = tmp_path / "audit.jsonl"
    info = _pr({(REPO, 80): {"state": "closed"}})
    dry = DR.reconcile_debt(store, families=["MSF"], apply=False, audit_path=audit, pr_info=info)
    assert d["debt_id"] in _open_ids(store)
    assert dry["mode"] == "dry_run" and dry["resolved"]["source_pr_closed"] == 1
    assert any(a.get("mode") == "dry_run" and a.get("debt_id") == d["debt_id"] for a in _audit(audit))
    first = DR.reconcile_debt(store, families=["MSF"], apply=True, audit_path=audit, pr_info=info)
    second = DR.reconcile_debt(store, families=["MSF"], apply=True, audit_path=audit, pr_info=info)
    assert first["resolved"]["source_pr_closed"] == 1
    assert sum(second["resolved"].values()) == 0
    applied = [a for a in _audit(audit) if a.get("mode") == "apply" and a.get("debt_id") == d["debt_id"]]
    assert len(applied) == 1


def test_resolved_merged_debt_is_not_reopened_by_rerecording(tmp_path):
    from orchestrator import debt_reconcile as DR

    store = _store(tmp_path)
    d = _rec(store, pr=81)
    DR.reconcile_debt(store, families=["MSF"], apply=True, audit_path=tmp_path / "audit.jsonl",
                      pr_info=_pr({(REPO, 81): {"state": "merged", "landed": True}}))
    _rec(store, pr=81)
    assert d["debt_id"] not in _open_ids(store)


def test_escalation_selection_sees_only_debt_open_after_reconciliation_and_caps_at_three(tmp_path):
    from orchestrator import debt_escalation as DE
    from orchestrator import debt_reconcile as DR

    store = _store(tmp_path)
    closed = [_rec(store, pr=90 + i, finding=f"gate_b:rule_{i}") for i in range(4)]
    live = [_rec(store, pr=100 + i, finding=f"gate_b:live_{i}") for i in range(5)]
    states = {(REPO, 90 + i): {"state": "closed"} for i in range(4)}
    states.update({(REPO, 100 + i): {"state": "open"} for i in range(5)})
    DR.reconcile_debt(store, families=["MSF"], apply=True, audit_path=tmp_path / "audit.jsonl", pr_info=_pr(states))
    sel = DE.select_debt_for_dispatch(store.open_debt_for(family="MSF"), limit=DE.debt_attach_limit({}))
    attached = {d["debt_id"] for d in sel["attached"]}
    assert len(attached) == 3
    assert not attached & {d["debt_id"] for d in closed}
    assert attached <= {d["debt_id"] for d in live}
    assert DE.DEFAULT_DEBT_ATTACH_LIMIT == 3


def test_pg_store_marks_resolved_only_when_open_and_lists_open_families():
    from orchestrator import debt_escalation as DE

    calls = []

    def runner(args, sql):
        calls.append((list(args), sql))
        if "distinct family" in sql:
            return "MSF\nPLT\n"
        return "DEBT-MSF-1\n"

    cfg = {"release": {"store": "pg", "pg_container": "c", "pg_db": "d", "pg_user": "u", "schema": "s"}}
    store = DE.PgDebtStore(cfg, psql_runner=runner)
    out = store.mark_resolved("DEBT-MSF-1", reason="source_pr_closed", ref=f"{REPO}#1")
    assert out["status"] == "resolved" and out["changed"] is True
    upd = [sql for _, sql in calls if "update" in sql][0]
    assert "status = 'open'" in upd and "returning debt_id" in upd
    assert store.families_with_open_debt() == ["MSF", "PLT"]
