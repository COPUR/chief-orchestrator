@UC-PLT-137 @PLT-FS-88 @PLT-F187 @PLT-254
Feature: Harden orchestrator intake deduplication, language rules and Gate A worker fault isolation
  As the owner operating the platform orchestrator
  I want intake drafting and the Gate A worker to isolate bad orders, deduplicate by card key, and apply repository-appropriate rules
  So that unconfigured projects or terminated workflows never crash-loop the worker, approved cards are never re-drafted, and non-Java orders carry accurate rules

  @UC-PLT-137 @PLT-FS-88 @PLT-F187 @p0 @resilience @bug-1
  Scenario: Unknown or on-hold project key skips or quarantines the draft without crashing the Gate A worker
    Given "AOUI" is absent from "kaneo.expected_owners" because "AOUI" is on hold while "PLT" is configured
    And the intake directory contains unapproved drafts for "AOUI-12" and "PLT-254"
    When the Gate A worker processes the intake directory across consecutive watcher polls
    Then the worker does not crash on a 404 fallback for "AOUI-12", logs a redacted error naming "AOUI-12" and the unknown-project reason, and skips or quarantines "AOUI-12" without retrying it in a tight loop
    And the worker continues processing "PLT-254" normally with "AOUI" still absent from "kaneo.expected_owners"

  @UC-PLT-137 @PLT-FS-88 @PLT-F187 @p0 @resilience @bug-1
  Scenario: Kaneo lookup failure or terminated Gate A workflow isolates the failing order and keeps the worker running
    Given the intake directory contains two unapproved drafts "PLT-260" and "PLT-261"
    When "PLT-260" encounters a Kaneo task-lookup error or a terminated Gate A workflow raising "WorkflowFailureError"
    Then the Gate A worker catches the failure, logs a redacted error naming "PLT-260" and the reason, and quarantines "PLT-260" against tight-loop retries
    And the worker remains running and completes Gate A processing for "PLT-261"

  @UC-PLT-137 @PLT-FS-88 @PLT-F187 @p0 @idempotency @bug-2
  Scenario: Card with an existing approved or active order is not re-drafted even when the approved file is named by order SHA
    Given Kaneo to-do lists "PLT-249" and an approved order file named by order SHA already has an approval record for "PLT-249" in "order-approvals.json" by key or "card_key" field
    When the intake bridge runs "poll_once"
    Then the bridge deduplicates by logical card key "PLT-249", skips calling the drafter, creates zero new hash-named draft files, and triggers zero new Gate A workflows

  @UC-PLT-137 @PLT-FS-88 @PLT-F187 @p0 @rules @bug-3
  Scenario: Drafted order rules line includes Java and Spring rules only for Java repositories
    Given "COPUR/chief-orchestrator" is configured as a Python repository and a banking service repository is configured as a Java repository
    When the intake bridge drafts a new order for "COPUR/chief-orchestrator" and a new order for the Java repository
    Then the "COPUR/chief-orchestrator" order ends with the generic rules line containing zero "Java 25" or "BIAN/Spring" wording
    And the Java repository order ends with the rules line including "Java 25, BIAN/Spring transaction rules"
