@PLT-60 @FIX-MAIN-PLT @UC-PLT-BACKLOG @PLT-FS-BACKLOG @PLT-F-60 @UC-PLT-42 @PLT-FS-07 @PLT-F90 @kaneo-backlog
Feature: DEC-governed retro-review and remediation gate for unreviewed main commits across 4 PLT repositories
  As the platform owner
  I want the 2026-12-02 unreviewed direct main commits across EV_PNC_docs, EV_PNC_infra, EV_PNC_infra-modules, and EV_PNC_simulator
  inventoried with full 40-character SHAs and gated behind DEC-41 owner approval
  So that OPS-RULES Rule 5 deviations are transparently audited, zero irreversible revert or exception closure occurs while DEC-41 is Proposed,
  and post-DEC retro-review PR or revert+PR execution is deterministic, idempotent, and never pushes directly to main.

  @happy @inventory @dec-gate
  Scenario: Inventory covers all 4 PLT direct main commits and holds remediation until DEC-41 is Accepted, then authorizes PR-based Option A or Option B
    Given the single config loader provides "plt_main_commit_audit_env" linked to DEC card "DEC-41" with default status "Proposed"
    When "BASELINE_PLT_DIRECT_MAIN_COMMITS" is inspected and "evaluate_remediation" runs while "DEC-41" is "Proposed"
    Then all 4 PLT repositories ("COPUR/EV_PNC_docs", "COPUR/EV_PNC_infra", "COPUR/EV_PNC_infra-modules", "COPUR/EV_PNC_simulator") are present with verified 40-character lowercase hex commit SHAs
    And remediation requests while "DEC-41" is "Proposed" fail closed with "DEC_DECISION_PENDING_HOLD"
    And once "product-owner" sets "DEC-41" to "Accepted" with Option A ("retro_review_pr") or Option B ("revert_and_pr") on a card-tagged feature branch with a GitHub PR URL and 40-character head SHA, "evaluate_remediation" approves execution

  @negative @fail-closed
  Scenario: Direct main push, missing PR or 40-hex SHA, unknown repository or commit SHA, non-approved DEC-41, or disabled policy fails closed
    Given the PLT legacy main-commit audit policy is active for "PLT-60" and "DEC-41"
    When a remediation request targets "main" or "master", omits the card tag or 40-character PR head SHA, targets an unlisted repository or mismatched commit SHA, uses an unaccepted DEC status, or runs under a disabled policy
    Then validation fails closed with explicit violation codes and writes zero partial state to the retro-review ledger

  @idempotency @ledger
  Scenario: Re-recording an identical approved retro-review disposition for one of the 4 PLT commits is idempotent
    Given "DEC-41" is "Accepted" for Option A ("retro_review_pr") and a verified fix/retro-review PR disposition for "COPUR/EV_PNC_simulator" commit "9c46fb9c0408cb901800b66577b52eab841dc7cb" was recorded
    When the identical disposition is submitted a second time to "RetroReviewLedger"
    Then the ledger returns "duplicate" true and "recorded" false without creating a duplicate entry

  @documentation @anonymity
  Scenario: Canonical PLT-60 legacy main-commit inventory and DEC-41 dossier passes completeness and strict anonymity checks
    Given the canonical audit dossier "docs/adoption/plt-60-unreviewed-main-commits-audit.md"
    When the audit markdown validator checks all 4 PLT repositories, 40-character SHAs, "DEC-41" gating, workflow ID "/plt/legacy-commit-inventory/repo-ci-guardrails/mvp-1/plt-retro-review-commits/v01/retro-review-main-commits", and personal-identity hygiene
    Then validation succeeds with zero missing sections and zero personal identity leaks
