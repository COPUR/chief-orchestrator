@intake @kaneo
Feature: Kaneo cards become canonical work items
  Kaneo stays the internal hub. Its cards are read through the read-only path and handed to their chief as a recorded
  Phase 0 dry run; the orchestrator never writes to Kaneo outside the assign-only allowlist.

  Scenario: A ready Kaneo card is linked and handed to its chief
    Given the intake worker runs on the acceptance Temporal
    And a Kaneo card "DEN-12" whose description has Gherkin acceptance and KPIs
    When the "kaneo" source is polled
    Then work item "DEN-12" from "kaneo" is "handed_off"
    And the hand-off for "DEN-12" from "kaneo" targets queue "chief-den" as a recorded dry run
    And the "kaneo-status" write-back for "DEN-12" from "kaneo" is "would_write"
    And no Kaneo write was attempted

  Scenario: A Kaneo card without acceptance is never dispatched
    Given the intake worker runs on the acceptance Temporal
    And a Kaneo card "DEN-13" without acceptance or KPIs
    When the "kaneo" source is polled
    Then work item "DEN-13" from "kaneo" is "needs_refinement"
    And work item "DEN-13" from "kaneo" was never handed off
    And no Kaneo write was attempted
