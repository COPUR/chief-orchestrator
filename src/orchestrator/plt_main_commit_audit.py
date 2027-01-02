"""DEC-governed retro-review and remediation gate for unreviewed main commits across 4 PLT repos (PLT-60 / UC-PLT-42).

Inventories the four 2026-12-02 direct-to-main commits across the PLT squad repositories
(`EV_PNC_docs`, `EV_PNC_infra`, `EV_PNC_infra-modules`, `EV_PNC_simulator`) that entered `main`
without a Pull Request or `cicd-agent` merge (OPS-RULES Rule 5 deviation), and enforces the
human `DEC-41` (`[DEC-PROP] PR'sız main commitleri`) decision gate:

1. While `DEC-41` is `Proposed` (or `Rejected`), any remediation action holds fail-closed with
   `DEC_DECISION_PENDING_HOLD` — squad agents never self-decide between retro-review and revert.
2. Once `product-owner` sets `DEC-41` to `Accepted` with Option A (`retro_review_pr`) or Option B
   (`revert_and_pr`), each of the 4 repositories must execute the chosen option exclusively via a
   card-tagged feature/fix branch, GitHub PR URL, 40-character lowercase hex head SHA, and green CI
   (never pushing directly to `main`/`master`).
3. `RetroReviewLedger` records verified remediation PR dispositions idempotently per `(repository, commit_sha)`.

Configuration is injected exclusively from `orchestrator.config.plt_main_commit_audit_env` (single-loader rule).
"""

from __future__ import annotations

from dataclasses import dataclass
import json
import pathlib
import re
from typing import Any, Mapping

_PROTECTED_BRANCHES = frozenset({"main", "master"})
_PR_URL_RE = re.compile(r"^https://github\.com/[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+/pull/[1-9][0-9]*$")
_HEX40_RE = re.compile(r"^[0-9a-f]{40}$")
_PII_RE = re.compile(
    r"(?i)([a-z0-9._%+-]+@(?:gmail|yahoo|hotmail|outlook|icloud)\.com|/Users/[A-Za-z0-9._-]+)"
)

_REQUIRED_DOC_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("PLT-60 traceability", re.compile(r"\bPLT-60\b")),
    ("UC-PLT-42 traceability", re.compile(r"\bUC-PLT-42\b")),
    ("PLT-F90 traceability", re.compile(r"\bPLT-F90\b")),
    ("DEC-41 human gate", re.compile(r"\bDEC-41\b")),
    (
        "workflow ID pattern",
        re.compile(
            r"/plt/legacy-commit-inventory/repo-ci-guardrails/mvp-1/plt-retro-review-commits/v01/retro-review-main-commits"
        ),
    ),
    ("EV_PNC_docs 40-char SHA", re.compile(r"1529ef3e63291430e318f3dfbf56e9f3656f98d8")),
    ("EV_PNC_infra 40-char SHA", re.compile(r"8d2b54ec4278f1082a0a7d38c7a8ea77d5674043")),
    ("EV_PNC_infra-modules 40-char SHA", re.compile(r"f00e29f8dac1ac64220e071509e8bd3d220c6e66")),
    ("EV_PNC_simulator 40-char SHA", re.compile(r"9c46fb9c0408cb901800b66577b52eab841dc7cb")),
    ("OPS-RULES Rule 5 reference", re.compile(r"Rule 5", re.IGNORECASE)),
)


@dataclass(frozen=True)
class DirectMainCommitEntry:
    repository: str
    commit_sha: str
    committed_at_utc: str
    summary: str
    initial_ci_state: str
    related_pr_note: str


