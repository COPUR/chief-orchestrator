@UC-PLT-132 @PLT-FS-83 @PLT-F182 @PLT-249
Feature: Runtime per-repository intake configuration store, append-only audit and config API
  As the owner operating the orchestrator through the Agentive Orchestrator UI
  I want per-repository intake settings stored in a versioned database with append-only audit and RBAC-protected API endpoints
  So that intake sources, routing, trust rules and gates take effect on the next pass without restarts, file edits or secret exposure

  @UC-PLT-132 @PLT-FS-83 @PLT-F182 @p0 @happy-path
  Scenario: Owner creates and updates a repository intake configuration with optimistic concurrency and audit trail
    Given authenticated user "owner-account" has role "owner" and a valid CSRF token
    When "owner-account" saves intake config for repository "COPUR/SmartDock" with source "github", app_credential_ref "github-app-default", ready_label "ready-for-agent", status_labels for claimed/in_progress/blocked, allowlist, role profiles, gates, and chief "PLT"
    Then the store persists version 1 for "COPUR/SmartDock" with enabled false
    And the append-only audit log records actor "owner-account", before state null, after state version 1, and a valid SHA-256 chain hash
    And the next intake pass reads version 1 from the database without restarting the worker

  @UC-PLT-132 @PLT-FS-83 @PLT-F182 @p0 @concurrency @negative
  Scenario: Concurrent update with a stale version is rejected with conflict
    Given repository "COPUR/SmartDock" exists in the intake config store at version 2
    When role "owner" submits an update for "COPUR/SmartDock" with expected_version 1
    Then the API rejects the update with HTTP status 409 and code "version_conflict"
    And repository "COPUR/SmartDock" remains at version 2 with no new audit mutation

  @UC-PLT-132 @PLT-FS-83 @PLT-F182 @p0 @fail-closed @negative
  Scenario: Unreadable or corrupted configuration store fails closed and claims nothing
    Given the intake configuration database is unreachable or fails audit hash-chain verification
    When an intake poll pass requests active repository configurations
    Then the runtime reader fails closed and returns zero claimable repositories
    And a masked diagnostic event is recorded without crashing the worker

  @UC-PLT-132 @PLT-FS-83 @PLT-F182 @p0 @security @rbac
  Scenario: Viewer can read intake configuration and audit history but cannot mutate state
    Given authenticated user "audit-reader" has role "viewer"
    When "audit-reader" requests "GET /api/intake/config/repos/smartdock" and "GET /api/intake/config/repos/smartdock/audit"
    Then both endpoints return HTTP status 200 with the named app_credential_ref and zero secret values
    And a "PUT /api/intake/config/repos/smartdock" or "POST /api/intake/config/repos/smartdock/state" call by "audit-reader" is denied with HTTP status 403

  @UC-PLT-132 @PLT-FS-83 @PLT-F182 @p0 @security @secrets
  Scenario: Raw secret values and hard-coded model names in configuration payloads are refused
    Given authenticated user "owner-account" has role "owner" and a valid CSRF token
    When "owner-account" submits an intake config containing a raw token value in "app_credential_ref" or a literal model identifier in "drafter_role_profile"
    Then the API refuses the payload with HTTP status 422
    And no raw token value appears in the database, response body, or audit log

  @UC-PLT-132 @PLT-FS-83 @PLT-F182 @p0 @gates-invariant @negative
  Scenario: Lowering coverage floor below 85 percent or disabling mandatory quality gates is rejected
    Given authenticated user "owner-account" has role "owner" and a valid CSRF token
    When "owner-account" submits gate settings with coverage_floor 80 or golden_principles_required false
    Then the API rejects the request with HTTP status 422 and code "immutable_gate_violation"
