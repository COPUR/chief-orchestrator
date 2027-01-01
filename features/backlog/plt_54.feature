@PLT-54 @OPS-RULES @UC-PLT-BACKLOG @PLT-FS-BACKLOG @PLT-F-54
Feature: EV PnC Tribe Agent Operating Rules Policy Engine (OPS-RULES / PLT-54)
  In order to enforce disciplined, auditable, pull-based agent work across every EV PnC repository and Kaneo board
  As the Product Owner of the PLT backlog
  I want a deterministic OPS-RULES policy engine and canonical operating-rules specification enforcing card-tagged branches and PRs, pull-based WIP caps, restricted Done transitions, mandatory PR+SHA evidence before In Review, zero direct main pushes, and human gates on the DEC board

  Background:
    Given the canonical OPS-RULES specification at "docs/adoption/ops-rules-ev-pnc-tribe.md"
    And Twelve-Factor OPS-RULES settings loaded exclusively through "src/orchestrator/config.py"

  @happy @ops-rules-valid
  Scenario: Valid squad agent transition to In Review with card tag, WIP within cap, and PR URL plus 40-char head SHA passes
    Given a squad agent holding 1 card in progress under the configured WIP limit of 2
    When the agent requests transition from "In Progress" to "In Review" for card "PLT-54" on branch "feat/plt_54-backlog" with PR "https://github.com/COPUR/chief-orchestrator/pull/288" and head SHA "0123456789abcdef0123456789abcdef01234567"
    Then the OPS-RULES evaluation passes with zero violations and records normalized evidence

  @happy @ops-rules-cicd-done @dec-routing
  Scenario: Only cicd-agent or product-owner can move a merged card to Done and undecidable questions route to DEC
    When actor role "cicd-agent" moves card "PLT-54" to "Done" with merged PR evidence and green CI
    Then the Done transition is permitted
    When a squad agent flags an undecidable legal, contract, or production item with a DEC card reference
    Then the card transitions cleanly to "Decision Needed" linked to the DEC board

  @negative @fail-closed
  Scenario: Missing card, missing branch/title tag, WIP overflow, squad agent closing to Done, missing PR+SHA, direct main push, or undecidable item without DEC card fails closed
    When an OPS-RULES transition violates any of the six hard rules
    Then evaluation fails closed with an explicit violation code and permits zero state mutation

  @idempotency
  Scenario: Re-evaluating identical OPS-RULES transition inputs and policy document validation is deterministic and side-effect free
    When the OPS-RULES evaluator and markdown policy validator execute repeatedly on identical inputs
    Then every run returns identical verdicts and violation lists without mutating files
