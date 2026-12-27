@UC-PLT-130 @PLT-FS-81 @PLT-F180
Feature: Vulnerability scanner DB preflight validation and single-flight bootstrap

  Scenario: Present and readable vulnerability DB passes preflight and scans offline
    Given the configured vulnerability DB file exists, is non-empty, and is readable
    When PrGateWorkflow executes the security_scan activity
    Then preflight validation succeeds without running DB bootstrap
    And the vulnerability scanner runs once with skip-db-update enabled

  Scenario: Missing or empty vulnerability DB in bootstrap mode initializes once before scanning
    Given security_scan runs in "bootstrap" mode and the configured vulnerability DB is missing or empty
    When PrGateWorkflow executes the security_scan activity
    Then security_scan bootstraps and verifies a non-empty readable vulnerability DB before enabling skip-db-update
    And structured redacted telemetry records reason_code "vuln_db_bootstrapped" with bootstrap_succeeded true

  Scenario: Concurrent scans on a missing vulnerability DB coordinate via single-flight bootstrap
    Given security_scan runs in "bootstrap" mode across "agentops" and "orch" workers sharing an empty DB cache
    When parallel PrGateWorkflow and SecurityProgram runs invoke security_scan simultaneously
    Then single-flight locking executes DB bootstrap once while peer activities await verified DB readiness
    And every concurrent security_scan run completes without retry storms or cache corruption

  Scenario: Missing or empty vulnerability DB in fail-fast mode fails non-retryably on attempt 1
    Given security_scan runs in "fail_fast" mode and the configured vulnerability DB is missing or empty
    When SecurityProgram executes the security_scan activity
    Then security_scan raises a classified non-retryable error on attempt 1 without invoking skip-db-update
    And structured redacted telemetry records reason_code "vuln_db_missing" and owner_action_required true for the "owner"

  Scenario: Unreadable vulnerability DB fails fast on attempt 1 as a non-retryable error
    Given the configured vulnerability DB file or cache directory lacks read permission
    When PrGateWorkflow executes the security_scan activity
    Then security_scan raises a classified non-retryable error on attempt 1 with zero retries
    And structured redacted telemetry records reason_code "vuln_db_unreadable" and owner_action_required true for the "owner"

  Scenario: Preflight and failure telemetry enforces strict anonymity and redaction
    Given a vulnerability DB preflight or bootstrap failure contains raw filesystem paths, usernames, host details, and tokens
    When structured security_scan telemetry is emitted
    Then all paths, usernames, hosts, ports, IPs, and secrets are redacted and stakeholder references say "owner"
