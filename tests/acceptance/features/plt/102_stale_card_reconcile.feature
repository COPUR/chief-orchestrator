@PLT-169 @UC-PLT-65 @PLT-FS-16 @PLT-F102
Feature: Stale-Card Reconciliation
  As the platform orchestrator
  I want stale cards already landed on main or with closed sources reconciled automatically
  So that the board stays accurate without closing cards lacking proof.

  Scenario: Close card when work is already on target repo main with commit or PR link
    Given a card whose work is already merged on target repo main with commit URL
    When stale-card reconcile runs
    Then the card is marked closed with verifiable evidence and a Kaneo comment

  Scenario: Close card when source issue or PR is closed with closed-source ref
    Given a card whose upstream source is closed with a closed-source reference
    When stale-card reconcile runs
    Then the card is marked closed with the closed-source ref on Kaneo

  Scenario: Never close card without verifiable evidence
    Given a card claimed stale with no commit, PR link, or closed-source ref
    When stale-card reconcile runs
    Then the card remains open and reconcile rejects the close

  Scenario: Record reconciliation outcome on Kaneo
    Given a valid stale-card close
    When reconcile completes
    Then a structured Kaneo comment is appended with the evidence link
