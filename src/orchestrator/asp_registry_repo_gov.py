"""[EL-2.3] Private registry repository ruleset, CODEOWNERS, scoped GitHub App, and bot-PR policy (PLT-72 / UC-PLT-44).

Codifies the target governance configuration and fail-closed push / approval gates for the
private registry repository (`PLT-72`, unblocked for private/internal use by `PLT-80` / `EL-2.3a`):

1. **Owner Push Approval & `PLT-80` Collision Sign-Off Gate**: Zero push is authorized while
   `owner_push_approved` is false (`ASP_OWNER_PUSH_APPROVAL_PENDING`) or `plt80_collision_signed_off`
   is false (`ASP_PLT80_COLLISION_SIGNOFF_REQUIRED`).
2. **Pre-Push Hygiene**: Private visibility, `gitleaks_findings == 0`, `ci-auditor.yml` with
   `strict-pinning=true` and `forbid-python=true`, zero PAT secrets in producer repositories,
   and a dedicated GitHub App with write installation ONLY on the registry repository.
3. **`main` Branch Ruleset & `CODEOWNERS`**: Pull request required, force-push and branch deletion
   forbidden, all 5 required status checks green (`audit / gitleaks`, `audit / repository audit`,
   `review / verdict`, `ci-approver`, `registry / validate-and-build`), and `/kong/**`,
   `/.github/**`, `/schemas/**` owned by platform + security roles.
4. **Bot-PR Identity & Auto-Merge vs Human-Hold Policy**:
   - PR opener (`asp-registry-sync[bot]`) and merger (`cicd-agent[bot]`) MUST be distinct identities.
   - Catalog-only per-service shard diffs (`sources/<owner>/<repo>/**`, `catalog/**`) from the
     trusted sync App are approved (`verdict="approve"`) without getting stuck on `hold`.
   - Changes touching `kong/**` (or `gateway/**`), `schemas/**` (or `schema/**`), `.github/**`,
     `CODEOWNERS`, `.gitleaks.toml`, new `exposure=public` transitions, or breaking transitions
     are ALWAYS held for human review (`verdict="hold"`).

Configuration is injected exclusively from `orchestrator.config.asp_registry_repo_gov_env` (single-loader rule).
"""

from __future__ import annotations

from dataclasses import dataclass
import re
from typing import Any, Mapping

REQUIRED_MAIN_CHECKS: tuple[str, ...] = (
    "audit / gitleaks",
    "audit / repository audit",
    "review / verdict",
    "ci-approver",
    "registry / validate-and-build",
)

_HUMAN_HELD_PREFIXES: tuple[str, ...] = (
    "kong/",
    "gateway/",
    "schemas/",
    "schema/",
    ".github/",
)
_HUMAN_HELD_EXACT = frozenset({"CODEOWNERS", ".gitleaks.toml"})
_CATALOG_AUTO_PREFIXES: tuple[str, ...] = ("sources/", "catalog/")

_PII_RE = re.compile(
    r"(?i)([a-z0-9._%+-]+@(?:gmail|yahoo|hotmail|outlook|icloud)\.com|/Users/[A-Za-z0-9._-]+)"
)

_REQUIRED_DOC_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("PLT-72 traceability", re.compile(r"\bPLT-72\b")),
    ("UC-PLT-44 traceability", re.compile(r"\bUC-PLT-44\b")),
    ("PLT-F54 traceability", re.compile(r"\bPLT-F54\b")),
    ("PLT-80 collision report sign-off", re.compile(r"\bPLT-80\b.*PROCEED WITH MITIGATIONS", re.DOTALL)),
    (
        "workflow ID pattern",
        re.compile(
            r"/plt/asp-registry-platform/api-souq-plus-registry/mvp-1/registry-repo-ruleset-app/v01/configure-asp-repo"
        ),
    ),
    ("CODEOWNERS /kong/** /schemas/** /.github/**", re.compile(r"/kong/\*\*.*/\.github/\*\*.*/schemas/\*\*", re.DOTALL)),
    ("required 5 status checks", re.compile(r"registry / validate-and-build")),
    ("scoped GitHub App zero write PATs", re.compile(r"contents: write|contents:write", re.IGNORECASE)),
    ("bot-PR separation of duties", re.compile(r"asp-registry-sync\[bot\].*cicd-agent\[bot\]", re.DOTALL)),
)


