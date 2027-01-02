@PLT-128 @UC-PLT-BACKLOG @PLT-FS-BACKLOG @PLT-F-128 @UC-PLT-50 @PLT-FS-08 @PLT-F63 @kaneo-backlog
Feature: Daily tribe status standup coordination, 4-line WIP reply routing, MCP health & PR blocker summary, and idempotent session recording (PLT-128)
  As the orchestrator and platform owner
  I want weekday tribe standup ceremonies (starting with the 2026-12-09 EV PnC Tribe standup) to validate 4-line squad status updates, route replies to each squad's active WIP card (or the standup card when WIP is empty), track the 24 agent MCP containers, assign-only orchestrator ownership checks, and open PR blockers, and persist standup session records idempotently
  So that every active squad reports verifiable PR/SHA evidence without fabricating decisions or self-closing cards to Done, and re-running the ceremony never duplicates replies or session records.

  @happy @standup-coordination @wip-routing
  Scenario: Valid 4-line squad replies route to WIP cards or the standup card and the 2026-12-09 operational snapshot produces a deterministic tribe summary
    Given the single config loader provides "daily_tribe_standup_env" for "PLT-128" with board "PLT", 24 expected MCP containers across ports 7100..7124, assign-only role "orchestrator-assign", and workflow pattern "/plt/daily-tribe-standup/program-docs-governance/mvp-1/squad-status-ceremony/v01/record-daily-standup"
    And active squad "security-agent" submits a 4-line standup reply for WIP card "SEC-2" using its own MCP identity "kaneo-security" while idle squad "telemetry-agent" submits a 4-line reply with no WIP card
    And the 2026-12-09 operational snapshot reports 24/24 healthy MCP containers, 6/6 assign-only ownership checks passing, and the open PR blocker table (including draft/do-not-merge flags)
    When "validate_and_route_squad_reply" and "evaluate_tribe_standup_snapshot" process the ceremony
    Then "security-agent" routes to "wip_card:SEC-2", "telemetry-agent" routes to "standup_card:PLT-128", MCP health and assign-only checks pass, draft/do-not-merge PRs are held from merge, and a deterministic markdown standup digest is emitted

  @negative @fail-closed
  Scenario: Missing 4-line fields, cross-squad MCP spoofing, self-moving a card to Done, weekend ceremony date, unhealthy MCP containers, over-privileged assign role, or disabled policy fails closed
    Given the PLT-128 daily tribe standup policy is active
    When "validate_and_route_squad_reply" receives an incomplete reply missing any of the 4 required lines, a mismatched MCP identity, a request to move a card directly to "Done", or a disabled policy, or "evaluate_tribe_standup_snapshot" detects down MCP containers, a weekend date, or an assign role carrying write/admin permissions
    Then validation fails closed with explicit violation codes and writes zero partial records to the standup session store

  @idempotency
  Scenario: Recording the same weekday standup session and squad replies twice produces zero duplicate entries and byte-identical session state
    Given a "TribeStandupSessionStore" with ceremony "2026-12-09" and squad replies already recorded
    When the identical session snapshot and squad replies are recorded a second time
    Then the store returns "duplicate=true" with zero duplicate session or reply entries

  @documentation @anonymity
  Scenario: Canonical PLT-128 daily tribe standup dossier passes completeness and strict anonymity checks
    Given the canonical dossier "docs/adoption/plt-128-daily-tribe-standup-2026-12-09.md"
    When "validate_daily_tribe_standup_markdown" checks required ceremony sections, 4-line format, 24 MCP health check, assign-only role, PR blocker summary, workflow ID "/plt/daily-tribe-standup/program-docs-governance/mvp-1/squad-status-ceremony/v01/record-daily-standup", and personal-identity hygiene
    Then validation succeeds with zero missing sections and zero personal identity leaks
