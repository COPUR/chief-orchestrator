@PLT-754 @UC-PLT-754 @PLT-FS-754 @PLT-F-754
Feature: Daily cross-repo PR management Temporal schedule with scored Gemini routing
  As the owner
  I want a daily Temporal-native cross-repo PR triage schedule that uses scored Gemini neon/carbon routing (never a fixed model)
  So that stale PRs across all active repos are triaged and handed to Gate B automatically

  @happy @routing
  Scenario: Daily schedule triages enabled repos without fixed models
    Given the daily PR management Temporal schedule fires
    When open PRs across enabled repos are classified
    Then any rework dispatch is scored by the Gemini neon/carbon router
    And no fixed model or default effort exists anywhere

  @happy @gate-b @idempotency
  Scenario: Merge-ready PRs hand off to Gate B
    Given an open PR is clean and CI green
    When the triage workflow evaluates it
    Then it is queued for production Gate B without duplicate dispatch
    And ledger records the handoff

  @negative @debt @non-blocking
  Scenario: Failing or conflicting PRs record debt and route rework
    Given an open PR has merge conflicts or failing CI
    When triage classifies the PR
    Then structured debt is recorded and a scored rework order is emitted
    And the pipeline never stalls

  @classification @summary
  Scenario: Stale and Dependabot PRs are classified and emit a concise masked summary
    Given enabled repos contain stale and Dependabot open PRs
    When the daily triage workflow completes
    Then stale and Dependabot PRs are classified and recorded as non-blocking debt
    And a concise anonymous summary is emitted

  @schedule @idempotency
  Scenario: Temporal Schedule registration is idempotent with SKIP overlap policy
    Given the orchestrator registers the daily PR management Temporal schedule
    When schedule registration runs twice
    Then the schedule uses SKIP overlap policy on chief-plt without duplicating schedules
