@ORCH-9 @UC-ORCH-BACKLOG @ORCH-FS-BACKLOG @ORCH-F-9 @kaneo-backlog
Feature: ADR for scale and volume testing as a mandatory quality gate
  As the PLT orchestrator chief
  I want ADR-0023 "Scale and volume testing as a mandatory quality gate" added to the orchestrator ADR folder and indexed in docs/architecture/adr/README.md
  So that all four layers of scale and volume testing are governed as an accepted architectural decision without changing production source code

  @happy @adr @docs-only
  Scenario: Scale and volume testing ADR is added with next free number 0023, Accepted status, and 2026-12-13 date
    Given the orchestrator ADR folder "docs/architecture/adr/" whose existing index ends at decision 22
    When the orchestrator chief publishes "docs/architecture/adr/ADR-0023-scale-and-volume-testing.md" and updates "docs/architecture/adr/README.md"
    Then the ADR carries title "Scale and volume testing as a mandatory quality gate", status "Accepted", and date "2026-12-13"
    And the ADR contains "Context" documenting the past production banking cache-management incident, "Decision" detailing all four enforcement layers, and "Consequences"
    And the PR leaves production code under "src/" untouched and passes all architecture docs checks

  @negative @fail-closed
  Scenario: Incomplete ADR missing status, date, production incident context, any of the four layers, consequences, or leaking PII fails closed
    Given a candidate scale-and-volume-testing ADR document that omits Status Accepted, date "2026-12-13", the past production incident, one of the four layers, or Consequences, or leaks a personal email or host path
    When the ADR completeness validator evaluates that document
    Then validation fails closed with explicit diagnostic errors and writes zero partial files

  @idempotency
  Scenario: Re-running the ADR and architecture docs validation is deterministic and side-effect free
    Given "docs/architecture/adr/ADR-0023-scale-and-volume-testing.md" and "docs/architecture/adr/README.md" are already committed
    When the ADR completeness validator and docs checks run repeatedly
    Then every run returns an identical passing result without duplicating ADR entries or modifying repository files
