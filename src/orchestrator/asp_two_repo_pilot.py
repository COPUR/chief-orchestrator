"""[EL-2.7] Two-repo Api-Souq-Plus pilot verification engine (PLT-76 / UC-PLT-44).

Verifies all 7 EL-2.7 acceptance criteria across exactly two pilot repositories
(`COPUR/EV_PnC_Consent_contracts` + 1 runtime API service, default `COPUR/EV_PNC_payments`)
while strictly blocking bulk rollout to other repositories and enforcing the explicit owner
push gate (`NO push until owner approves`):

1. **Manifest & SHA-Pinned Shared Gate**: Both pilot repos carry a valid manifest and invoke
   `COPUR/EV_PNC_infra-modules/.github/workflows/ci-api-contract-gate.yml@<40-hex-sha>`.
2. **Breaking vs Additive Probe**: A deliberate breaking change fails the gate while an
   additive change passes.
3. **End-to-End Merge-to-Registry & Runtime Kong Route**: Merge to `main` opens an isolated
   per-service registry PR (`sources/<owner>/<repo>/`) producing a valid catalog entry and,
   for the runtime API service, a derived Kong route set held for human review (`kong/**`).
4. **Runtime Route Parity (`0` Undocumented HTTP/MCP Endpoints)**: Compares live/runtime
   HTTP and MCP endpoints against documented contracts and fails closed on any undocumented
   endpoint.
5. **Pilot Timing & False-Positive Rate Report**: Emits a deterministic markdown report with
   sync duration SLA check (`<= 300s`), false-positive rate (`<= max_false_positive_rate_pct`),
   PR links/refs, SHAs, and before/after spec formats.
6. **OpenAPI 3.x + Legacy Swagger 2.0 -> OpenAPI 3.1.0 Conversion & Idempotent Re-Push**:
   Confirms at least one OpenAPI 3.x import and at least one legacy Swagger 2.0 -> OpenAPI 3.1.0
   conversion across the two pilot repos, zero producer PAT secrets, and idempotent re-push (`noop`).
7. **README PoV / Exposed Services / ASP Registration Contract & Release-Tag Badge Sync**:
   Verifies Sections 1–3 drift-free validation and idempotent release-tag badge/version updates,
   while strictly blocking any bulk rollout beyond the 2-repo pilot allowlist.

Configuration is injected exclusively via `orchestrator.config.asp_two_repo_pilot_env` (single-loader rule).
"""

from __future__ import annotations

from dataclasses import dataclass
import re
from typing import Any, Mapping, Sequence

_SHARED_GATE_SHA_RE = re.compile(
    r"^COPUR/EV_PNC_infra-modules/\.github/workflows/ci-api-contract-gate\.yml@[0-9a-f]{40}$"
)
_HEX40_RE = re.compile(r"^[0-9a-f]{40}$")
_PII_RE = re.compile(
    r"(?i)([a-z0-9._%+-]+@(?:gmail|yahoo|hotmail|outlook|icloud)\.com|/Users/[A-Za-z0-9._-]+)"
)

_REQUIRED_DOC_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("PLT-76 traceability", re.compile(r"\bPLT-76\b")),
    ("UC-PLT-44 traceability", re.compile(r"\bUC-PLT-44\b")),
    ("PLT-F58 traceability", re.compile(r"\bPLT-F58\b")),
    (
        "workflow ID pattern",
        re.compile(
            r"/plt/asp-registry-platform/api-souq-plus-registry/mvp-1/two-repo-asp-pilot/v01/verify-asp-pilot"
        ),
    ),
    ("two pilot repos scope", re.compile(r"EV_PnC_Consent_contracts.*EV_PNC_payments", re.DOTALL)),
    ("zero undocumented HTTP/MCP endpoints", re.compile(r"0 undocumented HTTP/MCP|route-parity", re.IGNORECASE)),
    ("Swagger 2.0 and OpenAPI 3.x to 3.1.0", re.compile(r"Swagger 2\.0.*3\.1", re.DOTALL)),
    ("README PoV and release-tag badge", re.compile(r"README.*release tag.*badge|PoV.*badge", re.IGNORECASE | re.DOTALL)),
    ("no bulk push to other repos", re.compile(r"No bulk push|bulk rollout forbidden", re.IGNORECASE)),
    ("owner push hold gate", re.compile(r"NO push|owner_push_approved|owner push approval", re.IGNORECASE)),
)


@dataclass(frozen=True)
class AspTwoRepoPilotPolicy:
    enabled: bool
    card_id: str
    registry_repo: str
    owner_push_approved: bool
    pilot_repos: tuple[str, str]
    max_sync_sla_seconds: int
    max_false_positive_rate_pct: float
    workflow_id_pattern: str

    @classmethod
    def from_env(cls, cfg: Mapping[str, Any]) -> "AspTwoRepoPilotPolicy":
        repos = tuple(cfg["pilot_repos"])
        return cls(
            enabled=bool(cfg["enabled"]),
            card_id=str(cfg["card_id"]),
            registry_repo=str(cfg["registry_repo"]),
            owner_push_approved=bool(cfg["owner_push_approved"]),
            pilot_repos=(str(repos[0]), str(repos[1])),
            max_sync_sla_seconds=int(cfg["max_sync_sla_seconds"]),
            max_false_positive_rate_pct=float(cfg["max_false_positive_rate_pct"]),
            workflow_id_pattern=str(cfg["workflow_id_pattern"]),
        )


