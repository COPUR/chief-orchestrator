"""The live merge gates (Ali, 9 Dec 2026 15:31 Dubai). A DEN pull request is merged only when ALL of these are true:
CI green; coverage strictly above 85 % with no exclusions (no coverage-config gaming, no added ignore pragmas); the
cumulative regression manifest passes with no test deleted, skipped, weakened or missing; an architect approval exists
on the current head (evaluate_approvals only counts reviews on the exact head SHA). TDD, security and policy programs
must be clean as well. Pure functions: also used inside workflow code (deterministic)."""
from __future__ import annotations

THRESHOLD = 85.0
MANIFEST_CODES = frozenset({"inherited_missing", "inherited_weakened", "manifest_removed", "test_removed", "new_skip",
                            "suite_shrink", "count_drop", "suite_missing"})
ORDER = (
    "ci_green",
    "coverage_gt_85_no_exclusions",
    "cumulative_manifest_pass",
    "architect_approval_on_head",
    "tdd",
    "security",
    "policy",
    "independent_verification",
)


def _independent_verification_ok(
    verification: dict | None,
    *,
    ci: dict,
    threshold: float,
    head_sha: str | None,
) -> bool:
    if not isinstance(verification, dict):
        return False
    if verification.get("ok") is not True or verification.get("status") != "GREEN":
        return False
    if verification.get("signature_valid") is not True or verification.get("ci_agreed") is not True:
        return False
    if ci.get("ok") is not True:
        return False
    bcov = verification.get("bundle_coverage_pct")
    mcov = verification.get("min_module_coverage_pct")
    if bcov is None or mcov is None or float(bcov) < threshold or float(mcov) < threshold:
        return False
    if verification.get("blocker_findings") or verification.get("failed_suites") or verification.get("reasons"):
        return False
    if head_sha is not None and verification.get("head_sha") != head_sha:
        return False
    ev = verification.get("evidence")
    if not isinstance(ev, dict):
        return False
    if ev.get("authority") != "independent_container" or ev.get("algorithm") != "hmac-sha256":
        return False
    sig = ev.get("signature")
    if not isinstance(sig, str) or len(sig) != 64:
        return False
    if head_sha is not None and ev.get("head_sha") != head_sha:
        return False
    return True


def merge_gates(
    ci: dict,
    ap: dict,
    tdd: dict,
    sec: dict,
    pol: dict,
    threshold: float = THRESHOLD,
    verification: dict | None = None,
    head_sha: str | None = None,
) -> dict:
    m = tdd.get("metrics") or {}
    codes = {v.get("code") for v in tdd.get("violations") or []}
    cov = m.get("coverage_lines")
    cov_ok = cov is not None and float(cov) > threshold and "coverage_gaming" not in codes and int(m.get("ignore_pragmas_added") or 0) == 0
    manifest_ok = not (codes & MANIFEST_CODES) and int(m.get("inherited_missing") or 0) == 0
    iv_ok = _independent_verification_ok(verification, ci=ci, threshold=threshold, head_sha=head_sha)
    return {
        "ci_green": bool(ci.get("ok")),
        "coverage_gt_85_no_exclusions": bool(cov_ok),
        "cumulative_manifest_pass": bool(manifest_ok),
        "architect_approval_on_head": bool(ap.get("ok")),
        "tdd": bool(tdd.get("ok")),
        "security": bool(sec.get("ok")),
        "policy": bool(pol.get("ok")),
        "independent_verification": bool(iv_ok),
    }


def blocking(gates: dict) -> list:
    return [k for k in ORDER if k in gates and not gates[k]] + sorted(k for k, v in gates.items() if k not in ORDER and not v)
