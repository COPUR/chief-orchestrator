@PLT-730 @UC-PLT-730 @PLT-FS-730 @PLT-F730
Feature: Root-cause grouped diagnosis for failures and refusals
  As the owner of the orchestration service
  I want root-cause grouped diagnosis for failures and refusals
  So that the orchestrator runtime is reliable, economical and auditable

  Scenario: Repeated failures share one remediation
    Given three workflows failed and two dispatches were refused for the same infrastructure cause
    When the diagnostic schedule runs
    Then one diagnostic group contains all five events
    And exactly one remediation is recorded for that cause
    And Temporal search attributes show the cause and responsible role

  Scenario: Repeated scans do not duplicate remediation
    Given a cause already has an open remediation
    When the same events are scanned again and another matching event arrives
    Then the occurrence count increases only for the new event
    And the existing remediation remains the only one

  Scenario: Remediation follows input soundness
    Given one failure is caused by an unsound order and another by a sound order
    When the diagnostic workflow classifies both
    Then the first remediation recommends re-authoring the order at a refined scope
    And the second recommends escalation to a more capable agent

  Scenario: Missing capability tier remains owned by the refusal fix
    Given MissingCapabilityTierError refusals exist for PLT-165, PLT-182 and PLT-276
    When the diagnostic workflow processes those refusals
    Then one group describes the missing capability tier cause
    And the group links to the existing refusal recovery
    And no additional re-scoring, re-authoring request, retry or dispatch is created

  Scenario: Unknown cause survives model failure
    Given an event matches no deterministic diagnostic rule
    When the model fallback times out or has no routing decision
    Then the event remains in an unknown group with redacted evidence
    And no unrouted model call occurs

  Scenario: Unsafe dispatch stays refused
    Given a dispatch was refused for missing routing or a security violation
    When the refusal is diagnosed
    Then the original dispatch remains refused
    And no secret or personal information appears in stored diagnostic evidence

  Scenario: No failures
    Given no new failures or refusals exist
    When the diagnostic schedule runs
    Then no diagnostic group, remediation or model call is created

  Scenario: Error signatures normalize variable details
    Given two errors of the same type differ only in timestamps, identifiers or filesystem paths
    When the 15-minute diagnostic schedule processes them
    Then both errors have the same error signature
    And the signature and stored evidence contain no secret or filesystem path

  Scenario: Issue filing is deduplicated per cause
    Given several signatures belong to one new actionable root cause
    When the diagnostic workflow processes the cause and a later run sees a recurrence
    Then one anonymized issue is filed in the owning family's repository
    And the issue is linked to the single remediation for that cause
    And the recurrence updates the same issue without creating another one

  Scenario: Transient and test events do not file issues
    Given one event is transient and another comes from a test workflow
    When the diagnostic workflow classifies them
    Then the events are classified as transient and test pollution
    And no issue is filed for either event

  Scenario: Superseded work is not revived
    Given pull request 164 is closed and PLT-244 is superseded
    When a diagnostic event refers to that closed pull request
    Then no new rework or debt targets that pull request or PLT-244

  Scenario: Issue filing is unavailable
    Given an actionable root cause has a recorded remediation
    When filing its issue fails after bounded retries
    Then the remediation remains recorded
    And the filing failure is recorded without blocking other families

  @journey
  Scenario: Journey from trigger to persisted result after restart
    Given the orchestrator worker is running with the existing Temporal service and Postgres
    And three workflows failed and two dispatches were refused for the same infrastructure cause
    When the orchestrator receives the request through its normal workflow entry point
    And the diagnostic schedule runs
    And the worker restarts and replays the workflow
    Then one diagnostic group contains all five events
    And exactly one remediation is recorded for that cause
    And Temporal search attributes show the cause and responsible role
    And the persisted result is visible through the workflow query without duplicates
