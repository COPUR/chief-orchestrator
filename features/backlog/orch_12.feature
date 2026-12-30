@ORCH-12 @UC-ORCH-BACKLOG @ORCH-FS-BACKLOG @ORCH-F-12 @kaneo-backlog
Feature: Per-endpoint I/O budget test harness
  As the owner of the ORCH backlog
  I want Kaneo card ORCH-12 delivered as specified
  So that the queued card leaves the backlog with verified behaviour

  @happy
  Scenario: ORCH-12 is implemented as described
    Given the repository COPUR/chief-orchestrator at main
    When the change for "Per-endpoint I/O budget test harness" is applied
    Then the acceptance checks for ORCH-12 pass and a pull request to main is opened

  Scenario: Endpoint integration test counts DB, file, network I/O and latency on a seeded mid-size dataset and fails on breach
    Given an endpoint with a declared budget for database queries, file calls, network calls and latency
    When its integration test runs against a seeded mid-size dataset
    Then the test counts queries with a datasource proxy or ORM statistics and counts file and network calls
    And the test fails when any budget is exceeded, even if functional tests are green

  Scenario: Budget values load from the single config loader or versioned budget file rather than hardcoded test literals
    Given a budget value
    When it is read
    Then it comes from the single config loader or a versioned budget file, not a hardcoded test value

  Scenario: Pull request raising an I/O budget without written justification is rejected
    Given a pull request that raises a budget
    When it is reviewed
    Then it must contain a written justification, otherwise it is rejected

  @negative
  Scenario: Invalid or incomplete input for ORCH-12 fails closed
    Given an input that violates the rules of "Per-endpoint I/O budget test harness"
    When the change handles that input
    Then it is rejected with an explicit error and no partial state is written

  @idempotency
  Scenario: Re-running ORCH-12 does not duplicate effects
    Given the change for ORCH-12 was already applied
    When the same operation runs again
    Then the result is unchanged and no duplicate record, file or pull request is created
