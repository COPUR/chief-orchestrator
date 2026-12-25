@UC-PLT-79 @PLT-FS-30 @PLT-F124 @RULE-GATE-01 @RULE-GATE-02 @RULE-GATE-03
Feature: Dispatcher chief result status parsing and Kaneo card transitions
  As the platform orchestrator
  I want vm_dispatch to parse the chief's structured outcome and transition Kaneo cards accurately
  So that blocked, failed, mismatched, or PR-less runs never falsely count as done.

  Scenario: Chief done with PR URL moves card to in-review without leaking VM paths
    Given a chief result with structured_output status done and a valid PR URL
    When dispatch_vm_chief_order completes
    Then outcome status is done, Kaneo comment includes the PR URL with zero VM paths, and card moves to in-review

  Scenario: Chief blocked or needs_decision moves card to decision-needed even with PR
    Given a chief result with status blocked or needs_decision
    When dispatch_vm_chief_order completes
    Then outcome status reflects blocked or needs_decision, Kaneo comment includes blocked_reason, and card moves to decision-needed

  Scenario: Done without PR, card mismatch, or unparsable response never counts as done
    Given a chief result missing a PR URL, naming a different card, or containing no JSON
    When dispatch_vm_chief_order completes
    Then outcome is not done and the Kaneo card is not moved to in-review or done
