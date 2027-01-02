@PLT-759 @UC-PLT-BACKLOG @PLT-FS-BACKLOG @PLT-F-759 @mvp-1 @regression
Feature: Dispatch-time suppression and coalescing of pre-approved duplicate Tier 3 disk-emergency orders

  Scenario: Pre-approved 98.6% to 95.4% duplicate disk-emergency order is coalesced at dispatch selection while real work dispatches
    Given a prior "Agent-host disk emergency: tier 3 cleanup ran" order was already dispatched
    And pre-approved order "PLT-759" reports "Tier 3 emergency cleanup ran on the agent-host. Disk used 98.6% before, 95.4% after. Runners paused until below 90%." alongside an approved feature order
    When ChiefFeed selects the next approved order for family "PLT"
    Then duplicate emergency order "PLT-759" is suppressed and recorded in the dispatch coalescing ledger
    And the next approved feature order is selected for dispatch instead

  Scenario: Batch reconciliation sweep coalesces all queued duplicate emergency orders in Temporal while keeping primary or released orders
    Given multiple pre-approved "Agent-host disk emergency: tier 3 cleanup ran" orders sit in intake with no prior dispatch
    When the Temporal dispatch-coalescing sweep runs across the intake directory
    Then the earliest primary order remains eligible while all follow-on duplicate emergency orders coalesce into one ledger

  Scenario: Invalid coalescer configuration or malformed disk-emergency percentage telemetry fails closed
    Given invalid dispatch-coalescer environment settings or an emergency order with out-of-range disk percentages
    When configuration validation or emergency order parsing executes
    Then validation fails closed with an explicit error and mutates no ledger files

  Scenario: Re-running dispatch selection or reconciliation on already-coalesced 98.6% to 95.4% order is idempotent
    Given duplicate emergency order "PLT-759" was already recorded in the dispatch coalescing ledger
    When ChiefFeed order selection and Temporal reconciliation run again
    Then the coalescing ledger and audit chain remain duplicate-free with zero extra files written
