@ORCH-46 @UC-ORCH-BACKLOG @ORCH-FS-BACKLOG @ORCH-F-46 @kaneo-backlog
Feature: Group and country RACI governance for the federated decision-model target (DM-SOV 12/14)
  As the accountable data-sovereignty owner
  I want a verified RACI matrix covering group-level and per-country federated decision-model responsibilities
  So that every row assigns exactly one human Accountable per country and at group level, the model is never Accountable, and article use is blocked until explicit owner review

  @happy @journey @raci @human-accountable
  Scenario: Federated RACI matrix verifies human Accountable on every group and country row with zero model accountability and stores local evidence
    Given federated RACI governance configuration loaded exclusively through the single configuration loader with owner_review_status "pending_owner_review" and allow_article_use disabled
    And an authenticated lead or orchestrator actor authorized for "federated.raci.evaluate"
    And the canonical federated target RACI matrix covering "GROUP" and country partitions "AE" and "TR"
    When the Temporal federated target RACI verification workflow executes
    Then every row across "GROUP", "AE", and "TR" has exactly one human Accountable matching that row's scope and at least one Responsible actor
    And model and automation actors have zero Accountable assignments across the entire RACI chart
    And a tamper-evident RACI evidence pack, Markdown chart, and hash-chained local audit record are stored within the zero-network I/O budget

  @negative @fail-closed @model-never-accountable @scope-alignment
  Scenario: Assigning a model or disguised non-human as Accountable, omitting or duplicating Accountable, or omitting a country or group scope fails closed
    Given a RACI candidate where a model or automation actor is marked Accountable, a model is disguised as human, a row has zero or multiple Accountable actors, a country row assigns a foreign or group Accountable, or a required country scope is missing
    When federated RACI validation executes
    Then it fails closed with an explicit FederatedRaciError and writes zero partial RACI packs or audit entries

  @owner-review-gate @article-use @rbac @single-loader
  Scenario: Article use of the federated RACI chart is blocked until explicit human owner review matching the verified RACI SHA-256 digest
    Given a verified federated RACI pack stored locally while owner_review_status is "pending_owner_review"
    When an actor attempts to authorize article use before owner review, with self-approval, with a model reviewer, or with a mismatched RACI digest
    Then article use fails closed with FederatedRaciError and only succeeds after single-loader owner review enablement plus a matching human owner sign-off

  @idempotency
  Scenario: Re-evaluating the federated RACI matrix for the same pack identifier and rows is deterministic and idempotent
    Given a verified federated target RACI pack persisted locally
    When the same pack identifier is evaluated again with identical stakeholders and RACI rows
    Then it returns "idempotent_replay" true with the identical "raci_sha256" and appends zero duplicate files or audit entries
