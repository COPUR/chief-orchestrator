"""The live merge gates (Ali, 9 Dec 2026 15:31 Dubai). A DEN pull request is merged only when ALL of these are true:
CI green; coverage strictly above 85 % with no exclusions (no coverage-config gaming, no added ignore pragmas); the
cumulative regression manifest passes with no test deleted, skipped, weakened or missing; an architect approval exists
on the current head (evaluate_approvals only counts reviews on the exact head SHA). TDD, security and policy programs
must be clean as well. Pure functions: also used inside workflow code (deterministic)."""
from __future__ import annotations

THRESHOLD = 85.0
MANIFEST_CODES = frozenset({"inherited_missing", "inherited_weakened", "manifest_removed", "test_removed", "new_skip",
                            "suite_shrink", "count_drop", "suite_missing"})
ORDER = ("ci_green", "coverage_gt_85_no_exclusions", "cumulative_manifest_pass", "architect_approval_on_head", "tdd", "security", "policy")


def merge_gates(ci: dict, ap: dict, tdd: dict, sec: dict, pol: dict, threshold: float = THRESHOLD, *, dependency_adoption_ok: bool = True) -> dict:
    m = tdd.get("metrics") or {}
    codes = {v.get("code") for v in tdd.get("violations") or []}
    cov = m.get("coverage_lines")
    cov_ok = cov is not None and float(cov) > threshold and "coverage_gaming" not in codes and int(m.get("ignore_pragmas_added") or 0) == 0
    manifest_ok = not (codes & MANIFEST_CODES) and int(m.get("inherited_missing") or 0) == 0
    out = {"ci_green": bool(ci.get("ok")), "coverage_gt_85_no_exclusions": bool(cov_ok), "cumulative_manifest_pass": bool(manifest_ok),
           "architect_approval_on_head": bool(ap.get("ok")), "tdd": bool(tdd.get("ok")), "security": bool(sec.get("ok")),
           "policy": bool(pol.get("ok"))}
    if not dependency_adoption_ok:
        out["dependency_adoption_gate"] = False
    return out


def gate_b_automerge_gates(ci: dict, tdd: dict, sec: dict, pol: dict, *, mergeable: bool = True, threshold: float = THRESHOLD) -> dict:
    """Autonomous Gate B evaluation (UC-PLT-59): >= 85% bundle AND per-module coverage, no human/Telegram approval wait."""
    m = tdd.get("metrics") or {}
    codes = {v.get("code") for v in tdd.get("violations") or []}
    bundle_cov = m.get("coverage_lines")
    min_mod_cov = m.get("min_module_coverage")
    cov_ok = (
        bundle_cov is not None
        and float(bundle_cov) >= threshold
        and min_mod_cov is not None
        and float(min_mod_cov) >= threshold
        and "coverage_gaming" not in codes
        and int(m.get("ignore_pragmas_added") or 0) == 0
    )
    manifest_ok = not (codes & MANIFEST_CODES) and int(m.get("inherited_missing") or 0) == 0
    return {
        "ci_green": bool(ci.get("ok")),
        "coverage_ge_85_bundle_and_modules": bool(cov_ok),
        "cumulative_manifest_pass": bool(manifest_ok),
        "mergeable": bool(mergeable),
        "tdd": bool(tdd.get("ok")),
        "security": bool(sec.get("ok")),
        "policy": bool(pol.get("ok")),
    }


def blocking(gates: dict) -> list:
    return [k for k in ORDER if k in gates and not gates[k]] + sorted(k for k, v in gates.items() if k not in ORDER and not v)


def evaluate_repo_coverage_gate(
    *,
    card_key: str,
    bundle_pct: float,
    module_pcts: dict[str, float],
    added_exclusions: int = 0,
    ratchet: dict | None = None,
) -> dict:
    """Evaluate per-repo coverage floor and optional time-boxed baseline ratchet."""
    from .intake.github_handoff import evaluate_coverage_with_ratchet

    return evaluate_coverage_with_ratchet(
        card_key=card_key,
        bundle_pct=bundle_pct,
        module_pcts=module_pcts,
        added_exclusions=added_exclusions,
        ratchet=ratchet,
    )
