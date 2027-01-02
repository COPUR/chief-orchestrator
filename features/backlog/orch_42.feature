@ORCH-42 @UC-ORCH-BACKLOG @ORCH-FS-BACKLOG @ORCH-F-42 @kaneo-backlog
Feature: Evidence pack for the cloud anonymization and rented training runs (DM-SOV 8/14)
  As the accountable data-sovereignty owner
  I want an audited, hash-chained evidence pack derived strictly from actual run records, train logs, upload scripts, and EL-86/EL-122 artifacts across all six mandatory controls
  So that every control is marked "evidenced" or "not_evidenced" strictly from verifiable proof and published articles or reports are gated so they update only where concrete evidence exists

  @happy @journey @evidence-pack
  Scenario: Evidence pack evaluates all six cloud-anonymization controls from real run records and gates article updates strictly on evidenced controls
    Given cloud anonymization evidence pack configuration loaded exclusively through the single configuration loader
    And an authenticated lead or orchestrator actor authorized for "cloud.evidence.record"
    And historical EL-86 cloud-masking records and post-hardening rented L4 run records with verifiable artifact hashes
    When the cloud anonymization evidence pack workflow and evaluator run
    Then all six required controls ("secret_file_exclusion", "exact_uploaded_file_list", "transport_security", "runtime_teardown", "no_data_left_behind", "owner_only_access") are recorded with explicit "evidenced" or "not_evidenced" status and concrete source citations
    And article update eligibility marks each control true if and only if its status is "evidenced", refusing unproven claims
    And a masked, hash-chained local evidence pack and audit trail are persisted alongside the committed evidence pack report

  @negative @fail-closed
  Scenario: Fabricated evidence status, missing required control, unproven article claim, or invalid SHA-256 fails closed
    Given an evidence pack input missing one of the six required controls, marking a control "evidenced" without verifiable proof artifacts, or proposing an article claim for a "not_evidenced" control
    When the cloud anonymization evidence evaluator or article-claim gate runs
    Then it fails closed with an explicit CloudAnonymizationEvidenceError and writes zero partial pack or audit state

  @security @rbac @single-loader @io-budget
  Scenario: RBAC, single-loader configuration validation, tamper detection, and zero-network I/O budget gates are enforced
    Given unprivileged actors, invalid single-loader "cloud_anonymization_evidence" configuration, tampered audit chain lines, or an exceeded I/O budget
    When cloud anonymization evidence pack recording, verification, article gating, or configuration loading runs
    Then unauthorized actors, unsafe policy values, tampered hash chains, and I/O budget overruns fail closed

  @idempotency
  Scenario: Re-running the same cloud anonymization evidence pack evaluation is deterministic and idempotent
    Given a recorded cloud anonymization evidence pack for a pack identifier and verified control records
    When the same cloud anonymization evidence pack evaluation runs again with identical inputs
    Then it returns "idempotent_replay" true with the original "pack_sha256" and appends zero duplicate files or audit entries
