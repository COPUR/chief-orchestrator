@PLT-171 @UC-PLT-67 @PLT-FS-18 @PLT-F111
Feature: Golden Principles Line-by-Line Traceability Ledger
  Scenario: Traceability ledger covers all 1,539 source lines and detects tampering
    When validate_traceability runs on policy/golden-principles
    Then zero errors are returned and missing or unmapped normative lines are rejected fail-closed
