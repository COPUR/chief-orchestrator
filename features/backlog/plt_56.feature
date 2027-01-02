@PLT-56 @UC-PLT-BACKLOG @PLT-FS-BACKLOG @PLT-F-56 @UC-PLT-50 @PLT-FS-08 @PLT-F88 @STANDUP-TEMPLATE @kaneo-backlog
Feature: Weekday daily standup rule and reusable card template (09:00 UTC+3)
  As the platform owner
  I want a deterministic weekday standup card template and creation contract (PLT-56 / UC-PLT-50)
  So that every business day at 09:00 UTC+3 Kai or the product owner opens a single standardized "[STATUS-STANDUP YYYY-MM-DD]" card
  on the PLT board with no-priority without closing the previous day's standup card or duplicating cards on retry.

  @happy @weekday-template
  Scenario: Authorized facilitator generates a weekday standup card from the canonical template with no-priority and leaves prior card open
    Given the single config loader provides "standup_template_env" with board "PLT", time "09:00", timezone "UTC+3", and priority "no-priority"
    When "kai" or "product-owner" requests a standup card for weekday "2026-12-04" while previous card "PLT-55" remains open
    Then a "[STATUS-STANDUP 2026-12-04]" card specification is produced on board "PLT" with priority "no-priority"
    And the template body contains the 4-line Turkish reply format, per-squad MCP instruction, DEC escalation rule, and read-only reply collector command
    And previous standup card "PLT-55" is never closed to "Done"

  @negative @fail-closed
  Scenario: Weekend dates, unauthorized creators, invalid priority, auto-close attempts, or disabled policy fail closed
    Given the standup template policy is active for board "PLT"
    When a request specifies a Saturday or Sunday date, an unauthorized actor role, a priority other than "no-priority", an attempt to close the previous standup card, or a disabled policy
    Then validation fails closed with explicit violation codes and writes zero partial state to the template registry

  @idempotency @registry
  Scenario: Re-running weekday standup card creation for the same date is idempotent
    Given "[STATUS-STANDUP 2026-12-04]" was already created in the standup card registry
    When the same weekday standup card creation runs again for "2026-12-04"
    Then the registry returns "duplicate" true and "created" false without adding a second card entry

  @documentation @anonymity
  Scenario: Canonical daily standup template document passes completeness and strict anonymity checks
    Given the canonical template document "docs/adoption/daily-standup-template.md"
    When the standup template markdown validator checks required sections, workflow ID "/plt/daily-tribe-standup/program-docs-governance/mvp-1/standup-rule-template/v01/create-standup-from-template", and anonymity
    Then validation succeeds with zero missing sections and zero personal identity leaks
