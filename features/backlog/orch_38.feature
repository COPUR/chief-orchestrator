@ORCH-38 @UC-ORCH-BACKLOG @ORCH-FS-BACKLOG @ORCH-F-38 @kaneo-backlog
Feature: Isolated rented runtime, approved region, and owner-only access gate (DM-SOV 4/14)
  As the accountable data-sovereignty owner
  I want every rented decision-model runtime verified against a configured access policy for dedicated runtime isolation, approved region residency, owner-only sharing, and strong MFA authentication
  So that any non-compliant or unverified rented runtime blocks execution fail-closed before data or training workloads touch it

  @happy @runtime-sovereignty @check-script
  Scenario: Compliant dedicated rented runtime in an approved region with owner-only access and MFA authorizes execution
    Given a rented runtime access policy loaded exclusively from the single configuration loader
    And a runtime attestation snapshot for a dedicated project in an approved region with sharing set to owner_only and strong MFA verified
    When the runtime sovereignty check script and verification gate evaluate the runtime
    Then the runtime check passes within the configured I/O budget
    And the verification authorization is recorded in the hash-chained audit log

  @negative @region-sharing-mfa-isolation
  Scenario: Unapproved region, non-owner sharing, missing MFA, or shared non-dedicated runtime blocks the run fail-closed
    Given a rented runtime snapshot that violates approved region residency, owner_only sharing, MFA verification, strong authentication method, or dedicated isolation
    When the runtime sovereignty check evaluates the snapshot
    Then the run is blocked fail-closed with an explicit structured reason code
    And a refusal record is appended to the hash-chained audit log with zero partial runtime execution

  @negative @training-and-cli-blocked
  Scenario: Rented training execution and check CLI block fail-closed when runtime sovereignty verification fails
    Given a rented training job and the runtime sovereignty check CLI bin/check-runtime-sovereignty.py
    When runtime sovereignty policy verification fails or the attestation snapshot is missing or malformed
    Then the check script exits non-zero without starting any training session and blocks the run

  @security @rbac @single-loader @io-budget
  Scenario: RBAC, single-loader policy validation, and I/O budget gates are enforced
    Given unprivileged actors, invalid single-loader runtime sovereignty configuration, or an exceeded I/O budget
    When runtime sovereignty verification or configuration loading runs
    Then unauthorized actors, unsafe policy values, and I/O budget overruns fail closed

  @idempotency
  Scenario: Re-running runtime sovereignty verification on an unchanged compliant runtime is idempotent
    Given a rented runtime snapshot for a run that was already verified and authorized
    When the runtime sovereignty check runs again for the same run and attestation digest
    Then it returns the same attestation digest with idempotent_replay true and does not duplicate authorization audit entries
