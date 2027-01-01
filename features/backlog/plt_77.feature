@PLT-77 @EL-2.8 @UC-PLT-BACKLOG @PLT-FS-BACKLOG @PLT-F-77 @UC-PLT-48 @PLT-FS-10 @PLT-F59 @kaneo-backlog
Feature: Deterministic static API-first Scalar portal (OpenAPI 3.1, AsyncAPI, MCP index, lineage view, latest alias, breaking changelog, and strict public vs internal isolation) (EL-2.8)
  As the platform and API portal owner
  I want CI to deterministically build a static API-first Scalar portal (OpenAPI 3.1; Backstage later only if needed, fed by the same catalog) from catalog/index.json, catalog/lineage.json, and contract blobs — rendering OpenAPI 3.1 reference pages, AsyncAPI pages, an MCP tool/resource index, a consumes[] lineage view, machine-readable /catalog.json and /specs/<product>/<service>/..., a default 'latest' alias (highest stable version from main) with queryable historical versions and oasdiff breaking-change changelogs, zero runtime DB or GitHub token, OIDC-authenticated host for internal specs, and strictly exposure:public sanitized artifacts in the public bundle (gated behind owner push approval)
  So that consumers develop against the latest stable contract by default while pinning older versions when needed, zero internal specs ever leak into the public portal bundle, every internal link and asset passes smoke verification, and builds stay deterministic under 5 minutes.

  @happy @scalar-portal @latest-alias @public-isolation
  Scenario: Building internal and public Scalar portal bundles renders all pilot interfaces, exposes default latest alias and oasdiff changelogs, passes link/asset smoke checks, and strips internal specs from the public bundle
    Given the single config loader provides "asp_scalar_portal_env" for "PLT-77" with pinned Scalar version "1.28.12", max build SLA 300 seconds, OIDC-authenticated internal host required, owner push approval defaulting to false, and workflow pattern "/plt/asp-scalar-portal/api-souq-plus-registry/mvp-1/static-openapi31-portal/v01/build-scalar-portal"
    And a pilot catalog with a "public" OpenAPI 3.1 contract (versions "1.0.0", "2.0.0" with oasdiff breaking changelog, and "2.1.0-rc.1" pre-release), a "partner" AsyncAPI contract, an "internal" MCP server contract with tools/resources, and consumes[] lineage edges
    When "build_scalar_portal_bundle" builds the "internal" bundle and the "public" bundle and "verify_portal_smoke_and_isolation" validates both output directories
    Then the internal bundle renders OpenAPI 3.1 Scalar reference pages, AsyncAPI pages, the MCP tool/resource index, the lineage view, /catalog.json, and /specs/<product>/<service>/... with default entry point "latest" resolving to "2.0.0" (showing its oasdiff breaking changelog) while "1.0.0" and "2.1.0-rc.1" remain queryable
    And the public bundle contains ONLY exposure:public sanitized artifacts with zero internal or partner specs anywhere in /catalog.json, /specs/**, or HTML pages
    And "verify_portal_smoke_and_isolation" reports zero broken links or assets and zero runtime DB or GitHub token references

  @negative @fail-closed
  Scenario: Leaked internal spec in public bundle, broken link or asset, embedded GitHub token, missing OIDC host for internal bundle, unapproved live publish, or disabled policy fails closed
    Given the PLT-77 Scalar portal policy is active with owner push approval defaulting to false
    When "build_scalar_portal_bundle" or "verify_portal_smoke_and_isolation" encounters a disabled policy, an unknown audience, an internal bundle deployed without OIDC host authentication, a live publish attempt before owner approval, an internal spec leaked into the public bundle, a broken HTML link/spec asset, or an embedded GitHub token or DB connection string
    Then validation fails closed with explicit violation codes and writes zero partial portal files on build failure

  @idempotency @byte-identical
  Scenario: Rebuilding the Scalar portal twice across reversed catalog service order yields byte-identical static site bundles
    Given identical pilot catalog and lineage inputs presented in reversed service order
    When "build_scalar_portal_bundle" runs twice for both "public" and "internal" audiences
    Then every generated HTML, JSON, and spec file is byte-identical across runs

  @ci-workflow @documentation @anonymity
  Scenario: SHA-pinned Scalar portal CI workflow enforces SBOM, gitleaks, and Trivy with zero runtime DB/token while canonical PLT-77 dossier passes completeness and strict anonymity checks
    Given "render_scalar_portal_ci_workflow_yaml(policy)" generates the SHA-pinned CI workflow and "docs/adoption/plt-77-asp-static-scalar-portal.md" documents the EL-2.8 specification
    When the workflow YAML and "validate_asp_portal_markdown" check pinned Scalar tooling, SBOM/gitleaks/Trivy gates, workflow ID "/plt/asp-scalar-portal/api-souq-plus-registry/mvp-1/static-openapi31-portal/v01/build-scalar-portal", and personal-identity hygiene
    Then validation succeeds with zero missing sections and zero personal identity leaks
