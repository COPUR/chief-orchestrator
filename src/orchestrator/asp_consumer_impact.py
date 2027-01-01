"""[EL-2.9] Consumer-impact check (329 integrations), 12-product wave rollout plan & 100% migration parity gate (PLT-78 / UC-PLT-45).

Provides deterministic CI checks and migration tooling for fleet onboarding onto the governed
registry after the two-repo pilot (`EL-2.7`), gated behind explicit owner push approval and
never using a single bulk push:

1. **Consumer-Impact Check Across 329 Integration Edges**:
   - Resolves every `consumes[]` edge to an **active, non-deprecated** target interface
     (`ASP_CONSUMES_TARGET_MISSING`, `ASP_CONSUMES_TARGET_DEPRECATED_OR_RETIRED`).
   - When a producer PR introduces a breaking change on `(changed_service_id, changed_contract_id)`,
     identifies every impacted downstream consumer (service, repo, owner squad, transport, versionRange)
     and emits a deterministic PR markdown comment.
2. **12-Product Wave Rollout Plan With Owners & Exit Criteria**:
   - Sequences all 12 governed products across 4 bounded waves (`<= max_products_per_wave`, never a
     bulk single-wave push), with explicit squad/role owners and concrete exit criteria per product.
3. **100% Migration Parity Report (`771` APIs / `329` Integrations / `23` MCP Servers)**:
   - Compares the legacy local snapshot against the governed registry and sets `retirement_ready=True`
     ONLY when parity equals `100.0%` across APIs, integrations, and MCP servers.
4. **Pure-Go 1.27 One-Time Migration Tool Blueprint (`ADR-0021` Zero-Python)**:
   - `render_go_migration_tool_source()` generates a `go test`-verified Go 1.27 package that slices
     legacy APIs, integrations, and MCP servers into per-repo manifest PR plans by wave.

Configuration is injected exclusively via `orchestrator.config.asp_consumer_impact_env` (single-loader rule).
"""

from __future__ import annotations

from dataclasses import dataclass
import re
from typing import Any, Mapping, Sequence

GOVERNED_PRODUCTS: tuple[str, ...] = (
    "Consent",
    "Payments",
    "Invoicing",
    "Loyalty",
    "Navigation",
    "Roaming",
    "Telemetry",
    "Hub",
    "Security",
    "Products",
    "Platform",
    "Orchestrator",
)

_PII_RE = re.compile(
    r"(?i)([a-z0-9._%+-]+@(?:gmail|yahoo|hotmail|outlook|icloud)\.com|/Users/[A-Za-z0-9._-]+)"
)

_REQUIRED_DOC_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("PLT-78 traceability", re.compile(r"\bPLT-78\b")),
    ("UC-PLT-45 traceability", re.compile(r"\bUC-PLT-45\b")),
    ("PLT-F60 traceability", re.compile(r"\bPLT-F60\b")),
    (
        "workflow ID pattern",
        re.compile(
            r"/plt/asp-contract-ci-gate/api-souq-plus-registry/mvp-1/consumer-impact-rollout/v01/check-consumer-impact"
        ),
    ),
    ("329 integrations consumer impact", re.compile(r"329.*consumes\[\]|consumes\[\].*329", re.DOTALL)),
    ("12 products wave rollout", re.compile(r"12.*product.*wave|wave.*12.*product", re.IGNORECASE | re.DOTALL)),
    ("771 APIs / 329 integrations / 23 MCP parity 100%", re.compile(r"771.*329.*23.*100%", re.DOTALL)),
    ("never one bulk push", re.compile(r"never.*bulk push|no bulk push", re.IGNORECASE)),
    ("owner push hold gate", re.compile(r"NO push|owner_push_approved|owner push approval", re.IGNORECASE)),
)


