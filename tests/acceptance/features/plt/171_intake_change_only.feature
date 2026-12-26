@UC-PLT-111 @PLT-FS-62 @PLT-F161
Feature: Change-only Kaneo intake polling, execution budget alarm, and bounded no-chief exit

  Scenario: Unchanged Kaneo to-do items start zero new IntakeWorkflow executions
    Given 15 mapped Kaneo to-do items with approved orders were already recorded at their current fingerprint
    When the intake poll executes again with no item changes
    Then 0 child IntakeWorkflow executions are started
    And stored item fingerprints remain intact

  Scenario: Changing the schedule interval keeps the bridge poll interval at its current value
    Given 10 unchanged to-do items, 1 new mapped item, and 1 item with an updated approved order
    And the intake schedule interval changes while the bridge poll interval setting is untouched
    When the intake poll runs
    Then the bridge poll interval stays at its current value
    And exactly 2 child IntakeWorkflow executions start for the new and changed items

  Scenario: Execution-count budget alarm trips when rolling spawn count exceeds threshold
    Given the rolling intake budget allows at most 50 new executions per hour
    When a poll batch attempts to start execution 51 within the same rolling hour
    Then a visible execution-count budget alarm fires and blocks additional spawns in that window

  Scenario: Card workflow with no healthy chief backs off and ends after a bounded wait
    Given a card workflow targets a family with no healthy chief responding
    And maximum chief wait is configured to 30 minutes with exponential backoff
    When 30 minutes elapse with no healthy chief available
    Then the card workflow stops looping, ends cleanly, and posts a visible no-healthy-chief notice

  Scenario: In-flight intake histories replay cleanly across the workflow.patched marker
    Given saved histories from intake workflows recorded before and after the workflow.patched marker
    When the replay check runs against the changed intake workflows
    Then both pre-patch and patched histories replay with zero non-determinism errors
