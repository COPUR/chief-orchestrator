@PLT-748 @UC-PLT-748 @PLT-FS-748 @PLT-F-748
Feature: Revised Temporal family namespace registry, search-attribute verification, and cutover
  As the owner
  I want each product family's workflows isolated in its own Temporal namespace with verified search attributes and change-only polling
  So that family workloads no longer crowd the shared agentops namespace

  Scenario: Family resolves to dedicated Temporal namespace
    Given a family is enabled for namespace cutover
    When a workflow is started for that family
    Then it targets the family's dedicated namespace with verified search attributes
    And agentops is not used for that family

  Scenario: Fail closed when search attributes are missing
    Given a target namespace lacks required routing search attributes
    When the preflight verifier runs
    Then cutover refuses activation and records actionable debt
    And existing workflows remain unaffected

  Scenario: Change-only intake polling skips idle scans
    Given intake directory contents have not changed since last poll
    When the intake poll activity executes
    Then it short-circuits without re-parsing unchanged files
    And polling overhead stays minimal