@dataclass(frozen=True)
class AspConsumerImpactPolicy:
    enabled: bool
    card_id: str
    registry_repo: str
    owner_push_approved: bool
    baseline_api_count: int
    baseline_integration_count: int
    baseline_mcp_count: int
    max_products_per_wave: int
    workflow_id_pattern: str

    @classmethod
    def from_env(cls, cfg: Mapping[str, Any]) -> "AspConsumerImpactPolicy":
        return cls(
            enabled=bool(cfg["enabled"]),
            card_id=str(cfg["card_id"]),
            registry_repo=str(cfg["registry_repo"]),
            owner_push_approved=bool(cfg["owner_push_approved"]),
            baseline_api_count=int(cfg["baseline_api_count"]),
            baseline_integration_count=int(cfg["baseline_integration_count"]),
            baseline_mcp_count=int(cfg["baseline_mcp_count"]),
            max_products_per_wave=int(cfg["max_products_per_wave"]),
            workflow_id_pattern=str(cfg["workflow_id_pattern"]),
        )


@dataclass(frozen=True)
class ProductWaveTarget:
    product: str
    owner_role: str
    exit_criteria: tuple[str, ...]


@dataclass(frozen=True)
class RolloutWave:
    wave_number: int
    name: str
    products: tuple[ProductWaveTarget, ...]


@dataclass(frozen=True)
class RegistrySnapshotCounts:
    apis: set[str]
    integrations: set[str]
    mcp_servers: set[str]


@dataclass(frozen=True)
class ConsumerImpactResult:
    ok: bool
    violations: tuple[str, ...]
    total_edges_checked: int
    impacted_consumers: tuple[dict[str, str], ...]
    pr_comment_markdown: str


@dataclass(frozen=True)
class MigrationParityReport:
    retirement_ready: bool
    violations: tuple[str, ...]
    api_parity_pct: float
    integration_parity_pct: float
    mcp_parity_pct: float
    markdown_report: str


def analyze_consumer_impact(
    *,
    interfaces: Mapping[tuple[str, str], Mapping[str, Any]],
    edges: Sequence[Mapping[str, Any]],
    changed_service_id: str,
    changed_contract_id: str,
    is_breaking_change: bool,
    policy: AspConsumerImpactPolicy,
    trigger_live_push: bool = False,
) -> ConsumerImpactResult:
    """Resolve every consumes[] edge to an active non-deprecated target and compute breaking-change impact."""
    if not policy.enabled:
        return ConsumerImpactResult(
            ok=False,
            violations=("ASP_IMPACT_DISABLED_FAIL_CLOSED",),
            total_edges_checked=0,
            impacted_consumers=(),
            pr_comment_markdown="",
        )

    violations: list[str] = []
    if trigger_live_push and not policy.owner_push_approved:
        violations.append("ASP_OWNER_PUSH_APPROVAL_PENDING")

    impacted: list[dict[str, str]] = []
    for edge in edges:
        c_svc = str(edge.get("consumerServiceId") or "").strip()
        c_repo = str(edge.get("consumerRepository") or "").strip()
        c_squad = str(edge.get("consumerOwnerSquad") or "").strip()
        t_svc = str(edge.get("targetServiceId") or "").strip()
        t_cid = str(edge.get("targetContractId") or "").strip()
        transport = str(edge.get("transport") or "https").strip()
        v_range = str(edge.get("versionRange") or "").strip()

        target_meta = interfaces.get((t_svc, t_cid))
        if target_meta is None:
            violations.append(f"ASP_CONSUMES_TARGET_MISSING:{c_svc}->{t_svc}/{t_cid}")
            continue
        lifecycle = str(target_meta.get("lifecycle") or "").strip().lower()
        if lifecycle != "active":
            violations.append(f"ASP_CONSUMES_TARGET_DEPRECATED_OR_RETIRED:{c_svc}->{t_svc}/{t_cid}:{lifecycle}")
            continue

        if is_breaking_change and t_svc == changed_service_id and t_cid == changed_contract_id:
            impacted.append(
                {
                    "consumerOwnerSquad": c_squad,
                    "consumerRepository": c_repo,
                    "consumerServiceId": c_svc,
                    "transport": transport,
                    "versionRange": v_range,
                }
            )

    impacted.sort(key=lambda item: (item["consumerServiceId"], item["transport"], item["versionRange"]))

    rows = [
        f"| `{i['consumerServiceId']}` | `{i['consumerRepository']}` | `{i['consumerOwnerSquad']}` | `{i['transport']}` | `{i['versionRange']}` |"
        for i in impacted
    ]
    md = "\n".join(
        [
            f"### Breaking Change Consumer Impact (`{changed_service_id}` / `{changed_contract_id}`)",
            f"- Breaking change detected: `{is_breaking_change}` | Total `consumes[]` edges checked: `{len(edges)}`",
            f"- Impacted downstream consumers: `{len(impacted)}`",
            "",
            "| Consumer Service | Consumer Repository | Owner Squad | Transport | Version Range |",
            "| --- | --- | --- | --- | --- |",
            *rows,
            "",
        ]
    )

    sorted_v = tuple(sorted(set(violations)))
    return ConsumerImpactResult(
        ok=len(sorted_v) == 0,
        violations=sorted_v,
        total_edges_checked=len(edges),
        impacted_consumers=tuple(impacted),
        pr_comment_markdown=md,
    )


