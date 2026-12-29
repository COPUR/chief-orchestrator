@UC-PLT-144 @PLT-FS-95 @PLT-F194 @PLT-274 @RULE-GOV-05
Feature: Autonomous fail-closed model and effort routing golden rule

  Background:
    Given the orchestrator runs autonomously without any external bot in the loop
    And the routing table has cited public benchmark pillar scores with confidence shrink parameters
    And routing state is persisted in Temporal workflow state, visibility search attributes, and the append-only agent_economics ledger without Redis

  @happy @full-attributes
  Scenario: S4 security card receives a higher capability tier than an S1 card with full attributes persisted
    Given an S1 documentation card "PLT-901" with no risk flags
    And an S4 reviewer card "PLT-902" with risk flag "security"
    When the pre-dispatch RoutingDecisionWorkflow evaluates both cards
    Then "PLT-902" is assigned a strictly higher capability tier than "PLT-901"
    And both decisions select the cheapest provider-agnostic model clearing quality_floor with maximum Q per cost_per_step
    And Temporal workflow state and memo for "PLT-901" and "PLT-902" store all required attributes including thinking_mode, thinking_budget, temperature, max_output_tokens, context_window, latency, rate_limit_remaining, tool_use, provider_available, Q, floor, estimated_cost_per_step, and rationale
    And Temporal search attributes RoutingTier, RoutingModel, RoutingBand, RoutingEffort, and RoutingThinking are populated for both workflows
    And the append-only agent_economics ledger records one metadata entry per dispatch with prompt_sha256 and zero prompt body or PII

  @negative @fail-closed
  Scenario: Dispatch is refused fail-closed when no routing decision exists
    Given a card "PLT-903" has no routing decision record in Temporal workflow state or visibility
    When the dispatcher attempts to launch an agent for "PLT-903"
    Then dispatch is refused fail-closed with a missing-routing-decision error
    And no silent fallback to "low" effort occurs

  @negative @fail-closed @attributes
  Scenario: Dispatch is refused fail-closed when a required routing attribute is missing or invalid
    Given a routing decision for card "PLT-904" is missing "thinking_budget" or has an invalid "max_output_tokens"
    When the pre-dispatch validator checks the routing decision
    Then dispatch is refused fail-closed with an invalid-routing-attribute error
    And no agent process is spawned

  @negative @fail-closed @temporal-visibility
  Scenario: Dispatch is refused fail-closed when Temporal routing visibility is unavailable
    Given Temporal routing visibility is unreachable
    When the pre-dispatch check attempts to read routing state for card "PLT-905"
    Then dispatch is refused fail-closed with a temporal-visibility-unavailable error
    And no silent default to "low" effort is used

  @happy @escalation
  Scenario: Rework escalation steps up one tier via workflow signal/update and green completion de-escalates
    Given card "PLT-906" is routed at tier "T2" in RoutingDecisionWorkflow state
    When card "PLT-906" receives an escalation signal or update after 2 failed sound-input rounds
    Then routing escalates to tier "T3" and updates Temporal workflow state, search attributes, and ledger
    When card "PLT-906" receives a green completion signal
    Then the workflow marks status finished, de-escalates the next routing baseline, and preserves carry-over memo fields

  @happy @dispatcher
  Scenario: Dispatcher passes chosen model and effort to agent invocation without silent low fallback
    Given card "PLT-907" has a valid routing decision with model "model-pro" and effort "high"
    When vm_dispatch invokes agy_dispatch for "PLT-907"
    Then AGY_MODEL is set to "model-pro" and AGY_EFFORT is set to "high"
    And the invocation arguments honour both model and effort

  @happy @schedule
  Scenario: Periodic routing-reconcile schedule idempotently reconciles queued and running tasks via Temporal visibility and ledger
    Given the Temporal Schedule "routing-reconcile" is registered every 15m with overlap policy SKIP
    And queued card "PLT-908" has no routing decision while running card "PLT-909" has 2 REQUEST_CHANGES verdicts
    When "routing-reconcile" executes twice consecutively
    Then "PLT-908" receives a valid routing decision in Temporal visibility and ledger
    And "PLT-909" escalates one tier exactly once across both runs

  @happy @recalibration
  Scenario: Nightly recalibration respects sample threshold and raises drift alarm
    Given the agent_economics ledger contains 22 measured jobs for model "model-a" band "S2" with 18% cost-per-step drift
    And only 7 measured jobs for model "model-b" band "S3"
    When the local nightly recalibration job runs over the 7-14 day window
    Then "model-a" band "S2" replaces its public benchmark anchor and emits a cost-per-step drift alarm
    And "model-b" band "S3" keeps its benchmark anchor and is reported as thin

  @happy @telemetry
  Scenario: 15-minute status report and daily Turkish summary render top summary and per-run detail lines from Temporal visibility and ledger only
    Given active Temporal visibility routing records and append-only ledger records exist for completed, running, and fail-closed refused dispatches in the window
    And config defaults specify a different unused model and effort
    When the orchestrator generates the 15-minute status report and the daily Turkish summary for 09:00 UTC+4
    Then both reports open with a top summary of agent counts by effort, model, family, role, running vs finished, and fail-closed refusals
    And both reports list every agent run in the window on its own line with role-based agent name, family, card, model, provider, effort, thinking mode and budget, temperature, max output tokens, context window used, tier, rework round, duration, tokens/units, estimated cost, and status
    And zero values are inferred from config defaults and zero personal names or host paths appear

  @governance @ci-gate
  Scenario: Golden Principles v4.0 ADD-ONLY CI gate passes for RULE-GOV-05
    Given RULE-GOV-05 and DEC-16 are appended to the canonical v4.0 golden-principles files without Redis
    When the golden-principles integrity gate runs
    Then RULE-GOV-05 is indexed as BLOCKER with valid SOURCES.sha256
    And zero existing v4.0 lines are modified, merged, or dropped

  @happy @adapter @fail-closed
  Scenario: Provider adapter resolves logical model profile to concrete agy model ID and validates supported efforts fail-closed
    Given config/routing-table.yaml maps each logical tier profile to a concrete agy model ID and supported_efforts list
    And tier T3 maps logical profile "role-tier-3-strong" to a thinking-capable concrete model supporting effort "high"
    When vm_dispatch invokes agy_dispatch for a routed card with logical profile "role-tier-3-strong" and effort "high"
    Then AGY_MODEL is set to the resolved concrete agy model ID and AGY_EFFORT is set to "high"
    And the routing decision record retains logical model "role-tier-3-strong" alongside concrete_model
    When vm_dispatch receives an unmapped logical profile or an effort not in supported_efforts
    Then dispatch fails closed with zero subprocess invocations, never defaults effort, and logs a structured routing refusal
