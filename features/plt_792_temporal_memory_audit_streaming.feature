@PLT-792 @UC-PLT-792 @PLT-FS-792 @PLT-F-792
Feature: Validate Temporal memory bounds and stream intake audit logs
  Scenario: Temporal server memory bounds are valid
    Given the Temporal deployment configuration defines container and history-cache memory limits
    When the memory bounds validator runs
    Then valid limits are accepted
    And missing or inconsistent limits are reported as violations

  Scenario: Audit log reader stays within memory bound
    Given the intake audit log grows large
    When the audit reader scans recent records
    Then it streams line-by-line without loading the entire file into memory
    And memory stays flat

  Scenario: Audit hash chain remains verifiable
    Given an existing audit log written by the current code
    When a new record is appended and the chain is verified
    Then existing and new records verify
    And a tampered record is detected
