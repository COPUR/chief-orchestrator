@PLT-745 @UC-PLT-745 @PLT-FS-745 @PLT-F-745
Feature: Mask local file paths and raw exception traces in Telegram bridge error replies
  As the owner
  I want the Telegram bridge to scrub local file paths, hostnames, and raw tracebacks from error messages before sending them
  So that anonymity is never breached on exceptions

  Scenario: Absolute paths in exceptions are scrubbed
    Given an internal exception contains a local filesystem path
    When the bridge formats the error reply
    Then the outgoing message replaces paths with redacted placeholders
    And no host username or directory appears

  Scenario: Secrets remain masked alongside paths
    Given an exception contains both a bearer token and a file path
    When the egress sanitizer runs
    Then both the token and the path are redacted
    And the user receives a concise logical error summary

  Scenario: Normal non-error replies pass through intact
    Given a clean assistant response has no sensitive paths or secrets
    When the sanitizer runs
    Then the message content is preserved unchanged
    And formatting remains valid