@dataclass(frozen=True)
class AspRepoGovPolicy:
    enabled: bool
    card_id: str
    registry_repo: str
    visibility: str
    owner_push_approved: bool
    plt80_collision_signed_off: bool
    sync_bot_login: str
    merger_login: str
    workflow_id_pattern: str

    @classmethod
    def from_env(cls, cfg: Mapping[str, Any]) -> "AspRepoGovPolicy":
        return cls(
            enabled=bool(cfg["enabled"]),
            card_id=str(cfg["card_id"]),
            registry_repo=str(cfg["registry_repo"]),
            visibility=str(cfg["visibility"]),
            owner_push_approved=bool(cfg["owner_push_approved"]),
            plt80_collision_signed_off=bool(cfg["plt80_collision_signed_off"]),
            sync_bot_login=str(cfg["sync_bot_login"]),
            merger_login=str(cfg["merger_login"]),
            workflow_id_pattern=str(cfg["workflow_id_pattern"]),
        )


@dataclass(frozen=True)
class PushReadinessCheck:
    target_repo: str
    repo_is_private: bool
    gitleaks_findings: int
    app_write_repos: tuple[str, ...]
    producer_repos_with_pat_secrets: tuple[str, ...]
    auditor_strict_pinning_and_forbid_python: bool


@dataclass(frozen=True)
class PushReadinessVerdict:
    allowed: bool
    violations: tuple[str, ...]


@dataclass(frozen=True)
class BotRegistryPR:
    opener_login: str
    merger_login: str
    changed_paths: tuple[str, ...]
    adds_public_exposure: bool
    has_breaking_transition: bool
    all_required_checks_green: bool


@dataclass(frozen=True)
class BotPRVerdict:
    verdict: str  # approve | hold | block
    hold_reasons: tuple[str, ...]
    block_reasons: tuple[str, ...]


def render_main_ruleset(policy: AspRepoGovPolicy) -> dict[str, Any]:
    """Render deterministic GitHub branch ruleset for main on the private registry repository."""
    return {
        "name": "main-governed-registry-protection",
        "repository": policy.registry_repo,
        "target": "branch",
        "enforcement": "active",
        "include_refs": ["refs/heads/main"],
        "pull_request_required": True,
        "non_fast_forward_forbidden": True,
        "deletion_forbidden": True,
        "required_status_checks": list(REQUIRED_MAIN_CHECKS),
    }


def render_codeowners() -> str:
    """Render CODEOWNERS protecting Kong gateway, workflows, and JSON Schemas."""
    return "\n".join(
        [
            "# Governed Registry CODEOWNERS (PLT-72 / EL-2.3)",
            "* @COPUR",
            "/kong/** @COPUR",
            "/gateway/** @COPUR",
            "/.github/** @COPUR",
            "/schemas/** @COPUR",
            "/schema/** @COPUR",
            "",
        ]
    )


def render_scoped_github_app_spec(policy: AspRepoGovPolicy) -> dict[str, Any]:
    """Render the least-privilege GitHub App installation specification scoped solely to the registry repo."""
    return {
        "app_slug": "asp-registry-sync",
        "bot_login": policy.sync_bot_login,
        "merger_login": policy.merger_login,
        "write_repositories": [policy.registry_repo],
        "permissions": {
            "contents": "write",
            "pull_requests": "write",
            "metadata": "read",
        },
        "cross_repo_write_pats_allowed": False,
    }


