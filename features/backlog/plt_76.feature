@PLT-76 @EL-2.7 @UC-PLT-BACKLOG @PLT-FS-BACKLOG @PLT-F-76 @UC-PLT-44 @PLT-FS-10 @PLT-F58 @kaneo-backlog
Feature: Two-repo Api-Souq-Plus pilot verification (EV_PnC_Consent_contracts + runtime API service) with route parity, Swagger 2.0 and OpenAPI 3.x import, README drift check, release-tag badge sync, and no bulk rollout (EL-2.7)
  As the platform and squad owner
  I want an end-to-end two-repo pilot verifier covering EV_PnC_Consent_contracts and one runtime API service (EV_PNC_payments) that proves SHA-pinned shared contract gate invocation, breaking-change failure vs additive-change pass, Swagger 2.0 and OpenAPI 3.x conversion to OpenAPI 3.1.0, idempotent per-service shard sync via scoped GitHub App (zero PATs), authenticated Kong route derivation for the runtime API (kong/** human-held), zero undocumented runtime HTTP/MCP endpoints (route parity), README PoV/Swagger/ASP badge sync on release tags, and a pilot report with timing and false-positive rate — while strictly blocking bulk rollout to other repos and any unapproved live push
  So that fleet rollout only proceeds after concrete two-repo evidence proves accuracy, idempotency, and zero blast-radius leakage.

  @happy @two-repo-pilot @route-parity @readme-badge
  Scenario: Two-repo pilot passes all 7 EL-2.7 acceptance criteria and emits a deterministic pilot report with timing and false-positive rate
    Given the single config loader provides "asp_two_repo_pilot_env" for "PLT-76" with exactly two pilot repositories ("COPUR/EV_PnC_Consent_contracts" and "COPUR/EV_PNC_payments"), max sync SLA 300 seconds, max false-positive rate 5.0 percent, owner push approval defaulting to false, and workflow pattern "/plt/asp-registry-platform/api-souq-plus-registry/mvp-1/two-repo-asp-pilot/v01/verify-asp-pilot"
    And "COPUR/EV_PnC_Consent_contracts" supplies a Swagger 2.0 contract normalized to OpenAPI 3.1.0 while runtime service "COPUR/EV_PNC_payments" supplies an OpenAPI 3.0.3 contract normalized to OpenAPI 3.1.0, both pinned to a 40-char shared contract gate merge SHA, passing additive checks and blocking a deliberate breaking change, with 0 undocumented runtime HTTP/MCP endpoints, authenticated Kong route derivation, idempotent re-push, and drift-free 3-section PoV README + release-tag badge sync
    When "verify_two_repo_pilot" evaluates the two-repo pilot evidence
    Then verification succeeds with zero violations, confirms 0 undocumented runtime endpoints, confirms both OpenAPI 3.x and Swagger 2.0 -> 3.1.0 imports, and emits a deterministic pilot markdown report containing per-repo sync timing, false-positive rate, PR plans, SHAs, and before/after spec versions

  @negative @fail-closed @no-bulk-rollout
  Scenario: Bulk rollout beyond 2 pilot repos, unpinned shared gate SHA, undocumented runtime HTTP/MCP endpoint, breaking change not blocked, missing Swagger 2.0 conversion, README drift, PAT secret, or unapproved live push fails closed
    Given the PLT-76 two-repo pilot policy is active with owner push approval defaulting to false
    When "verify_two_repo_pilot" receives more than 2 repositories (bulk rollout attempt), an unpinned shared gate tag ("@v1"), a runtime service with an undocumented HTTP or MCP endpoint, a deliberate breaking change that was not blocked, missing Swagger 2.0 -> 3.1.0 coverage, a drifted README or missing release-tag badge update, a producer write PAT secret, an unapproved live push attempt, or a disabled policy
    Then verification fails closed with explicit violation codes and authorizes zero bulk rollout or live registry pushes

  @idempotency
  Scenario: Re-running two-repo pilot verification and idempotent re-push / release-tag registration produces identical reports and zero spurious diffs
    Given identical two-repo pilot evidence with idempotent re-push and release-tag registration confirmed
    When "verify_two_repo_pilot" executes twice
    Then both runs yield identical verification verdicts, metrics, and byte-identical markdown pilot reports

  @documentation @anonymity
  Scenario: Canonical PLT-76 two-repo pilot dossier passes completeness and strict anonymity checks
    Given the canonical dossier "docs/adoption/plt-76-asp-two-repo-pilot.md"
    When "validate_asp_pilot_markdown" checks all 7 EL-2.7 acceptance criteria, no-bulk-rollout guardrail, workflow ID "/plt/asp-registry-platform/api-souq-plus-registry/mvp-1/two-repo-asp-pilot/v01/verify-asp-pilot", and personal-identity hygiene
    Then validation succeeds with zero missing sections and zero personal identity leaks
