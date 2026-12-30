@PLT-744 @UC-PLT-744 @PLT-FS-744 @PLT-F-744
Feature: Trivy vulnerability DB preflight guard, single-flight bootstrap, and fail-fast classification
  As the owner
  I want a single-flight Trivy DB preflight guard with fail-fast classification on current main
  So that security scans never thrash concurrent DB downloads or retry non-retryable scanner failures

  Scenario: Single-flight Trivy DB bootstrap
    Given multiple workers invoke Trivy preflight concurrently on a cold cache
    When the preflight guard runs
    Then only one worker downloads the DB while peers wait on the lock
    And no DB corruption occurs

  Scenario: Fail-fast on non-retryable scanner errors
    Given Trivy fails due to corrupt DB or missing binary
    When the error classifier evaluates the exit code and stderr
    Then the error is marked non-retryable and recorded as structured debt
    And no wasteful retry loop runs

  Scenario: Healthy cached DB proceeds immediately
    Given a fresh Trivy DB exists in cache
    When preflight runs
    Then it passes without re-downloading
    And the security scan executes normally
