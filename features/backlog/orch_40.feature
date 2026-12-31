@ORCH-40 @UC-ORCH-BACKLOG @ORCH-FS-BACKLOG @ORCH-F-40 @kaneo-backlog
Feature: Access and transfer audit logs kept by us in our own append-only AAA audit store (DM-SOV 6/14)
  As the accountable data-sovereignty owner
  I want every rented runtime access, upload, download, and teardown step recorded in our own local append-only hash-chained AAA audit store
  So that every decision-model data-sovereignty run leaves tamper-evident local evidence of who touched what, when, and with which content hash

  @happy @journey @aaa-audit
  Scenario: Full lifecycle journey records access, upload, download, and teardown entries locally with actor, time, and hash
    Given a sovereignty AAA audit store configured exclusively through the single configuration loader
    And an authenticated actor authorized for runtime sovereignty checks, transfers, and teardown
    When a decision-model run executes runtime access verification, masked dataset upload, adapter artifact download, and finally teardown
    Then our local append-only AAA audit store retains ordered entries for "access", "upload", "download", and "teardown"
    And every entry records the authenticated actor, role, UTC timestamp, content or artifact SHA-256 hash, previous entry hash, and entry SHA-256 hash
    And the hash chain and completeness assertion pass within the configured I/O budget

  @negative @fail-closed
  Scenario: Invalid step, missing content hash, broken chain, or incomplete run lifecycle fails closed
    Given an input with an unsupported audit step, malformed SHA-256 content hash, tampered log entry, or missing required step
    When the sovereignty AAA audit store appends, verifies, or asserts run lifecycle completeness
    Then the operation fails closed with an explicit SovereigntyAuditError and writes zero partial or corrupt state

  @security @rbac @single-loader @io-budget
  Scenario: RBAC, single-loader configuration validation, and I/O budget gates are enforced
    Given unprivileged actors, invalid single-loader sovereignty_audit configuration, or an exceeded I/O budget
    When sovereignty AAA audit recording, querying, verification, or configuration loading runs
    Then unauthorized actors, unsafe policy values, and I/O budget overruns fail closed

  @idempotency
  Scenario: Re-recording an identical lifecycle step for the same run is idempotent
    Given a sovereignty AAA audit store that already recorded an "upload" or "download" step for a run and content hash
    When the same lifecycle step is recorded again with the same run_id, step, and content_sha256
    Then the store returns idempotent_replay true with the original entry_sha256 and appends zero duplicate entries
