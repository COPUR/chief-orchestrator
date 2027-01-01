"""[EL-2 EPIC] Api-Souq-Plus governed API, event, and MCP registry orchestration & guardrails (PLT-69 / UC-PLT-44).

Codifies the 4/4 architect consensus and 2026-12-04 product-owner decisions for replacing the
Mac-bound manual registry refresh (`tools/refresh.sh` + LaunchAgent, 12 products / 771 APIs /
329 integrations / 23 MCP servers, Kong `127.0.0.1:8800`) with `COPUR/Api-Souq-Plus`:

1. **11-Card Dependency DAG (`PLT-70`..`PLT-80`)**:
   `1 (PLT-70) + 3a (PLT-80) -> 2 (PLT-71), 3 (PLT-72) -> 4,5,6 (PLT-73,74,75) -> 7 (PLT-76) -> 8,9 (PLT-77,78) -> 10 (PLT-79)`.
2. **Owner Registry Push Gate**: Zero push to private `COPUR/Api-Souq-Plus` while `owner_push_approved` is false.
3. **Per-Service Shards**: Sync PRs write strictly under `sources/<owner>/<repo>/...` (or `kong/...`),
   eliminating monolithic catalog PR contention.
4. **Contract & Diff Toolchain Consensus**: `REST` / `event` / `MCP` interfaces; `public` and `partner`
   interfaces MUST carry a contract spec and authenticated Kong routes; breaking-change diff tools are
   restricted to `oasdiff-v1.41.0` (never archived `optic`), `avro-backward-transitive`,
   `asyncapi-diff`, and `go-mcp-structural-diff`, plus mandatory `consumes[]` lineage checking.
5. **`kong/**` Human-Review Hold & Scoped GitHub App Auth**: Any `kong/**` change sets
   `requires_human_review=True` (never auto-merged), cross-repo write PATs are forbidden
   (`github_app_scoped` only), and wave-1 pilot is capped at `1..2` repositories (no bulk 81-repo rollout).

Configuration is injected exclusively from `orchestrator.config.api_souq_plus_epic_env` (single-loader rule).
"""

from __future__ import annotations

from dataclasses import dataclass
import re
from typing import Any, Collection, Mapping

LEGACY_BASELINE_COUNTS: dict[str, int] = {
    "products": 12,
    "apis": 771,
    "integrations": 329,
    "mcp_servers": 23,
}

# Dependency order decided on 2026-12-04: 1 + 3a -> 2,3 -> 4,5,6 -> 7 -> 8,9 -> 10
EL2_CHILD_CARDS_DAG: dict[str, tuple[str, tuple[str, ...]]] = {
    "PLT-70": ("EL-2.1 ADR + Draft 2020-12 manifest schema", ()),
    "PLT-80": ("EL-2.3a Name / domain / package collision check", ()),
    "PLT-71": ("EL-2.2 Reusable contract + breaking-change workflow in EV_PNC_infra-modules", ("PLT-70",)),
    "PLT-72": ("EL-2.3 Private Api-Souq-Plus registry repo, ruleset, CODEOWNERS, scoped GitHub App", ("PLT-70", "PLT-80")),
    "PLT-73": ("EL-2.4 Deterministic catalog + lineage ingester from per-service shards", ("PLT-71", "PLT-72")),
    "PLT-74": ("EL-2.5 Kong declarative config derivation + fail-closed auth policy gate", ("PLT-71", "PLT-72")),
    "PLT-75": ("EL-2.6 Producer-to-registry sync on merge via scoped GitHub App", ("PLT-71", "PLT-72")),
    "PLT-76": ("EL-2.7 Pilot on 2 repositories (EV_PnC_Consent_contracts + 1 runtime API)", ("PLT-73", "PLT-74", "PLT-75")),
    "PLT-77": ("EL-2.8 Static API-first Scalar portal (OpenAPI 3.1)", ("PLT-76",)),
    "PLT-78": ("EL-2.9 Consumer-impact check (329 integrations) + wave rollout plan", ("PLT-76",)),
    "PLT-79": ("EL-2.10 Runtime drift check + retire tools/refresh.sh and Mac LaunchAgent", ("PLT-77", "PLT-78")),
}

_VALID_INTERFACE_KINDS = frozenset({"REST", "event", "MCP"})
_VALID_EXPOSURES = frozenset({"public", "partner", "internal"})
_ALLOWED_DIFF_TOOLS = frozenset(
    {
        "oasdiff-v1.41.0",
        "avro-backward-transitive",
        "asyncapi-diff",
        "go-mcp-structural-diff",
    }
)
_PII_RE = re.compile(
    r"(?i)([a-z0-9._%+-]+@(?:gmail|yahoo|hotmail|outlook|icloud)\.com|/Users/[A-Za-z0-9._-]+)"
)

_REQUIRED_DOC_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("PLT-69 traceability", re.compile(r"\bPLT-69\b")),
    ("UC-PLT-44 traceability", re.compile(r"\bUC-PLT-44\b")),
    ("PLT-F52 traceability", re.compile(r"\bPLT-F52\b")),
    (
        "workflow ID pattern",
        re.compile(
            r"/plt/asp-registry-platform/api-souq-plus-registry/mvp-1/governed-registry-epic/v01/orchestrate-asp-registry"
        ),
    ),
    ("legacy baseline 12/771/329/23", re.compile(r"771.*329.*23", re.DOTALL)),
    ("Scalar OpenAPI 3.1 decision", re.compile(r"Scalar.*OpenAPI 3\.1", re.DOTALL)),
    ("oasdiff v1.41.0 toolchain", re.compile(r"oasdiff")),
    ("per-service shard layout", re.compile(r"sources/<owner>/<repo>/")),
    ("kong/** human review hold", re.compile(r"kong/\*\*")),
    ("scoped GitHub App no cross-repo PAT", re.compile(r"github_app_scoped|GitHub App", re.IGNORECASE)),
)


