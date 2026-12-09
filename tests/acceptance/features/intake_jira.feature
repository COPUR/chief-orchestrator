@intake @jira
Feature: Jira issues become canonical work items
  Jira Cloud issues are polled with JQL, their acceptance comes from a custom field, a description block or an attached
  .feature file, and status is written back as a comment (recorded only while intake is in dry run).

  Scenario: Polled Jira issues are validated, handed off or sent back for refinement
    Given the intake worker runs on the acceptance Temporal
    And a fake Jira site serving issues "PAY-12, PAY-13, PAY-14"
    When the "jira" source is polled
    Then work item "PAY-12" from "jira" is "handed_off"
    And work item "PAY-14" from "jira" is "handed_off"
    And work item "PAY-13" from "jira" is "needs_refinement"
    And the hand-off for "PAY-12" from "jira" targets queue "chief-den" as a recorded dry run
    And the "jira-status" write-back for "PAY-13" from "jira" is "would_write"
    And nothing was written to the fake "jira" site

  Scenario: A second poll does not dispatch the same issues twice
    Given the intake worker runs on the acceptance Temporal
    And a fake Jira site serving issues "PAY-12, PAY-13, PAY-14"
    When the "jira" source is polled
    And the "jira" source is polled
    Then work item "PAY-12" from "jira" was handed off exactly once
