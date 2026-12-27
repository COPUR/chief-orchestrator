@UC-PLT-133 @PLT-FS-84 @PLT-F183 @PLT-250
Feature: GitHub Issues source intake, single ready-label trust policy, idempotent claim and dry-run preview
  As the owner managing a public GitHub fork through the orchestrator
  I want open Issues carrying an allowlist-applied ready-for-agent label claimed idempotently only when trust and blocker checks pass
  So that untrusted fork activity, bots, pull requests and comments cannot inject instructions and duplicate polls never dispatch work twice

  @UC-PLT-133 @PLT-FS-84 @PLT-F183 @p0 @happy-path
  Scenario: Open issues labeled ready-for-agent by owner are claimed once via GitHub App credential with SMD-n or GH-n card keys
    Given repository "COPUR/SmartDock" has source "github", app_credential_ref "github-app-default", ready_label "ready-for-agent", status labels configured, and enabled true
    And open issue 24 titled "SMD-24: Dock telemetry" and open issue 45 titled "Add port health probe" have latest "ready-for-agent" label event by "owner", closed-by-merged-PR blockers, and valid use-case mapping in their issue bodies
    And open pull request 90 also carries label "ready-for-agent"
    When a GitHub intake poll pass runs for "COPUR/SmartDock"
    Then GitHub Issues and label events are queried using "app_credential_ref" only and pull request 90 is ignored
    And issues 24 and 45 are recorded once in PostgreSQL claim_ledger as "SMD-24" and "GH-45" with deterministic workflow IDs in namespace "agentops"

  @UC-PLT-133 @PLT-FS-84 @PLT-F183 @p0 @fail-closed @negative
  Scenario: Missing label configuration or unlabelled issues claim zero items
    Given repository "COPUR/SmartDock" has source "github" with ready_label unset or no open issues carrying "ready-for-agent"
    When a GitHub intake poll pass runs for "COPUR/SmartDock"
    Then zero items are claimed and zero workflows are started

  @UC-PLT-133 @PLT-FS-84 @PLT-F183 @p0 @security @trust-policy @negative
  Scenario: Latest ready-for-agent application by a bot, the orchestrator App, or a non-allowlisted user is refused
    Given repository "COPUR/SmartDock" has ready_label "ready-for-agent" and allowlist containing only "owner"
    And open issue 41 had "ready-for-agent" most recently applied by "chief-orchestrator[bot]" and open issue 43 had "ready-for-agent" applied by non-allowlisted user "external-user"
    When a GitHub intake poll pass runs for "COPUR/SmartDock"
    Then issues 41 and 43 are refused with reason "refused_untrusted_label_actor" in the PostgreSQL refusal ledger

  @UC-PLT-133 @PLT-FS-84 @PLT-F183 @p0 @security @trust-policy
  Scenario: Non-allowlisted author editing title or body after allowlisted ready-for-agent labelling is refused
    Given repository "COPUR/SmartDock" has ready_label "ready-for-agent" and allowlist containing "owner"
    And open issue 42 was authored by non-allowlisted user "external-user", labeled "ready-for-agent" by "owner" at "2026-12-27T01:00:00Z", and its title or body was edited at "2026-12-27T01:05:00Z"
    When a GitHub intake poll pass runs for "COPUR/SmartDock"
    Then issue 42 is refused with reason "refused_edited_after_ready_label" in the PostgreSQL refusal ledger
    And comments on issue 42 are never fetched or read

  @UC-PLT-133 @PLT-FS-84 @PLT-F183 @p0 @idempotency @blockers
  Scenario: Duplicate poll and blocker not closed by a merged PR do not double-claim or prematurely claim issues
    Given issue 24 ("SMD-24") is already in PostgreSQL claim_ledger for "COPUR/SmartDock" with matching content_sha256
    And open ready issue 25 ("SMD-25: Dock alerts") declares "Blocked by: #12, SMD-14" where blocker issue 12 is not closed by a merged PR
    When a second GitHub intake poll pass runs after a worker restart
    Then issue 24 returns "already_claimed" without starting a duplicate workflow
    And issue 25 is held with reason "refused_unmerged_blocker"

  @UC-PLT-133 @PLT-FS-84 @PLT-F183 @p0 @dry-run
  Scenario: Dry-run preview on a disabled repository reports eligible and refused issues with zero side effects
    Given repository "COPUR/SmartDock" has enabled false, eligible open issue 24 ("SMD-24"), and open issue 25 ("SMD-25") blocked by unmerged "#12"
    When "POST /api/intake/config/repos/smartdock/dry-run" is called
    Then the response lists "SMD-24" under "would_claim" and "SMD-25" under "refused" with reason "refused_unmerged_blocker"
    And PostgreSQL claim_ledger and GitHub Issues on "COPUR/SmartDock" remain unchanged
