@UC-PLT-143 @PLT-FS-94 @PLT-F193 @PLT-269
Feature: Chief Feed Stale Lock Recovery and Spec Quarantine Resilience
  As a platform chief orchestrator
  I want ChiefFeedWorkflow to recover stale execution locks and quarantine malformed backlog specs
  So that crashed workers do not stall chief schedules and corrupted specs do not break the orchestrator loop

  Scenario: Stale feed execution lock is reclaimed after expiration and schedule resumes
    Given family "DEN" chief feed lock has been held for 350 seconds exceeding 300 second timeout
    When ChiefFeedWorkflow executes its periodic evaluation tick
    Then the workflow reclaims the execution lock for family "DEN"
    And evaluates family "DEN" feed schedule successfully

  @negative
  Scenario: Malformed family spec is quarantined without interrupting other family schedules
    Given family "CON" backlog queue contains an unparseable malformed specification
    When ChiefFeedWorkflow evaluates family "CON"
    Then the workflow moves the malformed item to dead-letter quarantine with reason "SPEC_PARSE_FAILURE"
    And emits outbox event "evt.plt.feed.spec_quarantined.v1"
    And continues processing schedule for family "OPF"
