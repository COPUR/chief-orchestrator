@UC-PLT-77 @PLT-FS-28 @PLT-F122 @RULE-CONC-04 @RULE-CONC-05 @RULE-REDIS-01
Feature: Distributed lock with monotonic fencing tokens and ttl/3 renewal
  As the platform orchestrator
  I want Redis-backed TTL locks with monotonic fencing tokens and owner-safe release/renewal
  So that concurrent workers never corrupt approvals, worktrees, family slots, Kaneo status, or order files.

  Scenario: Exclusive acquisition, monotonic fencing after crash, and stale token rejection
    Given a password-protected Redis backend
    When multiple workers race for a resource or a stale holder attempts a fenced write
    Then exactly one wins, expired locks increment fencing tokens, and stale tokens raise StaleToken

  Scenario: Wiring in vm_dispatch, kaneo_assign, and intake.bridge serialises mutations and fails closed
    Given locks enabled in orchestrator config
    When dispatch_vm_chief_order, KaneoClient.set_status, or draft_order_for_card runs
    Then each holds its resource lock with ttl/3 renewal and fails closed if busy or unavailable