BASELINE_PLT_DIRECT_MAIN_COMMITS: dict[str, DirectMainCommitEntry] = {
    "COPUR/EV_PNC_docs": DirectMainCommitEntry(
        repository="COPUR/EV_PNC_docs",
        commit_sha="1529ef3e63291430e318f3dfbf56e9f3656f98d8",
        committed_at_utc="2026-12-02T03:37:37Z",
        summary="chore(arch): enforce ADR-0021/0022/0023 guardrails and port docs/packaging validators to Go 1.27",
        initial_ci_state="green",
        related_pr_note="PR #14 (077a30b) was CHANGES_REQUESTED and closed/reconciled separately under PLT-57 (PR #104).",
    ),
    "COPUR/EV_PNC_infra": DirectMainCommitEntry(
        repository="COPUR/EV_PNC_infra",
        commit_sha="8d2b54ec4278f1082a0a7d38c7a8ea77d5674043",
        committed_at_utc="2026-12-02T03:39:55Z",
        summary="chore(arch): port platform infra validator to Go 1.27 (ADR-0021 zero-Python)",
        initial_ci_state="green",
        related_pr_note="No associated PR at commit time; subsequent PR #4 pinned Gemini reviewer.",
    ),
    "COPUR/EV_PNC_infra-modules": DirectMainCommitEntry(
        repository="COPUR/EV_PNC_infra-modules",
        commit_sha="f00e29f8dac1ac64220e071509e8bd3d220c6e66",
        committed_at_utc="2026-12-02T03:25:47Z",
        summary="refactor(infra-modules): port governance CLIs to Go 1.27 and enforce zero-Python gate (ADR-0021)",
        initial_ci_state="green",
        related_pr_note="Follow-up PR #12 aligned review.yml pin and Dependabot SHA updates.",
    ),
    "COPUR/EV_PNC_simulator": DirectMainCommitEntry(
        repository="COPUR/EV_PNC_simulator",
        commit_sha="9c46fb9c0408cb901800b66577b52eab841dc7cb",
        committed_at_utc="2026-12-02T04:08:25Z",
        summary="feat(sim): migrate EV_PNC_simulator to Go 1.27 (ADR-0021 Zero-Python)",
        initial_ci_state="test_job_failure",
        related_pr_note="Initial 2026-12-02 check-runs reported 'test' job failure alongside passing audit/gitleaks.",
    ),
}


@dataclass(frozen=True)
class MainCommitAuditPolicy:
    enabled: bool
    card_id: str
    dec_card_id: str
    dec_status: str
    selected_option: str
    workflow_id_pattern: str

    @classmethod
    def from_env(cls, cfg: Mapping[str, Any]) -> "MainCommitAuditPolicy":
        return cls(
            enabled=bool(cfg["enabled"]),
            card_id=str(cfg["card_id"]),
            dec_card_id=str(cfg["dec_card_id"]),
            dec_status=str(cfg["dec_status"]),
            selected_option=str(cfg["selected_option"]),
            workflow_id_pattern=str(cfg["workflow_id_pattern"]),
        )


@dataclass(frozen=True)
class RemediationRequest:
    repository: str
    target_commit_sha: str
    action: str
    branch: str
    pr_url: str
    pr_head_sha: str
    ci_green: bool


@dataclass(frozen=True)
class RemediationVerdict:
    allowed: bool
    violations: tuple[str, ...]


def _has_card_tag(branch: str, card_id: str) -> bool:
    norm_b = branch.strip().lower().replace("_", "-")
    norm_c = card_id.strip().lower().replace("_", "-")
    return bool(norm_c) and norm_c in norm_b