@dataclass(frozen=True)
class AspEpicPolicy:
    enabled: bool
    card_id: str
    registry_repo: str
    registry_visibility: str
    portal_engine: str
    owner_push_approved: bool
    max_pilot_repos: int
    workflow_id_pattern: str

    @classmethod
    def from_env(cls, cfg: Mapping[str, Any]) -> "AspEpicPolicy":
        return cls(
            enabled=bool(cfg["enabled"]),
            card_id=str(cfg["card_id"]),
            registry_repo=str(cfg["registry_repo"]),
            registry_visibility=str(cfg["registry_visibility"]),
            portal_engine=str(cfg["portal_engine"]),
            owner_push_approved=bool(cfg["owner_push_approved"]),
            max_pilot_repos=int(cfg["max_pilot_repos"]),
            workflow_id_pattern=str(cfg["workflow_id_pattern"]),
        )


@dataclass(frozen=True)
class ShardSyncProposal:
    producer_repo: str
    changed_paths: tuple[str, ...]
    interface_kind: str
    exposure: str
    has_contract_spec: bool
    breaking_diff_tool: str
    consumes_lineage_checked: bool
    auth_mechanism: str
    kong_route_authenticated: bool
    pilot_repo_count: int


@dataclass(frozen=True)
class ShardSyncVerdict:
    allowed: bool
    requires_human_review: bool
    violations: tuple[str, ...]


def evaluate_child_card_readiness(card_id: str, *, completed_cards: Collection[str]) -> dict[str, Any]:
    """Check whether an EL-2 child card's DAG prerequisites are satisfied."""
    key = card_id.strip().upper()
    if key not in EL2_CHILD_CARDS_DAG:
        return {"card_id": key, "ready": False, "missing_prerequisites": [], "error": f"unknown EL-2 child card: {key}"}

    label, prereqs = EL2_CHILD_CARDS_DAG[key]
    done = {c.strip().upper() for c in completed_cards}
    missing = [p for p in prereqs if p not in done]
    return {
        "card_id": key,
        "label": label,
        "ready": len(missing) == 0,
        "missing_prerequisites": missing,
    }


def evaluate_shard_sync_proposal(prop: ShardSyncProposal, policy: AspEpicPolicy) -> ShardSyncVerdict:
    """Validate a producer-to-registry shard sync proposal against all EL-2 architectural guardrails."""
    if not policy.enabled:
        return ShardSyncVerdict(
            allowed=False,
            requires_human_review=False,
            violations=("ASP_EPIC_DISABLED_FAIL_CLOSED",),
        )

    violations: list[str] = []
    requires_human = False

    if not policy.owner_push_approved:
        violations.append("ASP_REGISTRY_PUSH_NOT_YET_OWNER_APPROVED")

    if prop.auth_mechanism.strip().lower() != "github_app_scoped":
        violations.append("ASP_CROSS_REPO_WRITE_PAT_FORBIDDEN")

    repo = prop.producer_repo.strip()
    expected_shard_prefix = f"sources/{repo}/"
    if not prop.changed_paths or "/" not in repo:
        violations.append("ASP_MONOLITHIC_OR_FOREIGN_SHARD_PATH_FORBIDDEN")
    else:
        for p in prop.changed_paths:
            clean_p = p.strip().lstrip("/")
            if clean_p.startswith("kong/"):
                requires_human = True
            elif not clean_p.startswith(expected_shard_prefix) or ".." in clean_p:
                violations.append("ASP_MONOLITHIC_OR_FOREIGN_SHARD_PATH_FORBIDDEN")

    if prop.interface_kind.strip() not in _VALID_INTERFACE_KINDS:
        violations.append("ASP_INVALID_INTERFACE_KIND")

    exposure = prop.exposure.strip().lower()
    if exposure not in _VALID_EXPOSURES:
        violations.append("ASP_INVALID_EXPOSURE_CLASS")
    elif exposure in ("public", "partner"):
        if not prop.has_contract_spec:
            violations.append("ASP_PUBLIC_OR_PARTNER_CONTRACT_MANDATORY")
        if not prop.kong_route_authenticated:
            violations.append("ASP_UNAUTHENTICATED_PUBLIC_KONG_ROUTE_FORBIDDEN")

    if prop.breaking_diff_tool.strip() not in _ALLOWED_DIFF_TOOLS:
        violations.append("ASP_UNSUPPORTED_OR_ARCHIVED_DIFF_TOOL")

    if not prop.consumes_lineage_checked:
        violations.append("ASP_CONSUMER_LINEAGE_CHECK_REQUIRED")

    if prop.pilot_repo_count < 1 or prop.pilot_repo_count > policy.max_pilot_repos:
        violations.append("ASP_PILOT_REPO_CAP_EXCEEDED")

    dedup = tuple(dict.fromkeys(violations))
    return ShardSyncVerdict(
        allowed=len(dedup) == 0,
        requires_human_review=requires_human,
        violations=dedup,
    )


def validate_asp_epic_markdown(markdown_text: str) -> list[str]:
    """Validate completeness across all 11 EL-2 child cards and strict anonymity of the PLT-69 blueprint."""
    errors: list[str] = []
    for label, pattern in _REQUIRED_DOC_PATTERNS:
        if not pattern.search(markdown_text):
            errors.append(f"missing required PLT-69 EL-2 section: {label}")
    for child_card in EL2_CHILD_CARDS_DAG:
        if child_card not in markdown_text:
            errors.append(f"markdown missing EL-2 child card: {child_card}")
    if _PII_RE.search(markdown_text):
        errors.append("anonymity violation: personal email or host path detected")
    return errors