@dataclass(frozen=True)
class PilotRepoEvidence:
    repository: str
    role: str  # "contracts" | "runtime-api"
    service_id: str
    manifest_valid: bool
    shared_gate_uses: str
    breaking_change_blocked: bool
    additive_change_passed: bool
    source_spec_format: str  # e.g. "swagger-2.0" | "openapi-3.0.3" | "openapi-3.1.0"
    stored_spec_format: str  # must be "openapi-3.1.0"
    commit_sha: str
    registry_pr_ref: str
    catalog_entry_valid: bool
    kong_route_derived: bool
    kong_route_human_held: bool
    runtime_endpoints: tuple[str, ...]
    documented_endpoints: tuple[str, ...]
    repush_idempotent_noop: bool
    readme_pov_and_sections_valid: bool
    release_tag_badge_idempotent: bool
    producer_has_pat_secret: bool
    sync_duration_seconds: float
    false_positives: int
    total_gate_checks: int


@dataclass(frozen=True)
class RouteParityResult:
    passed: bool
    undocumented_endpoints: tuple[str, ...]


@dataclass(frozen=True)
class PilotVerificationReport:
    passed: bool
    violations: tuple[str, ...]
    undocumented_endpoint_count: int
    max_sync_duration_seconds: float
    false_positive_rate_pct: float
    has_swagger_20_conversion: bool
    has_openapi_3x_import: bool
    markdown_report: str


def verify_route_parity(
    runtime_endpoints: Sequence[str],
    documented_endpoints: Sequence[str],
) -> RouteParityResult:
    """Ensure 0 undocumented HTTP/MCP endpoints exist in a runtime service."""
    doc_set = {e.strip() for e in documented_endpoints if e.strip()}
    undoc = sorted({e.strip() for e in runtime_endpoints if e.strip()} - doc_set)
    return RouteParityResult(passed=len(undoc) == 0, undocumented_endpoints=tuple(undoc))


