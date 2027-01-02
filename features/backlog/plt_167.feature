@PLT-167 @UC-PLT-BACKLOG @PLT-FS-BACKLOG @PLT-F-167 @kaneo-backlog
Feature: EV PnC Tribe status standup coordination for 2026-12-25 with 4-line WIP routing, evidence-only reporting, and idempotent session recording (PLT-167)
  As the orchestrator and platform owner
  I want the 2026-12-25 EV PnC Tribe weekday standup ceremony (PLT-167) to validate 4-line squad replies (Tuttuğum kart / Son standup'tan beri yaptığım / Sıradaki / Engel), route active squads to their WIP cards and idle squads to standup card PLT-167, enforce evidence-only reporting ("bulunamadı" / "yok") with zero self-Done transitions, and persist the ceremony idempotently
  So that every EV PnC Tribe squad reports verifiable PR/SHA evidence under [OPS-RULES] without fabricating decisions or duplicating standup records.

  @happy @standup-coordination @wip-routing
  Scenario: Valid 4-line EV PnC Tribe replies for 2026-12-25 route to WIP cards or standup card PLT-167 and produce a deterministic digest
    Given the single config loader provides "daily_tribe_standup_env" for the 2026-12-25 (Friday) EV PnC Tribe standup on card "PLT-167"
    And an active squad holding WIP card "CON-52" submits a 4-line reply with PR link and head SHA via its own MCP identity while an idle squad without WIP submits a 4-line reply with "yok" / "bulunamadı" evidence
    When "validate_and_route_squad_reply" and "TribeStandupSessionStore.record_session" process the 2026-12-25 ceremony
    Then the active squad routes to "wip_card:CON-52", the idle squad routes to "standup_card:PLT-167", and a deterministic markdown digest is recorded

  @negative @fail-closed
  Scenario: Incomplete 4-line reply, cross-squad MCP spoofing, self-Done transition, or weekend ceremony date fails closed
    Given the EV PnC Tribe standup policy is active for "PLT-167"
    When a squad omits any of the 4 required lines, spoofs another squad's MCP identity, attempts to move a card directly to "Done", or submits a weekend ceremony date
    Then validation fails closed with explicit violation codes and writes zero partial state to the session store

  @idempotency
  Scenario: Re-recording the 2026-12-25 PLT-167 standup ceremony and replies produces zero duplicate entries
    Given the 2026-12-25 "PLT-167" standup ceremony and routed squad replies are already persisted in "TribeStandupSessionStore"
    When the identical ceremony snapshot and replies are recorded again
    Then the store returns "duplicate=true" with zero duplicate session or reply entries

  @documentation @anonymity
  Scenario: Canonical PLT-167 2026-12-25 EV PnC Tribe standup dossier passes completeness and strict anonymity checks
    Given the canonical dossier "docs/adoption/plt-167-ev-pnc-tribe-standup-2026-12-25.md"
    When "validate_tribe_standup_ceremony_markdown" checks PLT-167 traceability, 2026-12-25 ceremony date, 4-line format, WIP routing, OPS-RULES no-self-Done rule, and personal-identity hygiene
    Then validation succeeds with zero missing sections and zero personal identity leaks