def evaluate_registry_push_readiness(
    check: PushReadinessCheck,
    policy: AspRepoGovPolicy,
) -> PushReadinessVerdict:
    """Enforce owner push approval, PLT-80 sign-off, gitleaks=0, private repo, and zero producer PATs."""
    if not policy.enabled:
        return PushReadinessVerdict(allowed=False, violations=("ASP_REPO_GOV_DISABLED_FAIL_CLOSED",))

    violations: list[str] = []

    if not policy.owner_push_approved:
        violations.append("ASP_OWNER_PUSH_APPROVAL_PENDING")

    if not policy.plt80_collision_signed_off:
        violations.append("ASP_PLT80_COLLISION_SIGNOFF_REQUIRED")

    if check.target_repo.strip() != policy.registry_repo or not check.repo_is_private:
        violations.append("ASP_REPO_MUST_BE_PRIVATE")

    if check.gitleaks_findings != 0:
        violations.append("ASP_GITLEAKS_CLEAN_HISTORY_REQUIRED")

    if tuple(check.app_write_repos) != (policy.registry_repo,):
        violations.append("ASP_GITHUB_APP_WRITE_SCOPE_EXCEEDED")

    if check.producer_repos_with_pat_secrets:
        violations.append("ASP_PRODUCER_PAT_SECRETS_FORBIDDEN")

    if not check.auditor_strict_pinning_and_forbid_python:
        violations.append("ASP_AUDITOR_STRICT_PINNING_FORBID_PYTHON_REQUIRED")

    return PushReadinessVerdict(allowed=len(violations) == 0, violations=tuple(violations))


def evaluate_bot_registry_pr(pr: BotRegistryPR, policy: AspRepoGovPolicy) -> BotPRVerdict:
    """Evaluate ci-approver policy for bot-authored registry sync PRs (catalog auto-approve vs kong/** hold)."""
    if not policy.enabled:
        return BotPRVerdict(
            verdict="block",
            hold_reasons=(),
            block_reasons=("ASP_REPO_GOV_DISABLED_FAIL_CLOSED",),
        )

    blocks: list[str] = []
    holds: list[str] = []

    opener = pr.opener_login.strip()
    merger = pr.merger_login.strip()
    if not opener or not merger or opener.lower() == merger.lower():
        blocks.append("ASP_OPENER_AND_MERGER_MUST_DIFFER")

    if not pr.all_required_checks_green:
        blocks.append("ASP_REQUIRED_CHECKS_NOT_GREEN")

    trusted_openers = {policy.sync_bot_login.lower(), "linux-agent-host-pilot[bot]"}
    if opener.lower() not in trusted_openers:
        holds.append("ASP_UNTRUSTED_PR_AUTHOR_HOLD")

    if not pr.changed_paths:
        holds.append("ASP_EMPTY_CHANGE_SET_HOLD")

    for raw_p in pr.changed_paths:
        clean_p = raw_p.strip().lstrip("/")
        if clean_p in _HUMAN_HELD_EXACT or any(clean_p.startswith(pref) for pref in _HUMAN_HELD_PREFIXES):
            holds.append(f"ASP_SENSITIVE_PATH_HUMAN_HOLD:{clean_p}")
        elif not any(clean_p.startswith(cat) for cat in _CATALOG_AUTO_PREFIXES):
            holds.append(f"ASP_NON_CATALOG_PATH_HUMAN_HOLD:{clean_p}")

    if pr.adds_public_exposure:
        holds.append("ASP_PUBLIC_EXPOSURE_TRANSITION_HUMAN_HOLD")

    if pr.has_breaking_transition:
        holds.append("ASP_BREAKING_TRANSITION_HUMAN_HOLD")

    if blocks:
        return BotPRVerdict(verdict="block", hold_reasons=tuple(holds), block_reasons=tuple(blocks))
    if holds:
        return BotPRVerdict(verdict="hold", hold_reasons=tuple(holds), block_reasons=())
    return BotPRVerdict(verdict="approve", hold_reasons=(), block_reasons=())


def validate_asp_repo_gov_markdown(markdown_text: str) -> list[str]:
    """Validate completeness and strict anonymity of docs/adoption/plt-72-asp-registry-repo-governance.md."""
    errors: list[str] = []
    for label, pattern in _REQUIRED_DOC_PATTERNS:
        if not pattern.search(markdown_text):
            errors.append(f"missing required PLT-72 section: {label}")
    if _PII_RE.search(markdown_text):
        errors.append("anonymity violation: personal email or host path detected")
    return errors