def evaluate_remediation(
    req: RemediationRequest,
    policy: MainCommitAuditPolicy,
    *,
    inventory: Mapping[str, DirectMainCommitEntry] = BASELINE_PLT_DIRECT_MAIN_COMMITS,
) -> RemediationVerdict:
    """Validate a proposed retro-review PR or revert+PR remediation against DEC-41 and OPS-RULES."""
    if not policy.enabled:
        return RemediationVerdict(allowed=False, violations=("FIX_MAIN_PLT_DISABLED_FAIL_CLOSED",))

    violations: list[str] = []

    if policy.dec_status != "Accepted":
        violations.append("DEC_DECISION_PENDING_HOLD")

    entry = inventory.get(req.repository.strip())
    if entry is None:
        violations.append("FIX_MAIN_PLT_UNKNOWN_REPOSITORY")
    elif req.target_commit_sha.strip().lower() != entry.commit_sha.lower():
        violations.append("FIX_MAIN_PLT_COMMIT_SHA_MISMATCH")

    if policy.dec_status == "Accepted" and req.action.strip().lower() != policy.selected_option:
        violations.append("FIX_MAIN_PLT_ACTION_MISMATCH_WITH_DEC")

    branch = req.branch.strip()
    if branch in _PROTECTED_BRANCHES:
        violations.append("RULE_5_NO_DIRECT_MAIN_PUSH")
    elif not _has_card_tag(branch, policy.card_id):
        violations.append("RULE_1_CARD_TAG_MISSING")

    if not (_PR_URL_RE.match(req.pr_url.strip()) and _HEX40_RE.match(req.pr_head_sha.strip())):
        violations.append("RULE_4_PR_AND_40HEX_SHA_MANDATORY")

    if not req.ci_green:
        violations.append("FIX_MAIN_PLT_CI_GREEN_REQUIRED")

    return RemediationVerdict(allowed=len(violations) == 0, violations=tuple(violations))


class RetroReviewLedger:
    """Idempotent JSON ledger recording DEC-41-approved remediation PRs across the 4 PLT repositories."""

    def __init__(
        self,
        path: pathlib.Path,
        *,
        policy: MainCommitAuditPolicy,
        inventory: Mapping[str, DirectMainCommitEntry] = BASELINE_PLT_DIRECT_MAIN_COMMITS,
    ) -> None:
        self._path = pathlib.Path(path)
        self._policy = policy
        self._inventory = dict(inventory)

    def entries(self) -> list[dict[str, Any]]:
        if not self._path.is_file():
            return []
        data = json.loads(self._path.read_text(encoding="utf-8"))
        return list(data.get("entries") or [])

    def record(self, req: RemediationRequest) -> dict[str, Any]:
        verdict = evaluate_remediation(req, self._policy, inventory=self._inventory)
        if not verdict.allowed:
            return {"recorded": False, "duplicate": False, "violations": list(verdict.violations)}

        repo = req.repository.strip()
        sha = req.target_commit_sha.strip().lower()
        current = self.entries()
        for item in current:
            if item.get("repository") == repo and item.get("target_commit_sha") == sha:
                return {"recorded": False, "duplicate": True, "violations": []}

        current.append(
            {
                "card_id": self._policy.card_id,
                "dec_card_id": self._policy.dec_card_id,
                "repository": repo,
                "target_commit_sha": sha,
                "action": req.action.strip().lower(),
                "branch": req.branch.strip(),
                "pr_url": req.pr_url.strip(),
                "pr_head_sha": req.pr_head_sha.strip(),
                "ci_green": True,
            }
        )
        self._path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "card_id": self._policy.card_id,
            "dec_card_id": self._policy.dec_card_id,
            "workflow_id_pattern": self._policy.workflow_id_pattern,
            "entries": current,
        }
        self._path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        return {"recorded": True, "duplicate": False, "violations": []}

    def progress_summary(self) -> dict[str, Any]:
        done_repos = {item["repository"] for item in self.entries()}
        remaining = [r for r in sorted(self._inventory) if r not in done_repos]
        return {
            "completed_count": len(done_repos),
            "total_count": len(self._inventory),
            "remaining_repositories": remaining,
        }


def validate_audit_markdown(markdown_text: str) -> list[str]:
    """Validate completeness and strict anonymity of docs/adoption/plt-60-unreviewed-main-commits-audit.md."""
    errors: list[str] = []
    for label, pattern in _REQUIRED_DOC_PATTERNS:
        if not pattern.search(markdown_text):
            errors.append(f"missing required PLT-60 audit section: {label}")
    if _PII_RE.search(markdown_text):
        errors.append("anonymity violation: personal email or host path detected")
    return errors