def build_twelve_product_wave_plan(policy: AspConsumerImpactPolicy) -> tuple[RolloutWave, ...]:
    """Build the canonical 4-wave rollout plan covering all 12 governed products with owners and exit criteria."""
    _ = policy
    wave_defs = (
        (
            1,
            "Wave 1 — Pilot & Core Identity/Consent",
            (
                ("Consent", "consent-agent", ("2-repo pilot green", "0 undocumented endpoints", "README Sections 2-3 drift=0")),
                ("Payments", "payments-agent", ("Kong auth/rate-limit gate green", "OpenAPI 3.1 + breaking diff active")),
                ("Platform", "platform-agent", ("registry ingester clean git diff", "scoped GitHub App active")),
            ),
        ),
        (
            2,
            "Wave 2 — Commercial & Roaming Backbone",
            (
                ("Invoicing", "invoicing-agent", ("per-repo manifest PR merged", "consumes[] edges active")),
                ("Roaming", "roaming-agent", ("partner mTLS Kong routes human-approved", "OCPI contracts in OpenAPI 3.1")),
                ("Hub", "hub-agent", ("AsyncAPI/Avro BACKWARD_TRANSITIVE green", "0 dangling consumes[]")),
            ),
        ),
        (
            3,
            "Wave 3 — Mobility, Telemetry & Loyalty",
            (
                ("Telemetry", "telemetry-agent", ("internal-only specs excluded from public Scalar bundle", "route parity=0")),
                ("Navigation", "navigation-agent", ("SHA-pinned shared contract gate active", "idempotent release-tag sync")),
                ("Loyalty", "loyalty-agent", ("per-repo manifest PR merged", "oasdiff changelog verified")),
            ),
        ),
        (
            4,
            "Wave 4 — Security, Products & Orchestrator Retirement Readiness",
            (
                ("Security", "security-agent", ("0 unauthenticated public routes", "gitleaks/Trivy/SBOM green")),
                ("Products", "products-agent", ("all remaining APIs imported", "README ASP badges green")),
                ("Orchestrator", "orchestrator-agent", ("23 MCP servers indexed", "100% parity report signed off")),
            ),
        ),
    )
    return tuple(
        RolloutWave(
            wave_number=w_num,
            name=w_name,
            products=tuple(ProductWaveTarget(product=p, owner_role=owner, exit_criteria=crit) for p, owner, crit in items),
        )
        for w_num, w_name, items in wave_defs
    )


