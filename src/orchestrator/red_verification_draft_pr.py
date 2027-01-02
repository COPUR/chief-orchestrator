"""Red verification opens a draft PR and a visible failure comment (PLT-210 / UC-PLT-94 / PLT-FS-45 / PLT-F139).

Ensures failed, timed-out, or missing required verification checks are never silent:
- Opens a draft PR when verification is red and the branch has commits ahead of base;
- Converts a ready PR to draft when re-verification turns red;
- Records a no-commit notice and still posts the failure comment on the Kaneo card when no branch commit exists;
- Upserts exactly one secret-masked failure comment on the PR and one on the Kaneo card via deterministic marker;
- Never converts a draft PR back to ready on push alone; converts back to ready only after the full normal
  verification gate passes green, marking the failure comments resolved in place;
- Runs deterministically in Temporal (`RedVerificationDraftPrWorkflow`) with zero model calls and
  hash-chained tamper-evident audit logging.
"""

from __future__ import annotations

import dataclasses
import datetime
import hashlib
import json
import pathlib
import re
from typing import Any, Mapping

from temporalio import activity, workflow
from temporalio.common import RetryPolicy

REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
CARD_KEY_RE = re.compile(r"^[A-Z][A-Z0-9-]{1,31}$")
EMAIL_LEAK_RE = re.compile(r"[A-Za-z0-9._%+-]+@(?:gmail|yahoo|hotmail|outlook)\.[A-Za-z]{2,}", re.I)
VALID_TRIGGERS = frozenset({"verification_gate", "push"})
GENESIS_HASH = "0" * 64

REDACT_PATTERNS = (
    re.compile(r"(?:postgres(?:ql)?|mysql|redis|amqps?|mongodb(?:\+srv)?)://[^\s\"'<>]+", re.I),
    re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{10,}\b"),
    re.compile(r"\bgithub_pat_[A-Za-z0-9_]{10,}\b"),
    re.compile(r"\bsk-[A-Za-z0-9]{16,}\b"),
    re.compile(r"(?i)\b(bearer\s+)[A-Za-z0-9._~+/=-]{8,}"),
    re.compile(r"(?i)\b(?:token|api_key|apikey|password|passwd|secret)\s*=\s*[^\s,;\"']+"),
    re.compile(r"\b(?:10\.\d{1,3}\.\d{1,3}\.\d{1,3}|192\.168\.\d{1,3}\.\d{1,3}|172\.(?:1[6-9]|2\d|3[01])\.\d{1,3}\.\d{1,3})(?::\d+)?\b"),
)


def _canonical_json(obj: Any) -> str:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=True)


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def mask_secrets_and_internals(text: str) -> str:
    """Mask tokens, credentials, database URIs, and internal RFC1918 addresses."""
    masked = text
    for pat in REDACT_PATTERNS:
        masked = pat.sub("[REDACTED]", masked)
    return masked


@dataclasses.dataclass(frozen=True)
class RedVerificationPolicy:
    enabled: bool
    card_id: str
    base_branch: str
    required_checks: tuple[str, ...]
    comment_marker_prefix: str
    workflow_id_pattern: str

    @classmethod
    def from_env(cls, env_cfg: Mapping[str, Any]) -> "RedVerificationPolicy":
        return cls(
            enabled=bool(env_cfg["enabled"]),
            card_id=str(env_cfg["card_id"]),
            base_branch=str(env_cfg["base_branch"]),
            required_checks=tuple(str(c) for c in env_cfg["required_checks"]),
            comment_marker_prefix=str(env_cfg["comment_marker_prefix"]),
            workflow_id_pattern=str(env_cfg["workflow_id_pattern"]),
        )


@dataclasses.dataclass(frozen=True)
class CheckResult:
    name: str
    status: str  # "passed" | "failed" | "timed_out" | "missing"
    summary: str = ""

    def to_dict(self) -> dict[str, Any]:
        return dataclasses.asdict(self)

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> "CheckResult":
        return cls(
            name=str(raw["name"]),
            status=str(raw["status"]),
            summary=str(raw.get("summary", "")),
        )


