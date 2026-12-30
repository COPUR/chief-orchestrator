@PLT-790 @UC-PLT-790 @PLT-FS-790 @PLT-F-790 @PLT-749
Feature: Global chief session concurrency cap using Temporal
  As the owner
  I want concurrent chief sessions across all families bounded by one Temporal-native global cap without Redis
  So that the agent host avoids out-of-memory failures and never drops queued family work

  Scenario: Global chief concurrency cap uses Temporal only
    Given active chief sessions reach the configured global cap
    When another family attempts dispatch
    Then the dispatch waits in Temporal without Redis or external brokers
    And no work is dropped

  Scenario: Released session promotes the next waiting dispatch
    Given a dispatch is waiting for a global session slot
    When an active session finishes or fails
    Then the waiting dispatch receives the slot exactly once

  Scenario: Duplicate slot requests are idempotent and excess families wait in FIFO order
    Given the global session cap is full and multiple families queue for slots
    When a duplicate request arrives for an active or queued session and active slots are released
    Then no duplicate slot is consumed and waiting families are promoted in strict FIFO order

  Scenario: Cancelled and timed-out sessions release their slots automatically
    Given an active chief session holds a global slot
    When the session is cancelled or its lease timeout expires
    Then the slot is released and the next waiting dispatch is promoted

  Scenario: Coordinator shuts down cleanly
    Given a running global session coordinator
    When it receives a shutdown signal
    Then it stops cleanly and retains no leaked Temporal timers
