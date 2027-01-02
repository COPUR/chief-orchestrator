@PLT-240 @UC-PLT-123 @PLT-FS-74 @PLT-F173 @UC-PLT-BACKLOG @PLT-FS-BACKLOG @PLT-F-240 @mvp-1 @regression
Feature: Masked read-only AgentEvents projection of orchestrator lifecycle and gate verdicts

  Scenario: Lifecycle milestones project into masked coarse AgentEvents
    Given orchestrator records for "DEN-900" covering dispatch, Gate A, Gate B, and merge audit
    And those raw records contain synthetic person-name, path, and location tokens
    When projection workflow "shadow-harness-events-den-DEN-900" emits AgentEvent batches in "orch"
    Then coarse AgentEvents for dispatch, Gate A, Gate B, and merge appear in causal order
    And all person-name, path, and location tokens are replaced by redaction placeholders in Signals and view output

  Scenario: Authenticated viewer reads timeline on loopback and records history and disk cost
    Given the view is bound only to loopback behind existing orchestrator authentication
    When an authenticated viewer opens the timeline for "shadow-harness-events-den-DEN-900"
    Then the view displays masked events with zero control actions and records added history events and disk bytes

  Scenario: Unauthenticated request or non-loopback bind is rejected
    Given an unauthenticated request or a view configuration binding a non-loopback interface
    When view access or startup is attempted
    Then unauthenticated access is denied and non-loopback startup fails closed

  Scenario: Control action submitted from the view is rejected with zero state mutation
    Given an authenticated viewer inspecting "shadow-harness-events-den-DEN-900"
    When the client submits an approval, message, close, or gate action through the view
    Then the request is rejected as forbidden and workflow, Gate A, and Gate B state remain unchanged
