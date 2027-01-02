@PLT-171 @UC-PLT-67 @PLT-FS-18 @PLT-F110
Feature: Golden Principles Gate A and Gate B Enforcement
  Scenario: Open BLOCKER findings turn Gate A and Gate B red while clean PRs pass green
    When evaluate_gate runs on violating and clean Java changes
    Then violating PRs return status red with formatted [SEVERITY][RULE-ID] file:line findings and clean PRs return green
