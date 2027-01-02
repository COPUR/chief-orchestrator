@PLT-129 @FS-ISAC-11 @UC-PLT-BACKLOG @PLT-FS-BACKLOG @PLT-F-129 @UC-PLT-06 @PLT-FS-05 @PLT-F08 @kaneo-backlog
Feature: Per-chief kill switch for AI agents with isolated halt, RBAC enforcement, credential isolation, target stop-time SLA, and hash-chained audit log (FS-ISAC #11)
  As the platform and security owner
  I want every AI chief to have its own identity, RBAC role, credential isolation from model payloads, and an independently tested kill switch backed by a hash-chained audit log and numeric stop-time SLA
  So that triggering one chief's kill switch halts that chief from taking and running new work within the target time while all other chiefs keep working uninterrupted, achieving KPI tested_per_chief_kill_switches >= 100.

  @happy @kill-switch @rbac @kpi
  Scenario: Stopping one chief halts its work within the target SLA and leaves all other chiefs running with an audited stop record
    Given the single config loader provides "chief_kill_switch_env" for "PLT-129" with target stop-time SLA 5000 ms, authorized operator roles ("security-officer", "release-manager", "chief-admin", "product-owner"), and workflow pattern "/plt/per-chief-kill-switch/platform-security-resilience/mvp-1/tested-chief-kill-switch/v01/trigger-chief-kill-switch"
    And all 7 chiefs ("DEN", "CON", "PLT", "LEND", "OPF", "FIN", "PAY") are registered with distinct identities, RBAC roles, and credentials isolated from model payloads
    When "security-officer" triggers the kill switch for chief "chief-den" with a documented reason
    Then "chief-den" stops taking and running new work within the 5000 ms target SLA ("can_accept_work=false", "can_run_work=false")
    And all other 6 chiefs keep accepting and running work normally
    And the stop event is appended to the hash-chained audit log with zero credential or secret leakage
    And exercising the kill switch across all 7 registered chiefs achieves KPI "tested_per_chief_kill_switches == 100.0" (>= 100)

  @negative @fail-closed @credential-isolation
  Scenario: Unauthorized actor role, unknown chief, missing reason, credential leaked into model payload, tampered audit log, or disabled policy fails closed
    Given a "ChiefKillSwitchController" with registered chiefs and active audit chain
    When a "viewer" or another chief attempts to trigger a kill switch, an unknown chief ID or blank reason is supplied, a model prompt payload contains a credential or API token, the audit log is tampered with, or the kill switch policy is disabled
    Then the operation fails closed with explicit violation codes and zero unauthorized state changes

  @idempotency
  Scenario: Triggering an already-stopped chief's kill switch again is idempotent and resuming restores only that chief
    Given chief "chief-con" is already halted by its kill switch
    When "security-officer" triggers the kill switch for "chief-con" a second time and later resumes "chief-con"
    Then the duplicate trigger returns "already_stopped=true" without duplicating stop state, and resuming restores "chief-con" while preserving an intact hash-chained audit log

  @documentation @anonymity
  Scenario: Canonical PLT-129 FS-ISAC #11 per-chief kill switch dossier passes completeness and strict anonymity checks
    Given the canonical dossier "docs/adoption/plt-129-fs-isac-11-per-chief-kill-switch.md"
    When "validate_chief_kill_switch_markdown" checks FS-ISAC #11 traceability, stop-time SLA, RBAC & credential isolation, audit-log contract, KPI tested_per_chief_kill_switches >= 100, workflow ID, and personal-identity hygiene
    Then validation succeeds with zero missing sections and zero personal identity leaks
