@PLT-735 @UC-PLT-735 @PLT-FS-735 @PLT-F735
Feature: Independent verifier writes the Gate B auditor verdict
  As the owner
  I want an independent verifier to re-run checks and write the auditor verdict
  So that production Gate B merges verified PRs without manual help

  Scenario: Verifier writes a signed PASS verdict for a green head
    Given an open pull request whose head passes CI, tests, coverage and test integrity
    When the independent verifier schedule runs
    Then the verifier checks out that exact head in a fresh workspace and runs the repository tests itself
    And it posts one conversation comment with the auditor marker and a signed payload for that head SHA
    And production Gate B reads the verdict and merges the pull request

  Scenario: Failing tests produce a FAIL verdict
    Given an open pull request whose head fails a test suite
    When the independent verifier runs
    Then it posts a signed FAIL verdict for that head SHA
    And Gate B does not merge and records debt for the family

  Scenario: Weakened or deleted tests fail integrity
    Given a pull request deletes a test method or adds a skip marker
    When the independent verifier runs
    Then the verdict has integrity_ok false
    And Gate B does not merge

  Scenario: Forged verdict is rejected
    Given a comment with the auditor marker and a PASS payload whose signature is missing or invalid
    When production Gate B evaluates the pull request
    Then the verdict is treated as missing and the pull request is not merged

  Scenario: Stale verdict is ignored after a new push
    Given a signed PASS verdict for an earlier head SHA
    When a new commit is pushed to the pull request
    Then Gate B ignores the earlier verdict and the verifier verifies the new head

  Scenario: Verdict is idempotent per head
    Given a valid signed verdict already exists for the current head SHA
    When the independent verifier schedule runs again
    Then no duplicate comment is posted

  Scenario: Verifier failure does not stall the pipeline
    Given the verifier runner cannot execute for a repository
    When the independent verifier runs
    Then the failure is recorded as debt and other families continue