def verify_two_repo_pilot(
    evidences: Sequence[PilotRepoEvidence],
    policy: AspTwoRepoPilotPolicy,
    *,
    trigger_live_push: bool = False,
) -> PilotVerificationReport:
    """Verify all 7 EL-2.7 two-repo pilot acceptance criteria and emit a deterministic report."""
    if not policy.enabled:
        return PilotVerificationReport(
            passed=False,
            violations=("ASP_PILOT_DISABLED_FAIL_CLOSED",),
            undocumented_endpoint_count=0,
            max_sync_duration_seconds=0.0,
            false_positive_rate_pct=0.0,
            has_swagger_20_conversion=False,
            has_openapi_3x_import=False,
            markdown_report="",
        )

    violations: list[str] = []
    if trigger_live_push and not policy.owner_push_approved:
        violations.append("ASP_OWNER_PUSH_APPROVAL_PENDING")

    ordered = sorted(evidences, key=lambda e: e.repository)
    repo_set = {e.repository for e in ordered}
    allowed_set = set(policy.pilot_repos)
    if len(ordered) != 2 or repo_set != allowed_set:
        violations.append(
            f"ASP_PILOT_BULK_ROLLOUT_FORBIDDEN:expected={sorted(allowed_set)}:got={sorted(repo_set)}"
        )

    total_undoc = 0
    total_fp = 0
    total_checks = 0
    max_sync_s = 0.0
    has_swagger_20 = False
    has_openapi_3x = False
    rows: list[str] = []

    for ev in ordered:
        r = ev.repository
        if not ev.manifest_valid:
            violations.append(f"ASP_PILOT_INVALID_MANIFEST:{r}")
        if not _SHARED_GATE_SHA_RE.fullmatch(ev.shared_gate_uses.strip()):
            violations.append(f"ASP_PILOT_GATE_NOT_SHA_PINNED:{r}")
        if not ev.breaking_change_blocked:
            violations.append(f"ASP_PILOT_BREAKING_GATE_FAILED:{r}")
        if not ev.additive_change_passed:
            violations.append(f"ASP_PILOT_ADDITIVE_GATE_FAILED:{r}")
        if not _HEX40_RE.fullmatch(ev.commit_sha.strip().lower()):
            violations.append(f"ASP_PILOT_INVALID_COMMIT_SHA:{r}")
        if not ev.catalog_entry_valid or not ev.registry_pr_ref.strip():
            violations.append(f"ASP_PILOT_CATALOG_OR_PR_MISSING:{r}")
        if ev.stored_spec_format.strip().lower() != "openapi-3.1.0":
            violations.append(f"ASP_PILOT_SPEC_NOT_OPENAPI_31:{r}:{ev.stored_spec_format}")

        src_fmt = ev.source_spec_format.strip().lower()
        if src_fmt == "swagger-2.0":
            has_swagger_20 = True
        elif src_fmt.startswith("openapi-3."):
            has_openapi_3x = True

        if ev.role == "runtime-api":
            if not ev.kong_route_derived:
                violations.append(f"ASP_PILOT_RUNTIME_KONG_ROUTE_REQUIRED:{r}")
            rp = verify_route_parity(ev.runtime_endpoints, ev.documented_endpoints)
            if not rp.passed:
                total_undoc += len(rp.undocumented_endpoints)
                violations.append(f"ASP_PILOT_UNDOCUMENTED_ENDPOINTS:{r}:{len(rp.undocumented_endpoints)}")

        if not ev.kong_route_human_held:
            violations.append(f"ASP_PILOT_KONG_HUMAN_HOLD_REQUIRED:{r}")
        if not ev.repush_idempotent_noop:
            violations.append(f"ASP_PILOT_REPUSH_NOT_IDEMPOTENT:{r}")
        if not ev.readme_pov_and_sections_valid:
            violations.append(f"ASP_PILOT_README_DRIFT_DETECTED:{r}")
        if not ev.release_tag_badge_idempotent:
            violations.append(f"ASP_PILOT_RELEASE_TAG_BADGE_NOT_IDEMPOTENT:{r}")
        if ev.producer_has_pat_secret:
            violations.append(f"ASP_PILOT_PRODUCER_PAT_FORBIDDEN:{r}")
        if ev.sync_duration_seconds > policy.max_sync_sla_seconds:
            violations.append(f"ASP_PILOT_SYNC_SLA_EXCEEDED:{r}:{ev.sync_duration_seconds}s")

        max_sync_s = max(max_sync_s, float(ev.sync_duration_seconds))
        total_fp += max(0, int(ev.false_positives))
        total_checks += max(0, int(ev.total_gate_checks))

        rows.append(
            f"| `{r}` | `{ev.role}` | `{ev.source_spec_format} -> {ev.stored_spec_format}` "
            f"| `{ev.commit_sha[:12]}` | `{ev.registry_pr_ref}` | `{ev.sync_duration_seconds:.1f}s` |"
        )

    if not has_swagger_20:
        violations.append("ASP_PILOT_MISSING_SWAGGER_20_CONVERSION")
    if not has_openapi_3x:
        violations.append("ASP_PILOT_MISSING_OPENAPI_3X_IMPORT")

    fp_rate_pct = round((total_fp / total_checks) * 100.0, 2) if total_checks > 0 else 0.0
    if fp_rate_pct > policy.max_false_positive_rate_pct:
        violations.append(
            f"ASP_PILOT_FALSE_POSITIVE_RATE_EXCEEDED:{fp_rate_pct}%>{policy.max_false_positive_rate_pct}%"
        )

    sorted_violations = tuple(sorted(set(violations)))
    passed = len(sorted_violations) == 0

    md_lines = [
        f"## Two-Repo Pilot Verification Report (`{policy.card_id}` / `EL-2.7`)",
        f"- Verdict: `{'PASS' if passed else 'FAIL'}`",
        f"- Pilot Scope: `{', '.join(policy.pilot_repos)}` (strictly 2 repos; zero bulk rollout)",
        f"- Max Sync Duration: `{max_sync_s:.1f}s` (SLA `<= {policy.max_sync_sla_seconds}s`)",
        f"- False-Positive Rate: `{fp_rate_pct:.2f}%` (threshold `<= {policy.max_false_positive_rate_pct:.2f}%`)",
        f"- Undocumented Runtime HTTP/MCP Endpoints: `{total_undoc}`",
        "",
        "| Repository | Role | Before -> After Spec | Commit SHA | Registry PR | Sync Timing |",
        "| --- | --- | --- | --- | --- | --- |",
        *rows,
        "",
    ]

    return PilotVerificationReport(
        passed=passed,
        violations=sorted_violations,
        undocumented_endpoint_count=total_undoc,
        max_sync_duration_seconds=max_sync_s,
        false_positive_rate_pct=fp_rate_pct,
        has_swagger_20_conversion=has_swagger_20,
        has_openapi_3x_import=has_openapi_3x,
        markdown_report="\n".join(md_lines),
    )


def validate_asp_pilot_markdown(markdown_text: str) -> list[str]:
    """Validate completeness and strict anonymity of docs/adoption/plt-76-asp-two-repo-pilot.md."""
    errors: list[str] = []
    for label, pattern in _REQUIRED_DOC_PATTERNS:
        if not pattern.search(markdown_text):
            errors.append(f"missing required PLT-76 section: {label}")
    if _PII_RE.search(markdown_text):
        errors.append("anonymity violation: personal email or host path detected")
    return errors
