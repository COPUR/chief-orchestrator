@ORCH-13 @UC-ORCH-BACKLOG @ORCH-FS-BACKLOG @ORCH-F-13 @kaneo-backlog
Feature: Seeded production-scale synthetic data generators per product family
  As the owner of the ORCH backlog
  I want Kaneo card ORCH-13 delivered as specified
  So that the queued card leaves the backlog with verified behaviour

  @happy
  Scenario: ORCH-13 is implemented as described
    Given the repository COPUR/chief-orchestrator at main
    When the change for "Seeded production-scale synthetic data generators per product family" is applied
    Then the acceptance checks for ORCH-13 pass and a pull request to main is opened

  Scenario: Same family and seed produce identical production-scale datasets
    Given a product family and a seed
    When the generator runs twice with the same seed
    Then it produces identical datasets at production scale (millions of records)

  Scenario: Generated dataset exhibits realistic cardinality, child fan-out, skewed hot keys, and zero PII
    Given a generated dataset
    When it is inspected
    Then it has realistic cardinality, child-record fan-out and skewed hot keys
    And it contains no real customer data

  Scenario: Lifecycle events delete generated datasets from disk in bounded containers
    Given the dataset is no longer needed
    When its lifecycle event fires (suite finished, PR closed)
    Then it is deleted by the lifecycle cleanup, not left on disk

  @negative
  Scenario: Invalid or incomplete input for ORCH-13 fails closed
    Given an input that violates the rules of "Seeded production-scale synthetic data generators per product family"
    When the change handles that input
    Then it is rejected with an explicit error and no partial state is written

  @idempotency
  Scenario: Re-running ORCH-13 does not duplicate effects
    Given the change for ORCH-13 was already applied
    When the same operation runs again
    Then the result is unchanged and no duplicate record, file or pull request is created
