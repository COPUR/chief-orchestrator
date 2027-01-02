@PLT-295 @UC-PLT-BACKLOG @PLT-FS-BACKLOG @PLT-F-295 @mvp-1 @regression
Feature: Kaneo backlog conversion guard and coalescing for Tier 3 agent-host disk emergency notices

  Scenario: Follow-on 97.9% to 97.6% Tier 3 disk emergency card coalesces onto existing primary order without new draft
    Given an earlier "Agent-host disk emergency: tier 3 cleanup ran" order already exists in intake
    And a queued Kaneo card reports "Tier 3 emergency cleanup ran on the agent-host. Disk used 97.9% before, 97.6% after. Runners paused until below 90%."
    When Kaneo backlog conversion runs for family "PLT"
    Then the duplicate emergency card is coalesced onto the primary incident ledger with zero new order files written
    And normal feature backlog cards continue converting within the family pending cap

  Scenario: Active Tier 3 disk-emergency hold halts backlog-to-order conversion until runners unpause below 90%
    Given the configured Tier 3 disk-emergency hold file is present while disk usage remains above 90%
    When Kaneo backlog conversion runs for queued family cards
    Then conversion returns status "paused_disk_emergency" and writes zero order or companion card files

  Scenario: Malformed disk-emergency telemetry or invalid emergency guard configuration fails closed
    Given invalid backlog emergency configuration values or a disk-emergency card with out-of-range percentage readings
    When configuration loading or telemetry parsing runs
    Then validation fails closed with an explicit error and writes no partial state

  Scenario: Re-running backlog conversion on already-coalesced 97.9% to 97.6% card is idempotent
    Given the 97.9% to 97.6% disk-emergency card was already coalesced onto the incident ledger
    When Kaneo backlog conversion runs again with the same queued cards
    Then the coalesced ledger record is unchanged with zero duplicate entries or order files created
