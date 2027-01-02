@ORCH-39 @UC-ORCH-BACKLOG @ORCH-FS-BACKLOG @ORCH-F-39 @kaneo-backlog
Feature: Automatic runtime teardown with verified zero-file deletion and local evidence (DM-SOV 5/14)
  As the accountable data-sovereignty owner
  I want every rented decision-model runtime session and temporary staging workspace torn down automatically in a deterministic Temporal workflow finally step with post-run zero-remaining-file verification and locally persisted hash-chained evidence
  So that no dataset, model staging copy, or live rented session ever remains behind after a run succeeds or fails

  @happy @temporal-finally @verified-deletion
  Scenario: Temporal workflow tears down runtime and staging storage in finally, verifies zero remaining files, and saves evidence locally
    Given a rented runtime session and temporary staging workspace configured exclusively through the single loader
    When SovereignEphemeralRunWorkflow executes the workload and reaches its finally teardown and post-run check steps
    Then the rented runtime session is stopped and all temporary files are wiped
    And the post-run verification check lists zero remaining files on remote runtime and local temporary staging
    And a signed hash-chained deletion evidence receipt is saved locally within the configured I/O budget

  @negative @failure-still-tears-down
  Scenario: Workload failure still executes automatic teardown and verified deletion in the Temporal workflow finally block
    Given a rented runtime session whose workload activity fails mid-execution
    When SovereignEphemeralRunWorkflow catches the failure and runs its finally teardown and post-run verification steps
    Then the rented runtime session is torn down, temporary files are wiped, zero remaining files are verified, and local teardown evidence records the workload failure before propagating the failure

  @negative @residual-files-fail-closed
  Scenario: Residual remote or local files after teardown fail closed with explicit evidence
    Given a rented runtime or temporary staging directory where one or more files survive teardown
    When post-run deletion verification runs
    Then verification fails closed with RuntimeDeletionIncompleteError listing the residual count and masked relative paths
    And a deletion_verification_failed record is saved locally to the hash-chained audit log

  @security @rbac @single-loader @io-budget
  Scenario: RBAC, single-loader teardown policy validation, and I/O budget gates are enforced
    Given unprivileged actors, invalid single-loader runtime_teardown configuration, or an exceeded I/O budget
    When runtime teardown, post-run deletion verification, or configuration loading runs
    Then unauthorized actors, unsafe policy values, and I/O budget overruns fail closed

  @idempotency
  Scenario: Re-running teardown and deletion verification for an already torn-down run is idempotent
    Given a run whose runtime session and temporary storage were already torn down and verified with zero remaining files
    When teardown and post-run deletion verification run again for the same run_id
    Then zero remaining files are confirmed with idempotent_replay true and no duplicate evidence receipt or audit authorization record is written