def validate_wave_rollout_plan(waves: Sequence[RolloutWave], policy: AspConsumerImpactPolicy) -> list[str]:
    """Validate that all 12 governed products are covered across bounded waves with owners and exit criteria."""
    errors: list[str] = []
    if len(waves) < 2:
        errors.append("ASP_WAVE_BULK_PUSH_FORBIDDEN:at_least_2_waves_required")

    seen_products: list[str] = []
    for wave in waves:
        if len(wave.products) > policy.max_products_per_wave:
            errors.append(
                f"ASP_WAVE_BULK_PUSH_FORBIDDEN:wave_{wave.wave_number}_has_{len(wave.products)}_max_{policy.max_products_per_wave}"
            )
        for target in wave.products:
            seen_products.append(target.product)
            if not target.owner_role.strip():
                errors.append(f"ASP_WAVE_MISSING_OWNER:{target.product}")
            if not target.exit_criteria:
                errors.append(f"ASP_WAVE_MISSING_EXIT_CRITERIA:{target.product}")

    missing = sorted(set(GOVERNED_PRODUCTS) - set(seen_products))
    if missing:
        errors.append(f"ASP_WAVE_MISSING_PRODUCTS:{','.join(missing)}")
    return errors


def evaluate_migration_parity(
    old_snapshot: RegistrySnapshotCounts,
    new_registry: RegistrySnapshotCounts,
    policy: AspConsumerImpactPolicy,
) -> MigrationParityReport:
    """Compare old local snapshot vs new governed registry; require 100.0% parity before legacy retirement."""
    def _pct(old_set: set[str], new_set: set[str]) -> tuple[float, list[str]]:
        if not old_set:
            return 100.0, []
        missing = sorted(old_set - new_set)
        covered = len(old_set) - len(missing)
        return round((covered / len(old_set)) * 100.0, 2), missing

    api_pct, miss_apis = _pct(old_snapshot.apis, new_registry.apis)
    edge_pct, miss_edges = _pct(old_snapshot.integrations, new_registry.integrations)
    mcp_pct, miss_mcps = _pct(old_snapshot.mcp_servers, new_registry.mcp_servers)

    violations: list[str] = []
    if miss_apis:
        violations.append(f"ASP_PARITY_BELOW_100_PCT:apis_missing={len(miss_apis)}")
    if miss_edges:
        violations.append(f"ASP_PARITY_BELOW_100_PCT:integrations_missing={len(miss_edges)}")
    if miss_mcps:
        violations.append(f"ASP_PARITY_BELOW_100_PCT:mcp_servers_missing={len(miss_mcps)}")

    ready = len(violations) == 0
    md = "\n".join(
        [
            f"## Legacy Snapshot vs Governed Registry Parity Report (`{policy.card_id}` / `EL-2.9`)",
            f"- Retirement Ready: `{ready}` (requires `100.00%` across APIs, integrations, and MCP servers)",
            f"- APIs Parity: `{api_pct:.2f}%` ({len(old_snapshot.apis) - len(miss_apis)}/{len(old_snapshot.apis)})",
            f"- Integrations Parity: `{edge_pct:.2f}%` ({len(old_snapshot.integrations) - len(miss_edges)}/{len(old_snapshot.integrations)})",
            f"- MCP Servers Parity: `{mcp_pct:.2f}%` ({len(old_snapshot.mcp_servers) - len(miss_mcps)}/{len(old_snapshot.mcp_servers)})",
            "",
        ]
    )
    return MigrationParityReport(
        retirement_ready=ready,
        violations=tuple(violations),
        api_parity_pct=api_pct,
        integration_parity_pct=edge_pct,
        mcp_parity_pct=mcp_pct,
        markdown_report=md,
    )


