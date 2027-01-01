@PLT-55 @UC-PLT-BACKLOG @PLT-FS-BACKLOG @PLT-F-55 @UC-PLT-50 @PLT-FS-08 @PLT-F63 @STATUS-STANDUP @kaneo-backlog
Feature: Daily tribe status standup coordination and 4-line WIP card reply enforcement (2026-12-03 ceremony)
  As the platform owner
  I want the 2026-12-03 EV PnC Tribe status standup ceremony (PLT-55) codified with deterministic 4-line Turkish reply parsing,
  squad-to-MCP routing, WIP-card vs standup-card target verification, evidence checking, and idempotent aggregation
  So that every active squad reports verified progress or explicit "yok"/"bulunamadı" on its own WIP card via its own Kaneo MCP
  without moving cards to Done or fabricating links or owner decisions.

  @happy @routing @ceremony-2026-12-03
  Scenario: Active squads with WIP cards post valid 4-line Turkish standup replies to their WIP cards and WIP-less squads post to PLT-55
    Given the single config loader provides "tribe_standup_env" for standup card "PLT-55" on "2026-12-03" across all 8 EV PnC squads
    When "CON" posts a 4-line Turkish reply via "kaneo-consent" on WIP card "CON-3" with evidence "bulunamadı" and blocker "DEC-29"
    And "PAY" with zero In Progress WIP cards posts a 4-line Turkish reply via "kaneo-payments" on standup card "PLT-55" with evidence "yok"
    And "PLT" posts a 4-line Turkish reply via "kaneo-platform" on WIP card "PLT-7" with a GitHub pull request URL and 40-character lowercase hex SHA
    Then all three replies pass standup validation with zero violations, preserve non-Done status, and route human blockers to the DEC board

  @negative @fail-closed
  Scenario: Cross-squad MCP spoofing, wrong comment target, fabricated evidence without SHA, Done closure, or malformed 4-line format fails closed
    Given standup ceremony policy is active for "PLT-55"
    When a squad posts through another squad's MCP server, posts on the standup card while holding an active WIP card, omits the 40-character SHA on a claimed PR, attempts to transition to "Done", or omits any of the 4 mandatory Turkish lines
    Then validation fails closed with explicit violation codes and records zero partial state in the standup aggregation ledger

  @idempotency @ledger
  Scenario: Re-recording an identical squad standup reply for the same ceremony date and card is idempotent
    Given a valid 4-line standup reply from "CON" on "CON-3" was already recorded for ceremony "2026-12-03"
    When the identical reply is submitted again for ceremony "2026-12-03"
    Then the standup aggregation ledger returns "duplicate" false-write status without creating a second entry or mutating existing records

  @documentation @anonymity
  Scenario: Canonical 2026-12-03 standup record documents all 8 squads, MCP ports 7101-7108, pre-verified baseline, and strict anonymity
    Given the canonical standup governance document "docs/adoption/status-standup-2026-12-03.md"
    When the standup markdown validator checks section completeness, workflow ID "/plt/daily-tribe-standup/program-docs-governance/mvp-1/squad-status-ceremony/v01/record-daily-standup", and personal-identity hygiene
    Then validation succeeds with zero missing squad entries and zero personal identity leaks
