@ORCH-41 @UC-ORCH-BACKLOG @ORCH-FS-BACKLOG @ORCH-F-41 @kaneo-backlog
Feature: On-premise decision-model training sizing, cost study, and owner go/no-go gate (DM-SOV 7/14)
  As the accountable data-sovereignty owner
  I want on-premise decision-model training evaluated using deterministic formulas and strictly measured figures, producing a hash-verified go/no-go proposal with zero installation until explicit owner approval
  So that we plan long-term zero-egress on-premise training rigorously without guesswork, unapproved spend, or unauthorized installation

  @happy @journey @sizing-and-cost
  Scenario: Sizing and cost study computes VRAM, TCO, and break-even from measured figures and records an owner go/no-go proposal without installing anything
    Given on-premise training evaluation configured exclusively through the single configuration loader with "allow_install" disabled by default
    And an authenticated lead or orchestrator actor authorized for "onprem.training.propose"
    And strictly measured workload and cost figures backed by concrete provenance references
    When the on-premise training sizing and cost study runs through the Temporal activity and proposal engine
    Then deterministic formulas compute required VRAM, headroom, monthly energy kWh, monthly on-premise OpEx, monthly rented cost, TCO, and break-even months
    And a hash-chained local go/no-go proposal is persisted with "zero_external_egress" true and "install_authorized" false
    And the committed study document exists with formulas, measured baseline tables, and owner decision options while performing zero installation

  @negative @fail-closed
  Scenario: Unmeasured figures, missing provenance, invalid bounds, or unapproved installation attempts fail closed
    Given a sizing or cost input marked "estimated" or missing provenance, or an installation check without verified owner approval
    When the on-premise training evaluator or installation gate runs
    Then it fails closed with an explicit OnPremTrainingError and writes zero partial proposal or installation state

  @security @rbac @single-loader @io-budget
  Scenario: RBAC, single-loader configuration validation, no-self-approval, and zero-network I/O budget gates are enforced
    Given unprivileged actors, invalid single-loader "on_prem_training" configuration, self-approval attempts, or an exceeded I/O budget
    When on-premise training evaluation, proposal recording, installation gating, or configuration loading runs
    Then unauthorized actors, unsafe policy values, self-approvals, and I/O budget overruns fail closed

  @idempotency
  Scenario: Re-running the same sizing and cost study is deterministic and idempotent
    Given a recorded on-premise training go/no-go proposal for a study identifier and measured inputs
    When the same sizing and cost study runs again with identical measured inputs
    Then it returns "idempotent_replay" true with the original "proposal_sha256" and appends zero duplicate files or audit entries
