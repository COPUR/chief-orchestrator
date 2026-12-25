@PLT-169 @UC-PLT-65 @PLT-FS-16 @PLT-F103
Feature: Daily Turkish Telegram Human-Decision List
  As Ali
  I want at most one short Turkish Telegram message per day listing only human-decision items
  So that I am never spammed with automated Gate A/B approvals.

  Scenario: Send short Turkish human-decision list once daily
    Given human-decision item PLT-12 (PO/counsel sign-off) and automated Gate A items
    When the daily Telegram notifier runs
    Then a short Turkish message containing only PLT-12 is sent via telegram.env config

  Scenario: Exclude non-human-decision items from the Telegram list
    Given a mix of automated Gate A cards and PO sign-off cards
    When the daily message is formatted
    Then automated Gate A cards are excluded

  Scenario: Enforce at-most-once-daily delivery
    Given the daily human-decision message was already sent today
    When the notifier runs a second time on the same day
    Then no duplicate Telegram message is sent

  Scenario: Skip sending when there are no human-decision items
    Given zero pending human-decision items
    When the daily Telegram notifier runs
    Then no message is sent
