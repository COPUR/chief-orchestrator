@UC-PLT-108 @PLT-FS-60 @PLT-F154 @mvp-1 @regression
Feature: Per-card cancel, dequeue, and pre-dispatch Kaneo status check

  Scenario: Cancel and dequeue writes an explicit cancelled record
    Given "PLT-340" is queued in the chief queue on attempt 1
    When an operator sends a cancel-and-dequeue update for "PLT-340"
    Then "PLT-340" is dequeued and attempt 1 is marked "cancelled", never "failed"

  Scenario: Pre-dispatch check skips a card not in to-do status
    Given queued card "PLT-341" moved to "planned" in Kaneo before dispatch
    When the chief checks Kaneo status right before dispatch
    Then "PLT-341" is skipped with audit record "skipped_not_todo"

  Scenario: Re-release runs cleanly with a new attempt
    Given "PLT-340" has attempt 1 marked "cancelled" and returns to "to-do" in Kaneo
    When the bridge re-enqueues "PLT-340"
    Then "PLT-340" dispatches on attempt 2 while attempt 1 stays "cancelled"
