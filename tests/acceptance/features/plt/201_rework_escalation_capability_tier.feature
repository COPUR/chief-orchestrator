@UC-PLT-141 @PLT-FS-92 @PLT-F191 @PLT-259
Feature: Rework-escalation rule with per-dispatch capability tier, native and visible in Temporal
  As the owner operating the platform orchestrator
  I want per-dispatch capability tiers and native Temporal rework-escalation branching
  So that sound-input gate failures route up to a more capable tier and unsound inputs are refined before re-dispatch

  @p0 @tier @default
  Scenario: Enqueue with no tier or effort field dispatches at the current default
    Given a chief enqueue payload with no capability tier or effort field
    When the orchestrator prepares the dispatch invocation
    Then it preserves the default dispatch behavior without mutating shared defaults

  @p0 @tier @plumbing
  Scenario: Enqueue with a capability tier carries it through to the dispatch activity
    Given a chief enqueue payload carrying capability tier "elevated"
    When the chief workflow forwards the item to the dispatch activity
    Then the dispatch activity receives tier "elevated" and passes it as a per-invocation env/arg

  @p0 @tier @provider-agnostic
  Scenario: Tier resolution is role-based and provider-agnostic with zero vendor model names in config
    Given a role-to-tier mapping and provider adapter
    When resolving capability tiers for roles
    Then committed configuration contains zero vendor model names

  @p0 @escalation @route-up
  Scenario: Merge-gate failure with sound input routes up to the next more capable tier
    Given a merge-gate failure where the input order and spec are sound at tier "standard"
    When the rework-escalation rule evaluates the failure
    Then it routes up to tier "elevated" and never retries the same tier

  @p0 @escalation @refine-order
  Scenario: Merge-gate failure caused by unsound input re-authors the order before re-dispatch
    Given a merge-gate failure caused by an unsound input order or spec
    When the rework-escalation rule evaluates the failure
    Then it selects the "refine_order" branch before any re-dispatch

  @p0 @temporal @visibility @idempotency
  Scenario: Rework round, input soundness, capability tier, and idempotent signals are native in Temporal
    Given a ReworkEscalationWorkflow running in Temporal namespace "agentops"
    When rework signals arrive for sound-input route-up, unsound-input refine-order, and a duplicate attempt key
    Then rework_round, input_soundness, capability_tier, and branch are recorded in workflow state and search attributes
    And the duplicate attempt key is an idempotent replay that does not start a second run

  @p0 @golden-rule @gates
  Scenario: Golden-principles RULE-GOV-04 is indexed, traced, and enforced at Gate A, Gate B, and CI
    Given RULE-GOV-04 is registered in the rules index, module, traceability.csv, and SOURCES.sha256
    When a rework attempt retries the same tier on a sound-input gate failure
    Then Gate A, Gate B, and CI fail with a BLOCKER finding for RULE-GOV-04
