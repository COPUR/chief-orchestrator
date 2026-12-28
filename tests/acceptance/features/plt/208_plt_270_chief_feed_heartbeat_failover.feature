@UC-PLT-137 @PLT-FS-88 @PLT-F187 @PLT-270
Feature: Chief Feed Worker Heartbeat Monitoring and Automated Failover
  As a platform chief orchestrator
  I want ChiefFeedWorkflow to monitor worker heartbeats and fail over to a standby worker upon worker timeout
  So that unhandled worker failures do not delay scheduled chief feed dispatches

  Scenario: Missed worker heartbeats trigger automatic failover to standby chief worker
    Given primary chief worker "worker-primary-01" has missed 3 consecutive heartbeat signals
    When ChiefFeedWorkflow checks chief worker cluster health
    Then the workflow marks "worker-primary-01" as "UNHEALTHY"
    And promotes standby worker "worker-standby-02" to active worker
    And emits outbox event "evt.plt.feed.worker_failover_triggered.v1"

  @negative
  Scenario: Normal heartbeat updates maintain primary worker assignment
    Given primary chief worker "worker-primary-01" sends a valid heartbeat within 60 seconds
    When ChiefFeedWorkflow checks chief worker cluster health
    Then the workflow maintains active assignment for "worker-primary-01"
    And zero failover events are emitted
