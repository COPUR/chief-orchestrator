@PLT-74 @EL-2.5 @UC-PLT-BACKLOG @PLT-FS-BACKLOG @PLT-F-74 @UC-PLT-47 @PLT-FS-10 @PLT-F56 @kaneo-backlog
Feature: Deterministic Kong decK v1.7x declarative config derivation, fail-closed auth and route policy gate, and kong/** human-review enforcement (EL-2.5)
  As the platform and security owner
  I want per-service public and partner OpenAPI 3.1 contracts derived deterministically into Kong decK declarative configurations (kong/<env>/kong.yaml) with explicit (method, path) routes, zero wildcard pass-through, zero secrets, zero loopback upstreams, fail-closed authentication, rate-limiting, and request-size-limiting policy gates, deck file validate and deck gateway diff CI artifact generation, and mandatory human CODEOWNERS hold on kong/** diffs (with zero push to the private registry repository before owner approval)
  So that zero unauthenticated public or partner routes can ever be generated or merged, removing auth from a public route fails CI closed, blast radius is isolated to per-service route sets, and kong/** diffs can never auto-merge.

  @happy @deck-derivation @policy-gate @human-hold
  Scenario: Deriving kong/<env>/kong.yaml from public and partner service entries produces valid decK config with zero unauthenticated routes, explicit method-path routes, gateway diff report, and mandatory human review hold
    Given the single config loader provides "asp_kong_derivation_env" for "PLT-74" with environments "staging" and "prod", format version "3.0", deck CLI serie "1.7", owner push approval defaulting to false, and workflow pattern "/plt/asp-kong-derivation/api-souq-plus-registry/mvp-1/kong-fail-closed-policy-gate/v01/derive-kong-config"
    And validated service entries include a "public" contract (with "openid-connect", rate-limiting, and request-size-limiting), a "partner" contract (with "mtls-auth", rate-limiting, and request-size-limiting), and an "internal" contract (excluded from external Kong derivation)
    When "derive_kong_deck_config" generates "kong/prod/kong.yaml" and "validate_deck_file" validates the rendered decK YAML
    Then only "public" and "partner" services are emitted as per-service route sets with explicit "(methods, paths)" routes, zero wildcard pass-through paths, zero secrets, zero "127.0.0.1" or "localhost" upstreams, and zero unauthenticated public or partner routes
    And "render_deck_gateway_diff_report" emits a deterministic PR diff artifact summarizing added, modified, and removed per-service route sets and plugins
    And "evaluate_bot_registry_pr" on any PR touching "kong/prod/kong.yaml" returns verdict "hold" so kong/** changes can never be auto-merged

  @negative @fail-closed
  Scenario: Removing auth from a public route, missing rate-limiting or request-size-limiting, wildcard pass-through paths, loopback upstreams, inline secrets, or disabled policy fails closed
    Given a baseline compliant public service manifest entry
    When a manifest change removes or disables the authentication plugin ("oauth2", "jwt", "openid-connect", or "mtls-auth") on a public route, omits rate-limiting or request-size-limiting, introduces a wildcard pass-through route ("/*", "/**") or missing HTTP method, targets a "127.0.0.1" or "localhost" upstream, embeds a secret or credential token, or runs with derivation disabled
    Then "derive_kong_deck_config" and "validate_deck_file" fail closed with explicit violation codes and emit zero partial kong/<env>/kong.yaml files

  @idempotency @byte-identical
  Scenario: Re-running Kong declarative derivation across permuted service shards produces byte-identical kong/<env>/kong.yaml and gateway diff artifacts
    Given identical sets of public, partner, and internal service entries presented in reversed order
    When "derive_kong_deck_config" runs twice for "prod" and "staging"
    Then both runs yield byte-identical "kong/<env>/kong.yaml" payloads and identical "deck gateway diff" reports

  @go-blueprint @documentation @anonymity
  Scenario: Pure-Go Kong derivation and policy-gate blueprint passes go test while canonical PLT-74 dossier and SHA-pinned deck v1.7x CI workflow pass completeness and strict anonymity checks
    Given "render_go_kong_deriver_source()" and "render_kong_ci_workflow_yaml()" generate the pure-Go (ADR-0021 zero-Python) Kong generator/validator and SHA-pinned decK v1.7x CI workflow (staged behind owner push approval) and "docs/adoption/plt-74-asp-kong-config-derivation.md" documents the EL-2.5 specification
    When the generated Go package runs "go test" in an isolated temporary directory and "validate_asp_kong_markdown" checks required acceptance sections, workflow ID, and personal-identity hygiene
    Then "go test" passes and markdown validation reports zero missing sections and zero personal identity leaks
