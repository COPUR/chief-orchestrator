"""The live merge gates (Ali, 9 Dec 2026 15:31 Dubai). A DEN pull request is merged only when ALL of these are true:
CI green; coverage strictly above 85 % with no exclusions (no coverage-config gaming, no added ignore pragmas); the
cumulative regression manifest passes with no test deleted, skipped, weakened or missing; an architect approval exists
on the current head (evaluate_approvals only counts reviews on the exact head SHA). TDD, security and policy programs
must be clean as well. Pure functions: also used inside workflow code (deterministic).

Family gate (Ali approved 9 Dec 2026 18:41 Dubai): evaluate_verdicts() is the architect rule for EVERY family, with the
family's policy from the single config loader (config.merge_policy): the repository must be enrolled in that family;
only trusted authors count; a strict verdict line ([<role>] VERDICT: <v> head=<sha>) counts in a review or a comment only
when it names the exact head (and a review must also sit on that commit); the older bracket format still counts in a
review on the head; the latest verdict per role wins; sensitive changes need one of the sensitive roles; optionally a
change request blocks and the CI status architect-approval-on-head must be green. The same rule runs as the required
CI check in every family repository, so a merge outside the orchestrator is blocked by the ruleset and flagged by audit."""
from __future__ import annotations
import re

THRESHOLD = 85.0
MANIFEST_CODES = frozenset({"inherited_missing", "inherited_weakened", "manifest_removed", "test_removed", "new_skip",
                            "suite_shrink", "count_drop", "suite_missing"})
ORDER = ("ci_green", "coverage_gt_85_no_exclusions", "cumulative_manifest_pass", "architect_approval_on_head", "tdd", "security", "policy")


def merge_gates(ci: dict, ap: dict, tdd: dict, sec: dict, pol: dict, threshold: float = THRESHOLD) -> dict:
    m = tdd.get("metrics") or {}
    codes = {v.get("code") for v in tdd.get("violations") or []}
    cov = m.get("coverage_lines")
    cov_ok = cov is not None and float(cov) > threshold and "coverage_gaming" not in codes and int(m.get("ignore_pragmas_added") or 0) == 0
    manifest_ok = not (codes & MANIFEST_CODES) and int(m.get("inherited_missing") or 0) == 0
    return {"ci_green": bool(ci.get("ok")), "coverage_gt_85_no_exclusions": bool(cov_ok), "cumulative_manifest_pass": bool(manifest_ok),
            "architect_approval_on_head": bool(ap.get("ok")), "tdd": bool(tdd.get("ok")), "security": bool(sec.get("ok")),
            "policy": bool(pol.get("ok"))}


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


def sensitive_files(files, patterns) -> list:
    rx = [re.compile(p, re.I) for p in patterns]
    return [f for f in files if any(r.search(f) for r in rx)]


def evaluate_verdicts(snap: dict, policy: dict, strict, legacy) -> dict:
    """Pure: the architect gate for one PR snapshot under one family policy. strict/legacy are the verdict parsers."""
    head, trusted = snap["head"], set(policy["trusted_authors"])
    items = [("review", r) for r in snap.get("reviews") or []] + [("comment", c) for c in snap.get("comments") or []]
    items.sort(key=lambda kv: kv[1].get("at") or "")           # stable: same-time items keep their order
    latest, ignored = {}, []
    for kind, it in items:
        role, v, sha = strict(it.get("body"))
        if role is None and kind == "review" and it.get("commit") == head:
            role, v = legacy(it.get("body"))
            sha = head
        if role is None:
            continue
        author = it.get("author")
        why = ("untrusted author" if author is not None and author not in trusted else
               "names another commit" if sha != head else
               "review on another commit" if kind == "review" and it.get("commit") != head else None)
        if why:
            ignored.append({"role": role, "kind": kind, "reason": why})
            continue
        latest[role] = v
    roles = sorted(k for k, v in latest.items() if v == "APPROVE")
    not_approving = sorted(k for k, v in latest.items() if v != "APPROVE")
    bdat = [x for x in policy["bdat_roles"] if x in roles]
    sens = sensitive_files(snap.get("files") or [], policy["sensitive_patterns"])
    checks = {c.get("name"): c.get("conclusion") for c in snap.get("checks") or []}
    parts = {
        "required_roles": all(x in roles for x in policy["required_roles"]),
        "bdat_quorum": len(bdat) >= policy["min_bdat"],
        "sensitive_roles": not sens or any(x in roles for x in policy["sensitive_roles"]),
        "no_change_request": not (policy["block_on_change_request"] and not_approving),
        "ci_status": not policy["require_status"] or checks.get(policy["status_context"]) == "SUCCESS",
        "family_repo": snap.get("repo") is None or snap["repo"] in policy["repos"],
    }
    return {"ok": all(parts.values()), "parts": parts, "family": policy["family"], "approved_roles": roles, "bdat": bdat,
            "not_approving": not_approving, "sensitive_files": sens[:20], "ignored": ignored,
            "failing": [k for k, v in parts.items() if not v]}
