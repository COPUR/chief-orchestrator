"""EL-203: Gate B merges a PR whose CI is green and that GitHub reports mergeable.

Gate B findings other than CI and mergeability (independent audit, coverage, manifest, Gherkin,
Java 25, dependency adoption, open blockers) are recorded as debt and no longer refuse the merge.
CI that is failed or pending, a conflict, a security blocker and a held PR still refuse the merge.
"""
from orchestrator import debt_escalation as DE
from orchestrator import gate_b_prod as GBP


def _pr(n: int, **over):
    pr = {
        "repo": "COPUR/SmartDock",
        "repo_language": "python",
        "pr_number": n,
        "head_sha": f"sha{n}",
        "card_key": f"PLT-{n}",
        "owning_chief": "PLT",
        "author": "chief-plt",
        "ci_status": "green",
        "audit": {"marker": False, "sha": "", "verdict": "", "auditor": "", "coverage_ok": False, "integrity_ok": False},
        "coverage_bundle_pct": 0.0,
        "coverage_modules": {"min_module": 0.0},
        "manifest_intact": False,
        "gherkin_ok": True,
        "java_25_ok": True,
        "dep_adoption_ok": True,
        "open_blockers": 1,
        "mergeable": True,
    }
    pr.update(over)
    return pr


def _sweep(tmp_path, prs, held=None):
    merges: list = []
    out = GBP.run_gate_b_production_sweep(
        prs=prs,
        paused=False,
        store=GBP.GateBDecisionStore(tmp_path / "decisions.json"),
        ledger=GBP.GateBProductionLedger(tmp_path / "ledger.jsonl"),
        head_sha_fetcher=lambda r, n: f"sha{n}",
        merger=lambda r, n, s: (merges.append(n) or {"merge_sha": f"m{n}"}),
        held_prs=held or set(),
        debt_store=DE.DebtLedgerStore(tmp_path / "debt.jsonl"),
    )
    return {r["pr_number"]: r for r in out["results"]}, merges


def test_green_ci_mergeable_pr_without_audit_merges_and_keeps_debt(tmp_path):
    by, merges = _sweep(tmp_path, [_pr(7)])
    assert by[7]["status"] == "merged"
    assert merges == [7]
    assert len(by[7]["debt_recorded"]) >= 1
    assert any("independent_audit_missing" in str(d.get("finding")) for d in by[7]["debt_recorded"])


def test_previously_debt_recorded_head_is_reevaluated_and_merged(tmp_path):
    store = GBP.GateBDecisionStore(tmp_path / "decisions.json")
    store.put("COPUR/SmartDock", 7, "sha7", {"status": "debt_recorded", "reasons": ["independent_audit_missing"]})
    merges: list = []
    out = GBP.run_gate_b_production_sweep(
        prs=[_pr(7)], paused=False, store=store,
        ledger=GBP.GateBProductionLedger(tmp_path / "ledger.jsonl"),
        head_sha_fetcher=lambda r, n: f"sha{n}",
        merger=lambda r, n, s: (merges.append(n) or {"merge_sha": f"m{n}"}),
        held_prs=set(), debt_store=DE.DebtLedgerStore(tmp_path / "debt.jsonl"),
    )
    assert out["results"][0]["status"] == "merged" and merges == [7]


def test_failed_pending_conflicting_security_and_held_prs_do_not_merge(tmp_path):
    prs = [
        _pr(1, ci_status="failed"),
        _pr(2, ci_status="pending"),
        _pr(3, mergeable=False),
        _pr(4, security_blockers=[{"code": "secrets_detected", "severity": "BLOCKER", "security": True}]),
        _pr(5),
    ]
    by, merges = _sweep(tmp_path, prs, held={"COPUR/SmartDock#5"})
    assert merges == []
    assert by[1]["status"] == "debt_recorded" and "ci_failed" in by[1]["reasons"]
    assert by[2]["status"] == "debt_recorded" and "ci_pending" in by[2]["reasons"]
    assert by[3]["status"] == "not_mergeable_skipped"
    assert by[4]["status"] == "security_blocked"
    assert by[5]["status"] == "held"