def render_go_migration_tool_source() -> dict[str, str]:
    """Render pure-Go 1.27 (ADR-0021 zero-Python) one-time wave migration planner for 771 APIs / 329 edges / 23 MCPs."""
    go_mod = "module github.com/COPUR/asp-migrator\n\ngo 1.27\n"
    migrator_go = """package migrator

import (
\t"errors"
\t"fmt"
\t"sort"
)

type LegacyAsset struct {
\tProduct    string
\tRepository string
\tKind       string // api | integration | mcp
\tID         string
}

type RepoManifestPRPlan struct {
\tWave       int
\tProduct    string
\tRepository string
\tAssetIDs   []string
}

func PlanWaveManifestPRs(assets []LegacyAsset, productWave map[string]int, maxProductsPerWave int) ([]RepoManifestPRPlan, error) {
\tif len(assets) == 0 {
\t\treturn nil, errors.New("empty legacy snapshot")
\t}
\twaveProducts := make(map[int]map[string]bool)
\trepoAssets := make(map[string]*RepoManifestPRPlan)

\tfor _, a := range assets {
\t\tw, ok := productWave[a.Product]
\t\tif !ok || w < 1 {
\t\t\treturn nil, fmt.Errorf("product %s missing from wave plan", a.Product)
\t\t}
\t\tif waveProducts[w] == nil {
\t\t\twaveProducts[w] = make(map[string]bool)
\t\t}
\t\twaveProducts[w][a.Product] = true
\t\tif len(waveProducts[w]) > maxProductsPerWave {
\t\t\treturn nil, fmt.Errorf("wave %d exceeds max products per wave (%d): bulk push forbidden", w, maxProductsPerWave)
\t\t}
\t\tplan, exists := repoAssets[a.Repository]
\t\tif !exists {
\t\t\tplan = &RepoManifestPRPlan{Wave: w, Product: a.Product, Repository: a.Repository}
\t\t\trepoAssets[a.Repository] = plan
\t\t}
\t\tplan.AssetIDs = append(plan.AssetIDs, a.Kind+":"+a.ID)
\t}

\tout := make([]RepoManifestPRPlan, 0, len(repoAssets))
\tfor _, p := range repoAssets {
\t\tsort.Strings(p.AssetIDs)
\t\tout = append(out, *p)
\t}
\tsort.Slice(out, func(i, j int) bool {
\t\tif out[i].Wave != out[j].Wave {
\t\t\treturn out[i].Wave < out[j].Wave
\t\t}
\t\treturn out[i].Repository < out[j].Repository
\t})
\treturn out, nil
}
"""
    migrator_test_go = """package migrator

import "testing"

func TestPlanWaveManifestPRsDeterministicAndRejectsBulkPush(t *testing.T) {
\tassets := []LegacyAsset{
\t\t{Product: "Payments", Repository: "COPUR/EV_PNC_payments", Kind: "api", ID: "pay-v1"},
\t\t{Product: "Consent", Repository: "COPUR/EV_PnC_Consent_contracts", Kind: "integration", ID: "edge-1"},
\t\t{Product: "Orchestrator", Repository: "COPUR/chief-orchestrator", Kind: "mcp", ID: "mcp-1"},
\t}
\twaves := map[string]int{"Consent": 1, "Payments": 1, "Orchestrator": 4}
\tplans, err := PlanWaveManifestPRs(assets, waves, 4)
\tif err != nil {
\t\tt.Fatalf("unexpected error: %v", err)
\t}
\tif len(plans) != 3 || plans[0].Wave != 1 || plans[2].Wave != 4 {
\t\tt.Fatalf("unexpected wave ordering: %+v", plans)
\t}

\t// Exceeding maxProductsPerWave must fail closed (no bulk push)!
\tif _, err := PlanWaveManifestPRs(assets, map[string]int{"Consent": 1, "Payments": 1, "Orchestrator": 1}, 2); err == nil {
\t\tt.Fatalf("expected bulk wave error")
\t}
}
"""
    return {
        "go.mod": go_mod,
        "migrator.go": migrator_go,
        "migrator_test.go": migrator_test_go,
    }


def validate_asp_consumer_impact_markdown(markdown_text: str) -> list[str]:
    """Validate completeness and strict anonymity of docs/adoption/plt-78-asp-consumer-impact-wave-rollout.md."""
    errors: list[str] = []
    for label, pattern in _REQUIRED_DOC_PATTERNS:
        if not pattern.search(markdown_text):
            errors.append(f"missing required PLT-78 section: {label}")
    if _PII_RE.search(markdown_text):
        errors.append("anonymity violation: personal email or host path detected")
    return errors
