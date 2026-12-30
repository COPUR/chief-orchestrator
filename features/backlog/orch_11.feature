@ORCH-11 @UC-ORCH-BACKLOG @ORCH-FS-BACKLOG @ORCH-F-11 @kaneo-backlog
Feature: Static I/O rules and architecture tests per stack
  As the owner of the ORCH backlog
  I want Kaneo card ORCH-11 delivered as specified
  So that the queued card leaves the backlog with verified behaviour

  @happy
  Scenario: ORCH-11 is implemented as described
    Given the repository COPUR/chief-orchestrator at main
    When the change for "Static I/O rules and architecture tests per stack" is applied
    Then the acceptance checks for ORCH-11 pass and a pull request to main is opened

  Scenario: File-system scan on a request or hot path blocks with file and line
    Given a pull request that adds a file-system scan on a request or hot path
    When CI runs the static I/O rules
    Then the build fails and names the file and line

  Scenario: Query or remote call in a loop or unbounded result set on a hot path blocks
    Given a pull request that runs a query or remote call inside a loop or loads an unbounded result set on a hot path
    When CI runs the static I/O rules and architecture tests
    Then the build fails

  Scenario: Java architecture tests enforce Java 25 LTS and ArchUnit via single config loader
    Given a Java repository
    When the architecture tests run
    Then they run on Java 25 LTS with ArchUnit and the rules are configured through the single config loader

  Scenario: Existing violations sit in a reviewed baseline while new violations block
    Given an existing repository with current violations
    When the rules are introduced
    Then existing violations are recorded in a reviewed baseline and new violations block

  @negative
  Scenario: Invalid or incomplete input for ORCH-11 fails closed
    Given an input that violates the rules of "Static I/O rules and architecture tests per stack"
    When the change handles that input
    Then it is rejected with an explicit error and no partial state is written

  @idempotency
  Scenario: Re-running ORCH-11 does not duplicate effects
    Given the change for ORCH-11 was already applied
    When the same operation runs again
    Then the result is unchanged and no duplicate record, file or pull request is created
