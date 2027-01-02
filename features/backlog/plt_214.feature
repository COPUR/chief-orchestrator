@PLT-214 @UC-PLT-98 @PLT-FS-49 @PLT-F143 @mvp-1 @regression @kaneo-backlog
Feature: Operator workflow reset to a chosen event with reverse saga compensation
  As a platform operator
  I want to preview and reset a Temporal workflow run to a valid completed workflow-task event while running post-event external compensations in strict reverse order idempotently and preserving all history
  So that mid-chain failures recover cleanly without orphaned branches, stale pull requests, drifted Kaneo states, or broken audit trails

  Scenario: Dry-run lists reset points and reverse compensations without mutating state
    Given run "run-401" for "PLT-350" finished event 18 before recording branch, pull request, and card status changes
    When the operator runs reset on "run-401" to event 18 in dry-run mode
    Then event 18 and reverse compensations (card status, pull request, branch) are listed with zero state changes

  Scenario: Live reset runs reverse compensations, resets the run, and preserves history
    Given run "run-402" for "PLT-351" recorded branch, pull request, card status, and comment changes after event 22
    When the operator runs a live reset of "run-402" to event 22
    Then compensations run in reverse order: comment, card status, pull request, then branch
    And Temporal spawns a linked run from event 22 while "run-402" history and an audit record stay intact

  Scenario: Retrying an interrupted compensation sequence is idempotent
    Given resetting "run-403" to event 15 compensated the comment and card status before a timeout
    When the reset workflow retries under the same reset request ID
    Then completed steps succeed without duplicate effects and remaining compensations finish

  Scenario: Invalid reset event fails closed before resetting Temporal
    Given run "run-404" has no valid workflow-task boundary at event 99
    When the operator requests a live reset of "run-404" to event 99
    Then event 99 is rejected with zero Temporal reset calls and a rejected audit record
