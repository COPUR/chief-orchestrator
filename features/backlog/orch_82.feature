@ORCH-82 @UC-ORCH-BACKLOG @ORCH-FS-BACKLOG @ORCH-F-82 @UC-PLT-01 @PLT-FS-01 @PLT-F01 @kaneo-backlog
Feature: Orchestrator Linux VM chief order dispatch step linked to per-family Temporal namespace routing
  As the platform owner
  I want the Temporal orchestrator to dispatch chief orders on Linux VM agent-host via /opt/agent-host/bin/agy_dispatch.sh
  inside each family's dedicated Temporal namespace with business-readable workflow IDs, behind a default-off feature flag
  So that chief execution routes through the governed orchestrator with Kaneo and Temporal recording, idempotent retries,
  hold/stop marker enforcement, and zero leaked secrets.

  @happy @temporal @orch-81-link
  Scenario: Enabled VM dispatch executes agy_dispatch.sh in the family's Temporal namespace and records masked Kaneo and Temporal outcomes
    Given "vm_dispatch.enabled" is explicitly enabled and "vm_dispatch_routing" links to ORCH-81 per-family Temporal namespaces
    And no active family or global hold/stop marker exists in the hold directory
    When the Temporal "VmChiefOrderDispatchWorkflow" runs with a 7-segment business-readable workflow ID for family "PLT"
    Then it resolves dedicated namespace "fam-plt" on task queue "chief-plt" while keeping "agentops" read-only
    And it executes "/opt/agent-host/bin/agy_dispatch.sh PLT <ORDER> [CONV]", parses the result JSON, posts a masked Kaneo comment, and records a tamper-evident Temporal dispatch receipt

  @happy @default-off
  Scenario: Default-off VM dispatch flag preserves dry-run behavior without invoking agy_dispatch.sh
    Given the single config loader defaults "vm_dispatch.enabled" to false
    When a chief order dispatch is requested through "VmChiefOrderDispatchWorkflow"
    Then "/opt/agent-host/bin/agy_dispatch.sh" is not invoked and the outcome records "legacy_dry_run"

  @negative @fail-closed
  Scenario: Non-zero exit, non-ok status, active hold/stop markers, unverified namespace, or unauthorized actor fails closed
    Given a candidate VM dispatch where "agy_dispatch.sh" exits non-zero or returns status other than "ok", an active hold/stop marker is present, the workflow ID is not business-readable, or the caller lacks RBAC permission
    When the routed VM dispatch step evaluates and runs the request
    Then it fails closed with an explicit error, prints zero secrets, and records failure status on Kaneo and Temporal

  @idempotency
  Scenario: Retrying the same attempt key is idempotent and never dispatches twice
    Given a completed VM chief order dispatch recorded under an explicit attempt key
    When the Temporal routed VM dispatch step retries with the identical attempt key
    Then it returns "idempotent_replay" true with the original conversation and outcome without re-running "agy_dispatch.sh"
