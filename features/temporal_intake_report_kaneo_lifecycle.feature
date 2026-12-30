@PLT-742 @UC-PLT-742 @PLT-FS-742 @PLT-F-742
Feature: Rebase PR #175 (Temporal-native owner intake, truthful status report, Kaneo lifecycle) on main
  Scenario: Clean rebase onto current main
    Given PR #175 conflicts with current main
    When the branch is rebased onto origin/main
    Then zero merge conflicts remain and recent main routing/debt changes are intact
    And PR #175 shows mergeable clean

  Scenario: All tests and coverage pass
    Given the rebased branch is tested locally
    When unit, BDD, and security checks run
    Then all tests pass with coverage >= 85% and zero skipped or weakened tests
    And Gate B checks are green

  Scenario: No duplicate PR created
    Given PR #175 is already open
    When the rebased commits are pushed to the existing branch
    Then PR #175 is updated in place
    And no duplicate PR is opened
