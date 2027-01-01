@PLT-78 @EL-2.9 @UC-PLT-BACKLOG @PLT-FS-BACKLOG @PLT-F-78 @UC-PLT-45 @PLT-FS-10 @PLT-F60 @kaneo-backlog
Feature: Consumer-impact check across 329 integration edges, 12-product wave rollout plan, and 100% migration parity gate before legacy retirement (EL-2.9)
  As the program manager, data architect, and CI/CD DevSecOps owner
  I want registry CI to resolve every consumes[] target to an active non-deprecated interface, report every impacted downstream consumer in a producer breaking-change PR across all 329 integration edges, enforce a 12-product wave rollout plan with owners and exit criteria (never a single bulk push), provide a pure-Go one-time migration blueprint for the 771 APIs / 329 integrations / 23 MCP servers into per-repo manifest PRs, and require a 100% parity report (old local snapshot vs new registry) before legacy retirement (with zero live push before owner approval)
  So that no breaking producer change blindsides downstream consumers, fleet onboarding is staged safely by product wave, and the legacy Mac snapshot is retired only after 100% verified parity.

  @happy @consumer-impact @wave-plan @parity
  Scenario: Producer breaking change reports exact impacted consumers across 329 edges, 12-product wave plan validates owners and exit criteria, and 100% parity report authorizes retirement readiness
    Given the single config loader provides "asp_consumer_impact_env" for "PLT-78" with target baseline 771 APIs, 329 integrations, 23 MCP servers, 12 governed products, max 4 products per wave, owner push approval defaulting to false, and workflow pattern "/plt/asp-contract-ci-gate/api-souq-plus-registry/mvp-1/consumer-impact-rollout/v01/check-consumer-impact"
    And an active non-deprecated catalog with 329 consumes[] integration edges
    When "analyze_consumer_impact" evaluates a breaking change on a producer contract, "build_twelve_product_wave_plan" generates and validates the 4-wave rollout plan across all 12 products, and "evaluate_migration_parity" compares the 771 APIs / 329 integrations / 23 MCP servers baseline against the new registry
    Then "analyze_consumer_impact" passes active-target resolution and renders a PR markdown comment listing every impacted downstream consumer service, repository, owner squad, and transport
    And "validate_wave_rollout_plan" confirms all 12 products are assigned across multi-wave stages with owners and exit criteria (never a bulk push)
    And "evaluate_migration_parity" reports 100.0% parity across APIs, integrations, and MCP servers with retirement_ready=true

  @negative @fail-closed
  Scenario: Deprecated or missing consumes[] target, single-wave bulk rollout, missing product owner or exit criteria, sub-100% migration parity, unapproved live push, or disabled policy fails closed
    Given the PLT-78 consumer-impact and wave rollout policy is active with owner push approval defaulting to false
    When "analyze_consumer_impact" encounters a consumes[] edge pointing to a deprecated, retired, or missing interface, "validate_wave_rollout_plan" receives a single-wave bulk push or missing product/owner/exit criteria, "evaluate_migration_parity" detects even 1 missing API, integration edge, or MCP server, or a disabled policy / unapproved live push is invoked
    Then validation fails closed with explicit violation codes and blocks legacy retirement

  @idempotency @byte-identical
  Scenario: Re-running consumer-impact analysis, wave plan generation, and parity reporting produces byte-identical PR comments and reports
    Given identical 329-edge lineage inputs and migration snapshots presented in reversed order
    When "analyze_consumer_impact", "build_twelve_product_wave_plan", and "evaluate_migration_parity" execute twice
    Then both runs yield identical verdicts, impacted consumer lists, wave plans, and parity markdown reports

  @go-blueprint @documentation @anonymity
  Scenario: Pure-Go one-time migration blueprint passes go test while canonical PLT-78 dossier passes completeness and strict anonymity checks
    Given "render_go_migration_tool_source()" generates the pure-Go 1.27 (ADR-0021 zero-Python) per-repo manifest wave migration tool and "docs/adoption/plt-78-asp-consumer-impact-wave-rollout.md" documents the EL-2.9 specification
    When the generated Go package runs "go test" in an isolated temporary directory and "validate_asp_consumer_impact_markdown" checks required acceptance sections, workflow ID, and personal-identity hygiene
    Then "go test" passes and markdown validation reports zero missing sections and zero personal identity leaks