@dataclasses.dataclass(frozen=True)
class VerificationOutcome:
    card_key: str
    repository: str
    branch: str
    base_branch: str
    run_id: str
    commit_sha: str | None
    commits_ahead: int
    timestamp: str
    trigger: str  # "verification_gate" | "push"
    checks: tuple[CheckResult, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "card_key": self.card_key,
            "repository": self.repository,
            "branch": self.branch,
            "base_branch": self.base_branch,
            "run_id": self.run_id,
            "commit_sha": self.commit_sha,
            "commits_ahead": self.commits_ahead,
            "timestamp": self.timestamp,
            "trigger": self.trigger,
            "checks": [c.to_dict() for c in self.checks],
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> "VerificationOutcome":
        return cls(
            card_key=str(raw["card_key"]),
            repository=str(raw["repository"]),
            branch=str(raw["branch"]),
            base_branch=str(raw["base_branch"]),
            run_id=str(raw["run_id"]),
            commit_sha=None if raw.get("commit_sha") is None else str(raw["commit_sha"]),
            commits_ahead=int(raw["commits_ahead"]),
            timestamp=str(raw["timestamp"]),
            trigger=str(raw["trigger"]),
            checks=tuple(CheckResult.from_dict(c) for c in raw.get("checks", ())),
        )


@dataclasses.dataclass(frozen=True)
class RedVerificationActionResult:
    ok: bool
    card_key: str
    is_red: bool
    pr_number: int | None
    pr_action: str
    failing_checks: tuple[str, ...]
    violations: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return dataclasses.asdict(self)


class InMemoryGitHubPrAdapter:
    """Fake GitHub PR adapter for deterministic local & Temporal time-skipping tests."""

    def __init__(self) -> None:
        self.prs: dict[int, dict[str, Any]] = {}
        self._next_pr = 100
        self._next_comment = 1

    def seed_pr(
        self,
        *,
        pr_number: int,
        repository: str,
        branch: str,
        base_branch: str,
        draft: bool,
        comments: list[dict[str, str]] | None = None,
    ) -> None:
        self.prs[pr_number] = {
            "pr_number": pr_number,
            "repository": repository,
            "branch": branch,
            "base_branch": base_branch,
            "draft": bool(draft),
            "comments": list(comments or []),
        }
        if pr_number >= self._next_pr:
            self._next_pr = pr_number + 1

    def find_open_pr(self, repository: str, branch: str) -> dict[str, Any] | None:
        for pr in self.prs.values():
            if pr["repository"] == repository and pr["branch"] == branch:
                return pr
        return None

    def open_draft_pr(
        self,
        *,
        repository: str,
        branch: str,
        base_branch: str,
        title: str,
    ) -> int:
        num = self._next_pr
        self._next_pr += 1
        self.prs[num] = {
            "pr_number": num,
            "repository": repository,
            "branch": branch,
            "base_branch": base_branch,
            "title": title,
            "draft": True,
            "comments": [],
        }
        return num

    def set_draft(self, pr_number: int, draft: bool) -> None:
        self.prs[pr_number]["draft"] = bool(draft)

    def upsert_comment(self, pr_number: int, *, marker: str, body: str) -> str:
        comments = self.prs[pr_number]["comments"]
        for existing in comments:
            if marker in existing["body"]:
                existing["body"] = body
                return existing["id"]
        cid = f"gh-comment-{self._next_comment}"
        self._next_comment += 1
        comments.append({"id": cid, "body": body})
        return cid


class InMemoryKaneoCommentAdapter:
    """Fake Kaneo card comment adapter supporting marker-based in-place upsert."""

    def __init__(self) -> None:
        self.comments: dict[str, list[dict[str, str]]] = {}
        self._next_comment = 1

    def seed_comment(self, *, card_key: str, comment_id: str, body: str) -> None:
        self.comments.setdefault(card_key, []).append({"id": comment_id, "body": body})

    def upsert_comment(self, card_key: str, *, marker: str, body: str) -> str:
        bucket = self.comments.setdefault(card_key, [])
        for existing in bucket:
            if marker in existing["body"]:
                existing["body"] = body
                return existing["id"]
        cid = f"kaneo-comment-{self._next_comment}"
        self._next_comment += 1
        bucket.append({"id": cid, "body": body})
        return cid


class RedVerificationVisibilityEngine:
    """Deterministic engine enforcing draft PR state and secret-safe failure comments."""

    def __init__(
        self,
        *,
        policy: RedVerificationPolicy,
        github: InMemoryGitHubPrAdapter,
        kaneo: InMemoryKaneoCommentAdapter,
        audit_log_path: pathlib.Path,
    ) -> None:
        self.policy = policy
        self._gh = github
        self._kaneo = kaneo
        self._audit_path = pathlib.Path(audit_log_path)

    def _append_audit(self, action: str, details: dict[str, Any]) -> None:
        self._audit_path.parent.mkdir(parents=True, exist_ok=True)
        prev_hash = GENESIS_HASH
        if self._audit_path.is_file():
            lines = [ln for ln in self._audit_path.read_text(encoding="utf-8").splitlines() if ln.strip()]
            if lines:
                prev_hash = json.loads(lines[-1]).get("entry_hash", GENESIS_HASH)
        entry: dict[str, Any] = {
            "action": action,
            "card_id": self.policy.card_id,
            "details": json.loads(mask_secrets_and_internals(_canonical_json(details))),
            "prev_hash": prev_hash,
        }
        entry["entry_hash"] = _sha256_text(_canonical_json(entry))
        with self._audit_path.open("a", encoding="utf-8") as fh:
            fh.write(_canonical_json(entry) + "\n")

    def verify_audit_chain(self) -> list[str]:
        if not self._audit_path.is_file():
            return []
        errors: list[str] = []
        expected_prev = GENESIS_HASH
        for idx, raw in enumerate(self._audit_path.read_text(encoding="utf-8").splitlines(), start=1):
            if not raw.strip():
                continue
            try:
                rec = json.loads(raw)
            except json.JSONDecodeError:
                errors.append(f"AUDIT_JSON_CORRUPT:line={idx}")
                continue
            if rec.get("prev_hash") != expected_prev:
                errors.append(f"AUDIT_PREV_HASH_MISMATCH:line={idx}")
            recorded = rec.pop("entry_hash", "")
            computed = _sha256_text(_canonical_json(rec))
            if recorded != computed:
                errors.append(f"AUDIT_ENTRY_HASH_MISMATCH:line={idx}")
            expected_prev = recorded
        return errors

    def _marker(self, card_key: str) -> str:
        return f"<!-- {self.policy.comment_marker_prefix}:{card_key} -->"

    def _evaluate_failing_checks(self, outcome: VerificationOutcome) -> list[tuple[str, str, str]]:
        seen: dict[str, CheckResult] = {c.name: c for c in outcome.checks}
        failing: list[tuple[str, str, str]] = []
        for check in outcome.checks:
            if check.status != "passed":
                failing.append((check.name, check.status, mask_secrets_and_internals(check.summary)))
        for req in self.policy.required_checks:
            if req not in seen:
                failing.append((req, "missing", "required check did not report"))
        return failing

    def _format_failure_comment(
        self,
        outcome: VerificationOutcome,
        failing: list[tuple[str, str, str]],
        *,
        no_commit: bool,
    ) -> str:
        marker = self._marker(outcome.card_key)
        commit_line = (
            "no commit was produced on branch"
            if no_commit
            else str(outcome.commit_sha)
        )
        lines = [
            marker,
            f"### Red Verification Status — `{outcome.card_key}`",
            f"- **Run ID:** `{outcome.run_id}`",
            f"- **Commit:** `{commit_line}`",
            f"- **Timestamp:** `{outcome.timestamp}`",
            "- **Failing Checks:**",
        ]
        for name, status, summary in failing:
            detail = f" — {summary}" if summary else ""
            lines.append(f"  - `{name}` (`{status}`){detail}")
        return mask_secrets_and_internals("\n".join(lines))

    def _format_resolved_comment(self, outcome: VerificationOutcome) -> str:
        marker = self._marker(outcome.card_key)
        lines = [
            marker,
            f"### Verification Status — `{outcome.card_key}` — RESOLVED",
            f"- **Run ID:** `{outcome.run_id}`",
            f"- **Commit:** `{outcome.commit_sha or 'none'}`",
            f"- **Timestamp:** `{outcome.timestamp}`",
            "- **Result:** All required verification checks passed green through the normal gate.",
        ]
        return mask_secrets_and_internals("\n".join(lines))

    def handle_outcome(self, outcome: VerificationOutcome) -> RedVerificationActionResult:
        if not self.policy.enabled:
            self._append_audit("outcome_refused", {"card_key": outcome.card_key, "reason": "disabled"})
            return RedVerificationActionResult(
                ok=False,
                card_key=outcome.card_key,
                is_red=False,
                pr_number=None,
                pr_action="refused_disabled",
                failing_checks=(),
                violations=("RED_VERIFY_DISABLED_FAIL_CLOSED",),
            )

        violations: list[str] = []
        if not CARD_KEY_RE.match(outcome.card_key):
            violations.append(f"RED_VERIFY_INVALID_CARD_KEY:{outcome.card_key}")
        if not REPO_RE.match(outcome.repository):
            violations.append(f"RED_VERIFY_INVALID_REPO:{outcome.repository}")
        if not outcome.branch.strip():
            violations.append("RED_VERIFY_MISSING_BRANCH")
        if outcome.trigger not in VALID_TRIGGERS:
            violations.append(f"RED_VERIFY_INVALID_TRIGGER:{outcome.trigger}")
        if violations:
            self._append_audit("outcome_refused", {"card_key": outcome.card_key, "violations": violations})
            return RedVerificationActionResult(
                ok=False,
                card_key=outcome.card_key,
                is_red=False,
                pr_number=None,
                pr_action="refused_invalid",
                failing_checks=(),
                violations=tuple(violations),
            )

        existing_pr = self._gh.find_open_pr(outcome.repository, outcome.branch)
        marker = self._marker(outcome.card_key)

        # Requirement 6: Push alone never converts a draft PR back to ready
        if outcome.trigger == "push":
            if existing_pr is not None and existing_pr["draft"]:
                self._append_audit(
                    "kept_draft_on_push",
                    {"card_key": outcome.card_key, "pr_number": existing_pr["pr_number"], "run_id": outcome.run_id},
                )
                return RedVerificationActionResult(
                    ok=True,
                    card_key=outcome.card_key,
                    is_red=False,
                    pr_number=existing_pr["pr_number"],
                    pr_action="kept_draft_on_push",
                    failing_checks=(),
                )
            return RedVerificationActionResult(
                ok=True,
                card_key=outcome.card_key,
                is_red=False,
                pr_number=existing_pr["pr_number"] if existing_pr else None,
                pr_action="noop_on_push",
                failing_checks=(),
            )

        failing = self._evaluate_failing_checks(outcome)
        if failing:
            failing_names = tuple(name for name, _, _ in failing)
            no_commit = outcome.commits_ahead <= 0 or not outcome.commit_sha
            body = self._format_failure_comment(outcome, failing, no_commit=no_commit)

            pr_number: int | None = None
            if existing_pr is not None:
                pr_number = int(existing_pr["pr_number"])
                if not existing_pr["draft"]:
                    self._gh.set_draft(pr_number, True)
                    pr_action = "converted_to_draft"
                else:
                    pr_action = "kept_draft"
                self._gh.upsert_comment(pr_number, marker=marker, body=body)
            elif not no_commit:
                pr_number = self._gh.open_draft_pr(
                    repository=outcome.repository,
                    branch=outcome.branch,
                    base_branch=outcome.base_branch or self.policy.base_branch,
                    title=f"draft({outcome.card_key.lower()}): verification red on {outcome.branch}",
                )
                pr_action = "opened_draft"
                self._gh.upsert_comment(pr_number, marker=marker, body=body)
            else:
                pr_action = "no_commit_no_pr"

            self._kaneo.upsert_comment(outcome.card_key, marker=marker, body=body)
            self._append_audit(
                "red_verification_published",
                {
                    "card_key": outcome.card_key,
                    "run_id": outcome.run_id,
                    "pr_number": pr_number,
                    "pr_action": pr_action,
                    "failing_checks": list(failing_names),
                },
            )
            return RedVerificationActionResult(
                ok=True,
                card_key=outcome.card_key,
                is_red=True,
                pr_number=pr_number,
                pr_action=pr_action,
                failing_checks=failing_names,
            )

        # Normal verification gate passed green
        resolved_body = self._format_resolved_comment(outcome)
        pr_number = None
        pr_action = "green_noop"
        if existing_pr is not None:
            pr_number = int(existing_pr["pr_number"])
            if existing_pr["draft"]:
                self._gh.set_draft(pr_number, False)
                pr_action = "converted_to_ready"
            self._gh.upsert_comment(pr_number, marker=marker, body=resolved_body)
        if outcome.card_key in self._kaneo.comments:
            self._kaneo.upsert_comment(outcome.card_key, marker=marker, body=resolved_body)

        self._append_audit(
            "green_verification_published",
            {
                "card_key": outcome.card_key,
                "run_id": outcome.run_id,
                "pr_number": pr_number,
                "pr_action": pr_action,
            },
        )
        return RedVerificationActionResult(
            ok=True,
            card_key=outcome.card_key,
            is_red=False,
            pr_number=pr_number,
            pr_action=pr_action,
            failing_checks=(),
        )


class RedVerificationActivities:
    """Temporal activities wrapping GitHub PR and Kaneo comment updates."""

    def __init__(self, engine: RedVerificationVisibilityEngine) -> None:
        self._engine = engine

    @activity.defn(name="publish_red_verification_status")
    async def publish_red_verification_status(self, payload: dict[str, Any]) -> dict[str, Any]:
        outcome = VerificationOutcome.from_dict(payload)
        return self._engine.handle_outcome(outcome).to_dict()


@workflow.defn(name="RedVerificationDraftPrWorkflow")
class RedVerificationDraftPrWorkflow:
    """Deterministic Temporal workflow publishing draft PR state and failure comments."""

    @workflow.run
    async def run(self, payload: dict[str, Any]) -> dict[str, Any]:
        retry_policy = RetryPolicy(
            initial_interval=datetime.timedelta(seconds=1),
            backoff_coefficient=2.0,
            maximum_interval=datetime.timedelta(seconds=30),
            maximum_attempts=3,
        )
        return await workflow.execute_activity(
            "publish_red_verification_status",
            payload,
            start_to_close_timeout=datetime.timedelta(seconds=30),
            retry_policy=retry_policy,
        )


REQUIRED_DOSSIER_MARKERS = (
    "PLT-210",
    "UC-PLT-94",
    "PLT-FS-45",
    "PLT-F139",
    "RedVerificationDraftPrWorkflow",
    "chief-red-verification",
    "opened_draft",
    "converted_to_draft",
    "kept_draft_on_push",
    "converted_to_ready",
    "[REDACTED]",
    "CHIEF_RED_VERIFY_REQUIRED_CHECKS",
)


def validate_red_verification_markdown(markdown_text: str) -> list[str]:
    """Validate canonical PLT-210 adoption dossier completeness and strict anonymity."""
    errors: list[str] = []
    for marker in REQUIRED_DOSSIER_MARKERS:
        if marker not in markdown_text:
            errors.append(f"missing required dossier marker: {marker}")
    if EMAIL_LEAK_RE.search(markdown_text):
        errors.append("strict anonymity violation: personal email detected")
    if "/Users/" in markdown_text or "/home/" in markdown_text:
        errors.append("strict anonymity violation: host path detected")
    for pat in REDACT_PATTERNS[:4]:
        if pat.search(markdown_text):
            errors.append("secret leak violation: token-like pattern detected")
    return errors
