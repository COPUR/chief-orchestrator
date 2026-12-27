@UC-PLT-133 @PLT-FS-84 @PLT-F183 @PLT-250
Feature: GitHub Projects v2 and Issues source intake, public-repo trust policy, idempotent claim and dry-run preview
  As the owner managing a public GitHub fork through the orchestrator
  I want ready Projects v2 items and optional issues claimed idempotently only when trust and blocker checks pass
  So that untrusted fork activity cannot inject instructions and duplicate polls never dispatch work twice

  @UC-PLT-133 @PLT-FS-84 @PLT-F183 @p0 @happy-path
  Scenario: Ready draft item on user-owned Projects v2 board authored by owner is claimed once via project credential
    Given repository "COPUR/SmartDock" has source "github", board 38, issues disabled, ready_status "Ready", and enabled true
    And board 38 contains draft item "PVTI_smd_24" in status "Ready" authored by "owner" with merged blockers and valid use-case mapping
    When a GitHub intake poll pass runs for "COPUR/SmartDock"
    Then board 38 is queried using "project_credential_ref" and not the GitHub App token
    And item "PVTI_smd_24" is recorded in claim_ledger with a deterministic workflow ID in namespace "agentops"

  @UC-PLT-133 @PLT-FS-84 @PLT-F183 @p0 @fail-closed @negative
  Scenario: Board lacking a configured or matching Ready status claims zero items
    Given repository "COPUR/SmartDock" board 38 only has status options "Todo", "In Progress" and "Done"
    And ready_status is unset or set to "Ready" while items sit in "Todo"
    When a GitHub intake poll pass runs for "COPUR/SmartDock"
    Then zero items are claimed and zero workflows are started

  @UC-PLT-133 @PLT-FS-84 @PLT-F183 @p0 @security @trust-policy
  Scenario: Outsider item edited after owner-only trust label was applied is refused and audited
    Given repository "COPUR/SmartDock" has issues enabled, ready_label "chief-ready", and trust_label "owner-approved"
    And issue 42 was opened by non-allowlisted user "external-user", labeled "owner-approved" by "owner" at "2026-12-27T01:00:00Z", and edited by "external-user" at "2026-12-27T01:05:00Z"
    When a GitHub intake poll pass runs for "COPUR/SmartDock"
    Then issue 42 is refused with reason "refused_edited_after_trust_label" in the refusal ledger
    And issue comments on issue 42 are never read as instructions

  @UC-PLT-133 @PLT-FS-84 @PLT-F183 @p0 @security @trust-policy @negative
  Scenario: Untrusted author without owner-approved label is refused
    Given issue 43 on public repository "COPUR/SmartDock" is authored by "external-user" without label "owner-approved"
    When a GitHub intake poll pass runs for "COPUR/SmartDock"
    Then issue 43 is refused with reason "refused_untrusted_author" and recorded in the refusal ledger

  @UC-PLT-133 @PLT-FS-84 @PLT-F183 @p0 @idempotency @blockers
  Scenario: Duplicate poll and unmerged blocker do not double-claim or prematurely claim items
    Given item "PVTI_smd_24" is already in claim_ledger for "COPUR/SmartDock" with matching content_sha256
    And ready item "PVTI_smd_25" declares "Blocked by: SMD-24" whose PR is still open
    When a second GitHub intake poll pass runs after a worker restart
    Then "PVTI_smd_24" returns "already_claimed" without starting a duplicate workflow
    And "PVTI_smd_25" is held with reason "refused_unmerged_blocker"

  @UC-PLT-133 @PLT-FS-84 @PLT-F183 @p0 @dry-run
  Scenario: Dry-run preview on a disabled repository reports eligible and refused items with zero side effects
    Given repository "COPUR/SmartDock" has enabled false, ready item "PVTI_smd_24" by "owner", and item "PVTI_smd_25" blocked by "SMD-24"
    When "POST /api/intake/config/repos/smartdock/dry-run" is called
    Then the response lists "PVTI_smd_24" under "would_claim" and "PVTI_smd_25" under "refused" with reason "refused_unmerged_blocker"
    And claim_ledger and GitHub board 38 remain unchanged
