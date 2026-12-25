"""The live merge gates (Ali, 9 Dec 2026 15:31 Dubai). A DEN pull request is merged only when ALL of these are true:
CI green; coverage strictly above 85 % with no exclusions (no coverage-config gaming, no added ignore pragmas); the
cumulative regression manifest passes with no test deleted, skipped, weakened or missing; an architect approval exists
on the current head (evaluate_approvals only counts reviews on the exact head SHA). TDD, security and policy programs
must be clean as well. Pure functions: also used inside workflow code (deterministic)."""
from __future__ import annotations

THRESHOLD = 85.0
MANIFEST_CODES = frozenset({"inherited_missing", "inherited_weakened", "manifest_removed", "test_removed", "new_skip",
                            "suite_shrink", "count_drop", "suite_missing",
                            "deleted_test_file", "deleted_test_method", "new_skip_marker", "weakened_assertion",
                            "self_approved_exception_rejected", "writable_exception_source"})
COV_INTEGRITY_CODES = frozenset({"coverage_gaming", "lowered_coverage_threshold", "added_coverage_exclusion"})
ORDER = ("ci_green", "coverage_gt_85_no_exclusions", "cumulative_manifest_pass", "architect_approval_on_head", "tdd", "security", "policy")


def merge_gates(ci: dict, ap: dict, tdd: dict, sec: dict, pol: dict, threshold: float = THRESHOLD,
                test_integrity: dict | None = None) -> dict:
    m = tdd.get("metrics") or {}
    codes = {v.get("code") for v in tdd.get("violations") or []}
    cov = m.get("coverage_lines")
    cov_ok = cov is not None and float(cov) > threshold and not (codes & COV_INTEGRITY_CODES) and int(m.get("ignore_pragmas_added") or 0) == 0
    manifest_ok = not (codes & MANIFEST_CODES) and int(m.get("inherited_missing") or 0) == 0
    out = {"ci_green": bool(ci.get("ok")), "coverage_gt_85_no_exclusions": bool(cov_ok), "cumulative_manifest_pass": bool(manifest_ok),
           "architect_approval_on_head": bool(ap.get("ok")), "tdd": bool(tdd.get("ok")), "security": bool(sec.get("ok")),
           "policy": bool(pol.get("ok"))}
    if test_integrity is not None:
        out["test_integrity"] = bool(test_integrity.get("ok"))
    return out


def blocking(gates: dict) -> list:
    return [k for k in ORDER if k in gates and not gates[k]] + sorted(k for k, v in gates.items() if k not in ORDER and not v)
