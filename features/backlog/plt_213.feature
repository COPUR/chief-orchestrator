@PLT-213 @UC-PLT-97 @PLT-FS-48 @PLT-F142 @mvp-1 @kaneo-backlog
Feature: CI replay tests against masked recorded Temporal histories
  As the platform engineering lead
  I want masked Temporal workflow histories captured from an ephemeral test server, protected while open runs exist, and replayed in-memory by the Temporal Replayer on every CI run
  So that non-deterministic workflow edits fail CI before breaking open workflow runs in family namespaces

  Scenario: Masked histories from the ephemeral test server replay cleanly in CI
    Given every inventoried workflow has a masked recorded history fixture from the test Temporal server
    When CI runs the Temporal Replayer across the committed history corpus
    Then all histories replay to completion with zero non-determinism errors

  Scenario: Non-deterministic workflow edit fails the CI Replayer gate
    Given a committed history records "ChiefFamilyWorkflow" calling "check-status" before "dispatch-order"
    When a pull request reorders those calls without a workflow.patched guard
    Then the Replayer test fails CI naming "ChiefFamilyWorkflow" and the mismatched event ID

  Scenario: History refresh refuses to drop old histories while runs of that version are open
    Given fixture "chief-family-v1" belongs to a workflow version that still has open runs in "the family namespace"
    When a history refresh attempts to delete or overwrite "chief-family-v1"
    Then the retention check fails closed and preserves "chief-family-v1" alongside new fixtures

  Scenario: History recorder masks payloads and rejects fixtures containing secret patterns
    Given a test workflow run processes payload fields shaped like API credentials
    When the history recorder exports and validates the JSON history
    Then sensitive payload values are masked and any unmasked credential pattern fails closed
