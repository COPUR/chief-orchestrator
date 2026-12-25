@UC-PLT-71 @PLT-FS-22 @PLT-F116 @RULE-GATE-01 @RULE-GATE-02 @RULE-GOV-04
Feature: Multi-language PR test-integrity diff scan and external owner-approved exceptions
  As the platform orchestrator
  I want every PR diff scanned for deleted tests, new skip markers, lowered coverage thresholds,
  added coverage exclusions, weakened assertions, and self-approved ADRs
  So that no PR can weaken tests or coverage floors without an external read-only owner exception.

  Scenario: Clean multi-language PR adding tests and assertions is GREEN
    Given a PR adding tests and assertions across Python, Java, JS/TS, and Go
    When scan_git_diff and tdd_gate evaluate the PR
    Then test_integrity is GREEN with zero findings

  Scenario: Deleted test files/methods, new skips, lowered thresholds, exclusions, or weakened assertions keep gate RED
    Given a PR deleting tests, adding skip/xfail/Disabled/t.Skip markers, lowering coverage thresholds, adding ignore pragmas, or weakening assertions
    When scan_git_diff evaluates the PR
    Then test_integrity is RED with BLOCKER findings

  Scenario: Self-approved ADR in PR is rejected; external read-only owner-approved ADR waives exact hit
    Given a PR with an ADR file and an external read-only owner exception matching file, category, repo, PR, SHA, and ADR hash
    When scan_git_diff and tdd_gate evaluate the PR
    Then only the exact matching hit is waived while unapproved or writable exception sources fail closed
