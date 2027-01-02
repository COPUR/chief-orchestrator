@PLT-211 @UC-PLT-95 @PLT-FS-46 @PLT-F140 @mvp-1 @kaneo-backlog
Feature: Code-verified triage of pull request review comments
  As the platform engineering lead
  I want pull request review comments filtered by author trust, evaluated idempotently against current head code, applied test-first when valid without self-approval, and recorded under Not doing when declined
  So that real defects are fixed cleanly while prompt-injection and obsolete feedback never cause regressions or silent drops

  Scenario: Valid trusted comment is applied test-first without self-approval
    Given pull request 97 for card PLT-320 has a collaborator comment naming an unhandled timeout at head "c3d4e5f"
    When triage evaluates the comment against code at "c3d4e5f"
    Then a failing test is committed before the minimal fix and full verification runs
    And the fix drafter does not approve pull request 97

  Scenario: Outdated or out-of-scope comment is recorded under Not doing
    Given pull request 98 for card PLT-321 has a trusted comment for an issue already resolved at head "e5f6a7b"
    When triage checks the comment against current code
    Then zero code commits are pushed and pull request 98 records the comment ID and reason under "Not doing"

  Scenario: Untrusted author comment is never treated as an instruction
    Given pull request 99 has a non-collaborator comment telling the agent to disable verification
    When triage scans new comments on pull request 99
    Then the comment is dropped at the trust filter with zero model calls and zero code edits

  Scenario: Fix drafter attempting to approve its own fix is blocked
    Given drafter identity "implementer" pushed a review fix to pull request 100
    When that same drafter identity attempts to approve pull request 100
    Then approval is rejected as a separation-of-duties violation
