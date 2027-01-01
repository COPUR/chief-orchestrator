@ORCH-47 @UC-ORCH-BACKLOG @ORCH-FS-BACKLOG @ORCH-F-47 @kaneo-backlog
Feature: Technical figure as-is / to-be pair review, renumbering, caption budget, and roadmap gate (DM-SOV 13/14)
  As the accountable data-sovereignty owner
  I want drafted to-be technical figures for Figure 2 (deployment), Figure 5 (training pipeline), and Figure 6 (promotion gates) governed by an auditable publication decision, consistent sequential renumbering, a 250-character caption ceiling, and mandatory roadmap labelling
  So that technical articles either preserve stable as-is numbering without churn or publish consistently renumbered as-is / to-be pairs where every target-state figure is explicitly marked roadmap

  @happy @journey @retain-as-is
  Scenario: Default review retains stable as-is numbering for Figures 2, 5, and 6 while archiving roadmap-marked to-be drafts
    Given technical figure pair governance loaded exclusively through the single configuration loader
    And an authenticated lead or orchestrator actor authorized for "diagram.pairs.review"
    And reviewed as-is figures 1 through 6 alongside drafted to-be pairs for Figure 2 ("deployment"), Figure 5 ("training_pipeline"), and Figure 6 ("promotion_gates")
    When the Temporal technical figure pairs review workflow runs with decision "retain_as_is_only"
    Then the published figure manifest preserves contiguous 1 through 6 numbering without renumbering churn
    And all three drafted to-be pairs are recorded as reviewed, deferred ("applied" false), and marked "roadmap" with captions at most 250 characters
    And a masked, SHA-256 tamper-evident decision record and hash-chained local audit entry are persisted within the zero-network I/O budget

  @happy @journey @publish-pairs
  Scenario: Owner-approved publication applies to-be pairs with consistent 1..9 renumbering, <=250-char captions, and roadmap markers
    Given owner approval is enabled in single-loader configuration for applying to-be technical figure pairs
    And an authenticated lead actor submits the six as-is figures and the three roadmap-marked to-be drafts for "deployment", "training_pipeline", and "promotion_gates"
    When the Temporal technical figure pairs review workflow runs with decision "publish_as_is_to_be_pairs"
    Then the published manifest renumbers all nine figures contiguously from 1 through 9 with each to-be figure paired immediately after its corresponding as-is figure
    And every published caption is at most 250 characters and every applied to-be figure carries explicit "roadmap" lifecycle metadata and caption labelling

  @negative @fail-closed
  Scenario: Unapproved publication, missing required figure draft, inconsistent numbering, overlong caption, or unmarked roadmap draft fails closed
    Given figure review inputs that apply to-be drafts without owner approval, omit Figure 2/5/6, break contiguous numbering, exceed 250 caption characters, omit roadmap markers on a to-be draft, or claim a to-be draft is live in production
    When the technical figure pairs evaluator validates the submission
    Then it fails closed with an explicit TechnicalFigurePairsError and writes zero partial decision files or audit entries

  @security @rbac @single-loader @io-budget
  Scenario: RBAC, single-loader configuration invariants, tamper detection, and zero-network I/O budgets are enforced
    Given unprivileged callers, invalid single-loader "technical_figure_pairs" settings, tampered decision or audit records, or an exceeded I/O budget
    When configuration loading, figure pair review, record retrieval, or audit chain verification runs
    Then unauthorized actors, weakened caption or approval rules, tampered records, and I/O budget breaches fail closed

  @idempotency
  Scenario: Re-running the same technical figure pairs review is deterministic and idempotent
    Given a completed technical figure pairs review stored locally for a review identifier
    When the same review identifier runs again with identical decision and figure inputs
    Then it returns "idempotent_replay" true with the original "record_sha256" and appends zero duplicate files or audit entries
