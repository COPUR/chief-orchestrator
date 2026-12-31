@ORCH-36 @UC-ORCH-BACKLOG @ORCH-FS-BACKLOG @ORCH-F-36 @kaneo-backlog
Feature: Four-eyes approval and signed, hashed export manifest gate (DM-SOV 2/14)
  As the accountable data-sovereignty owner
  I want every training or decision-model export upload gated by an HMAC-signed, SHA-256-hashed file manifest approved by the accountable owner with optional four-eyes co-approval
  So that unapproved, unsigned, or tampered data bundles are deterministically refused before upload and every approval or refusal is hash-chain logged

  @happy @signed-manifest @four-eyes
  Scenario: Valid signed and approved export manifest authorizes upload and logs hash-chained audit trail
    Given an anonymized export directory containing safe non-secret training artifacts
    When the accountable lead approves and signs the export manifest with an optional distinct second lead approver
    And the upload gate verifies the signed manifest and per-file SHA-256 digests
    Then the upload is authorized within the configured I/O budget
    And the signed manifest and approval events are recorded in the hash-chained audit log without exposing signing keys

  @negative @missing-or-unapproved
  Scenario: Upload refuses without a valid signed manifest or required four-eyes approval
    Given an export bundle with a missing manifest, wrong signature key, or missing distinct second approver when four-eyes mode is enabled
    When verify_and_gate_upload evaluates the export directory
    Then the upload is refused fail-closed with a structured reason code and an audit refusal record

  @negative @tamper
  Scenario: Tampering with exported files, manifest metadata, or adding unlisted files fails the upload
    Given an export directory with a valid signed and approved manifest
    When any listed file is modified or deleted or an unlisted file is injected after signing
    Then verify_and_gate_upload fails closed on the tamper check and logs the refusal reason

  @security @rbac @io-budget
  Scenario: RBAC, single-loader configuration, secret-file exclusion, and I/O budget gates are enforced
    Given unprivileged actors, secret-looking filenames, or an exceeded I/O read/write budget
    When export manifest creation, signing, or upload verification runs
    Then unauthorized actors, secret files, invalid config values, and I/O budget overruns fail closed

  @idempotency
  Scenario: Re-running upload verification on an unchanged signed export is idempotent
    Given an export bundle whose signed manifest was already verified and authorized for upload
    When verify_and_gate_upload runs again on the unchanged export directory
    Then it returns the same authorization digest with idempotent_replay true and does not duplicate authorization audit entries
