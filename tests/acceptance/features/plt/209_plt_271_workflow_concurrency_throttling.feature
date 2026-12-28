@UC-PLT-137 @PLT-FS-88 @PLT-F187 @PLT-271
Feature: Chief Workflow Execution Concurrency Throttling and Backlog Queueing
  As a platform chief orchestrator
  I want ChiefFeedWorkflow to enforce active workflow execution concurrency limits per family
  So that sudden spikes in dispatch requests do not overwhelm worker execution capacity

  Scenario: Active family workflows reach limit and excess dispatch is queued into backlog
    Given family "DEN" has 3 active running workflow dispatches meeting max concurrency limit
    When a new dispatch request for card "DEN-135" is submitted
    Then ChiefFeedWorkflow places card "DEN-135" into state "QUEUED"
    And emits outbox event "evt.plt.feed.concurrency_throttled.v1"
    And zero additional active workflows are launched

  @negative
  Scenario: Dispatch executes immediately when active concurrency is below limit
    Given family "OPF" has 1 active running workflow dispatch below max limit of 3
    When a new dispatch request for card "OPF-85" is submitted
    Then ChiefFeedWorkflow launches active workflow for card "OPF-85"
    And zero throttling events are emitted
