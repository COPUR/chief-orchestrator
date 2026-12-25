"""Provider-agnostic automated architect review producer for Gate B (PLT-174 / UC-PLT-68).

Reviews a PR diff against golden principles (RULE-*, BLOCKER/CRITICAL/STANDARD) and
BIAN/Spring transaction rules, enforcing separation of duties from the authoring chief
and posting verdicts through the GitHub App (COMMENT event for App-authored PRs).
"""

from __future__ import annotations

import pathlib
import re
from typing import Any, Callable

_VERDICT_RE = re.compile(r"VERDICT:\s*\**\s*(APPROVE|REQUEST_CHANGES)\b", re.I)
_FINDING_RE = re.compile(r"\[(BLOCKER|CRITICAL|STANDARD)\]\[(RULE-[A-Z0-9]+-[0-9]+)\][^\n]*")
_HEAD_APPROVE_RE = re.compile(
    r"\[(cicd-devsecops|business|data|application|technology)[-\w]*\]\**\s*\**\s*VERDICT:\s*\**\s*APPROVE\b",
    re.I,
)
_HEAD_CHANGES_RE = re.compile(
    r"\[(cicd-devsecops|business|data|application|technology)[-\w]*\]\**\s*\**\s*VERDICT:\s*\**\s*REQUEST_CHANGES\b",
    re.I,
)


def _existing_verdict_on_head(reviews: list[dict[str, Any]], head_sha: str) -> str | None:
    """Return existing architect verdict on exact head_sha ('APPROVE' | 'REQUEST_CHANGES') or None."""
    for rev in reversed(reviews):
        commit = str(rev.get("commit") or rev.get("commit_id") or "")
        if commit != head_sha:
            continue
        body = str(rev.get("body") or "")
        if _HEAD_APPROVE_RE.search(body):
            return "APPROVE"
        if _HEAD_CHANGES_RE.search(body):
            return "REQUEST_CHANGES"
    return None


def _build_review_prompt(repo: str, pr: int, head_sha: str, diff: str, golden_summary: str) -> str:
    return (
        f"Role: architect_reviewer. Review {repo} PR #{pr} at head {head_sha[:7]}.\n"
        "Check against Golden Principles (RULE-* codes, BLOCKER / CRITICAL / STANDARD severity) "
        "and BIAN / Spring @Transactional rules (no sync REST/gRPC inside open transactions, "
        "READ_COMMITTED + optimistic/pessimistic locking, REQUIRES_NEW audit, Outbox + Saga).\n"
        f"{golden_summary}\n"
        "Reply with 'VERDICT: APPROVE' or 'VERDICT: REQUEST_CHANGES' and list any findings as "
        "'[SEVERITY][RULE-ID] message'.\n\n"
        f"DIFF:\n{diff}"
    )


def _load_golden_principles_summary(gate_b_cfg: dict[str, Any]) -> tuple[bool, str]:
    gp_dir = gate_b_cfg.get("golden_principles_dir")
    if not gp_dir:
        return True, "Golden Principles: RULE-GOV-03, RULE-DB-01, RULE-DB-03, RULE-SEC-01, RULE-GATE-01..04."
    p = pathlib.Path(str(gp_dir))
    if not p.is_dir():
        return False, ""
    return True, f"Golden Principles loaded from configured policy bundle ({p.name})."


def run_architect_review(
    repo: str,
    pr: int,
    head_sha: str,
    diff: str,
    config: dict[str, Any],
    model_runner: Callable[[dict[str, Any], str], str],
    github: Any,
    author_run: dict[str, Any],
) -> dict[str, Any]:
    """Execute automated architect review for Gate B; posts via GitHub App (COMMENT event)."""
    gate_b = config.get("gate_b") or {}
    roles = gate_b.get("roles") or {}
    reviewer_cfg = dict(roles.get("architect_reviewer") or {})
    if not reviewer_cfg.get("provider") or not reviewer_cfg.get("model"):
        return {"gate_ok": False, "verdict": "REQUEST_CHANGES", "reason": "missing_reviewer_role_config"}

    # Separation of duties: reviewer (provider, model) MUST differ from authoring chief run
    if (reviewer_cfg.get("provider"), reviewer_cfg.get("model")) == (
        author_run.get("provider"),
        author_run.get("model"),
    ):
        return {
            "gate_ok": False,
            "verdict": "REQUEST_CHANGES",
            "reason": "separation_of_duties_violation",
        }

    # Idempotency on exact head SHA (older heads do not count)
    existing = _existing_verdict_on_head(github.list_reviews(repo, pr), head_sha)
    if existing == "APPROVE":
        return {"gate_ok": True, "verdict": "APPROVE", "reused": True, "head_sha": head_sha}
    if existing == "REQUEST_CHANGES":
        return {"gate_ok": False, "verdict": "REQUEST_CHANGES", "reused": True, "head_sha": head_sha}

    # Golden principles availability check (fail closed if configured path is missing)
    gp_ok, gp_summary = _load_golden_principles_summary(gate_b)
    if not gp_ok:
        return {
            "gate_ok": False,
            "verdict": "REQUEST_CHANGES",
            "reason": "golden_principles_unavailable",
        }

    prompt = _build_review_prompt(repo, pr, head_sha, diff, gp_summary)
    raw_reply = str(model_runner(reviewer_cfg, prompt) or "")

    verdict_match = _VERDICT_RE.search(raw_reply)
    findings = [m.group(0) for m in _FINDING_RE.finditer(raw_reply)]
    has_blocker = any(f.startswith("[BLOCKER]") for f in findings)

    if verdict_match is None:
        return {
            "gate_ok": False,
            "verdict": "REQUEST_CHANGES",
            "reason": "unparsable_model_reply",
            "findings": findings,
        }

    verdict = verdict_match.group(1).upper()
    if has_blocker:
        verdict = "REQUEST_CHANGES"

    gate_ok = verdict == "APPROVE" and not has_blocker
    role_tag = str(gate_b.get("architect_role_tag") or "technology-architect")
    lines = [f"[{role_tag}] VERDICT: {verdict} on head {head_sha[:7]}"]
    if findings:
        lines.extend(f"- {f}" for f in findings)
    else:
        lines.append("No findings.")
    body = "\n".join(lines) + "\n"

    # Post via GitHub App using COMMENT event (GitHub refuses APPROVE/REQUEST_CHANGES from PR author App)
    github.post_review(repo, pr, head_sha, "COMMENT", body)
    return {
        "gate_ok": gate_ok,
        "verdict": verdict,
        "head_sha": head_sha,
        "findings": findings,
    }
