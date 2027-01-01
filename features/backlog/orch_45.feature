@ORCH-45 @UC-ORCH-BACKLOG @ORCH-FS-BACKLOG @ORCH-F-45 @kaneo-backlog
Feature: Active-active in-country synchronous raw-data replication check (DM-SOV 11/14)
  As the accountable data-sovereignty owner
  I want replication topology declared exclusively in configuration and verified against active-active raw-data replication links per country
  So that synchronous replication of raw data never leaves each country's active-active pair, any out-of-country target fails closed with zero partial state, and tamper-evident local evidence is stored

  @happy @journey @active-active @in-country-replication
  Scenario: Synchronous raw-data replication stays inside each country's configured active-active pair and stores verifiable evidence
    Given active-active country-pair replication topology loaded exclusively through the single configuration loader
    And an authenticated lead, orchestrator, or trainer actor authorized for "replication.sovereignty.check"
    And bidirectional synchronous TLS-encrypted raw-data replication links inside each configured country pair "AE" and "TR"
    When the Temporal active-active in-country replication check workflow executes
    Then every country pair verifies synchronous quorum replication in both directions with zero out-of-country targets
    And a deterministic SHA-256 evidence pack and hash-chained local audit entry are persisted within the zero-network I/O budget

  @negative @fail-closed @cross-country-target @topology-violation
  Scenario: Replication target outside the country, spoofed foreign node or zone, asynchronous mode, or incomplete active-active pair fails closed
    Given a replication observation with a cross-country target, a spoofed domestic label pointing to a foreign or unapproved node or zone, asynchronous replication, disabled TLS, excessive lag, or a missing reverse active-active link
    When the in-country replication check evaluates the replication links
    Then it fails closed with an explicit InCountryReplicationError and writes zero partial evidence files or audit entries

  @security @rbac @single-loader @io-budget
  Scenario: RBAC, single-loader topology invariants, evidence and audit tamper detection, and zero-network I/O budgets fail closed
    Given unprivileged actors, invalid single-loader "in_country_replication" topology configuration, tampered evidence or audit records, or I/O budget overruns
    When configuration loading, replication verification, evidence reading, or audit chain verification executes
    Then unauthorized callers, cross-country topology configs, tampered records, and I/O budget breaches fail closed

  @idempotency
  Scenario: Re-running the in-country replication check for the same check identifier and topology observation is deterministic and idempotent
    Given a completed active-active in-country replication check with stored local evidence
    When the same check identifier executes again with identical replication topology and link observations
    Then it returns "idempotent_replay" true with the identical "evidence_sha256" and appends zero duplicate evidence files or audit entries
