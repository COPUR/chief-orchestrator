@ORCH-43 @UC-ORCH-BACKLOG @ORCH-FS-BACKLOG @ORCH-F-43 @kaneo-backlog
Feature: Federated two-country sovereignty target design note, roadmap guard, and stop-order gate (DM-SOV 9/14)
  As the accountable data-sovereignty owner
  I want a machine-validated design note for federated scaling across two active-active country subsidiaries (Türkiye and the UAE)
  So that every sovereignty control from shared open-weight Qwen3.5-9B to local regulator audit is specified, every section is strictly marked roadmap with nothing claimed as running, and live rollout stays blocked under the stop-order gate until owner lift approval

  @happy @journey @design-note @roadmap-only
  Scenario: Two-country federated design note verifies all sovereignty controls for Türkiye and UAE subsidiaries and stores deterministic evidence
    Given federated two-country design configuration loaded exclusively through the single configuration loader with roadmap_only and deployment_stop_order_active enabled
    And an authenticated lead or orchestrator actor authorized for "federated.design.evaluate"
    And the canonical two-country design specification covering TR and AE active-active pairs, shared open-weight Qwen3.5-9B, in-country anonymized LoRA training, adapter-only four-eyes signed manifest transfer, group FedAvg, redistribution, per-country local adapters, per-country and group locked eval with keep-or-revert, per-country keys, per-country audit store and Accountable human, and local regulator audit
    When the Temporal federated two-country design verification workflow executes
    Then every required architecture component passes validation with status "roadmap" and zero claims that the federated target is running
    And a tamper-evident SHA-256 design pack and hash-chained local audit record are stored within the zero-network I/O budget

  @negative @fail-closed @roadmap-guard @sovereignty-invariant
  Scenario: Claiming the federated target is running, allowing raw-data cross-border egress, omitting four-eyes approval, sharing keys across countries, or omitting Accountable humans fails closed
    Given a design specification that claims any component is running in production, enables raw-data cross-border transfer, disables signed manifest or four-eyes approval, shares cryptographic keys across TR and AE, omits locked eval or keep-or-revert, assigns a non-human Accountable, or omits local regulator audit
    When federated two-country design validation runs
    Then it fails closed with an explicit FederatedTwoCountryDesignError and writes zero partial design packs or audit entries

  @stop-order @rbac @single-loader @io-budget
  Scenario: Live rollout remains blocked by the governance stop-order gate until explicit owner lift approval, and RBAC, tamper detection, and I/O budgets fail closed
    Given a verified roadmap-only federated two-country design pack while deployment_stop_order_active is true and allow_live_deployment is false
    When an actor attempts live rollout authorization before the owner lifts the stop order, uses self-approval or a stale digest, lacks RBAC permission, tampers with stored artifacts, or breaches the I/O budget
    Then every unauthorized or unsafe action fails closed with an explicit error

  @idempotency
  Scenario: Re-evaluating the federated two-country design specification for the same design identifier is deterministic and idempotent
    Given a completed and stored federated two-country design pack
    When the same design identifier is evaluated again with identical design specification
    Then it returns "idempotent_replay" true with the identical "design_sha256" and appends zero duplicate files or audit entries
