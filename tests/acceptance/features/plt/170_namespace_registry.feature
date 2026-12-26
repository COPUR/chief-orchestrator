@UC-PLT-110 @PLT-FS-61 @PLT-F160
Feature: Family-to-namespace registry, scan-verified search attributes, and Nexus capability test

  Scenario: Registry resolves live families, analyst roles, inactive CBDC, and unused namespaces
    Given the family registry configuration is loaded
    When routing metadata is queried for all chief roles
    Then DEN maps to "fam-den" as live and CBDC maps to "fam-cbdc" as not live
    And PLT, PLT-BA, and BDAT-BA map to "fam-plt" on the PLT queue
    And "fam-agap", "fam-fbx", "fam-xbf", and product-level namespaces stay unused

  Scenario: Test-backed scan frees four unreferenced slots while keeping card workflow attributes
    Given "fam-den" has 30-day retention, zero executions, and 10 keyword search attributes
    And the scan proves 4 slots have zero fam-namespace reads or upserts while the card workflow upserts "Mvp", "Chief", "CardKey", and "CardState"
    When the provisioning check runs twice against "fam-den"
    Then run one frees only those 4 slots, keeps "Mvp", "Chief", "CardKey", and "CardState", and registers "productGroup", "product", "featureset", and "feature"
    And run two performs zero schema mutations

  Scenario: Reclamation fails closed when fewer than four slots are free of fam-namespace usage
    Given "fam-den" is empty and 7 of its 10 keyword slots are read or upserted in fam-namespace code without absence tolerance
    When the provisioning check selects keyword slots to free
    Then the check fails closed and deletes zero search attributes

  Scenario: Provisioning fails closed without deleting attributes if a namespace is non-empty
    Given a target namespace contains 1 execution and all 10 keyword slots are full
    When the provisioning check attempts to reclaim keyword slots
    Then the check fails closed and deletes zero search attributes

  Scenario: Nexus capability test records fallback verdict when callbacks cannot be verified
    Given Temporal server 1.32.2 answers the Nexus endpoint API without verified callback delivery
    When the Nexus capability probe executes between "orch" and "fam-den"
    Then the probe finishes within timeout and records verdict "fallback-start-and-signal"
