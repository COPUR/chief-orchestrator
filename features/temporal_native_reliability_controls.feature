@PLT-751 @UC-PLT-751 @PLT-FS-751 @PLT-F-751
Feature: Consolidated Temporal-native reliability controls (versioning, stale-lock, heartbeat, throttling)
  Scenario: AST guard catches unversioned workflow replay breaks
    Given a PR modifies a Temporal workflow signature without a patch guard
    When the AST determinism check runs
    Then it flags the breaking change with exact file and symbol
    And safe patched changes pass

  Scenario: Stale feed lock is reclaimed cleanly
    Given a feed lock lease exceeds 300 seconds with no live holder
    When the recovery check runs
    Then the stale lock is reclaimed and logged
    And valid active locks are untouched

  Scenario: Per-family concurrency caps at 3 in FIFO order
    Given 5 workflows are queued for one family
    When the throttling scheduler evaluates capacity
    Then at most 3 execute concurrently and the remaining 2 stay queued in FIFO order
    And no workflow is dropped

  Scenario: Heartbeat failover and dead-letter quarantine protect family feeds
    Given a chief worker misses heartbeats for more than 60 seconds or receives a malformed spec
    When the reliability controls run
    Then standby failover is triggered idempotently without duplicate storms
    And malformed specs are quarantined with structured metadata
