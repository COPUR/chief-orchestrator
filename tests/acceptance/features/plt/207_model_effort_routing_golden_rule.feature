@UC-PLT-144 @PLT-FS-95 @PLT-F194 @PLT-274 @RULE-GOV-05
Feature: Autonomous fail-closed model and effort routing golden rule

  Background:
    Given the orchestrator runs autonomously without any external bot in the loop
    And the routing table has cited public benchmark pillar scores with confidence shrink parameters
    And Redis is configured via the existing orchestrator configuration

  @happy @full-attributes
  Scenario: S4 security card receives a higher capability tier than an S1 card with full attributes persisted
    Given an S1 documentation card "PLT-901" with no risk flags
    And an S4 reviewer card "PLT-902" with risk flag "security"
    When the pre-dispatch RoutingDecisionWorkflow evaluates both cards
    Then "PLT-902" is assigned a strictly higher capability tier than "PLT-901"
    And both decisions select the cheapest provider-agnostic model clearing quality_floor with maximum Q per cost_per_step
    And Redis keys "routing:PLT-901" and "routing:PLT-902" store all required attributes including thinking_mode, thinking_budget, temperature, max_output_tokens, context_window, latency, rate_limit_remaining, tool_use, provider_available, Q, floor, estimated_cost_per_step, and rationale
    And Temporal search attributes RoutingTier, RoutingModel, and RoutingBand are populated for both workflows
    And the append-only agent_economics ledger records one metadata entry per dispatch with prompt_sha256 and zero prompt body or PII

  @negative @fail-closed
  Scenario: Dispatch is refused fail-closed when no routing decision exists
    Given a card "PLT-903" has no routing decision record in Temporal or Redis
    When the dispatcher attempts to launch an agent for "PLT-903"
    Then dispatch is refused fail-closed with a missing-routing-decision error
    And no silent fallback to "low" effort occurs

  @negative @fail-closed @attributes
  Scenario: Dispatch is refused fail-closed when a required routing attribute is missing or invalid
    Given a routing decision for card "PLT-904" is missing "thinking_budget" or has an invalid "max_output_tokens"
    When the pre-dispatch validator checks the routing decision
    Then dispatch is refused fail-closed with an invalid-routing-attribute error
    And no agent process is spawned

  @negative @fail-closed @redis
  Scenario: Dispatch is refused fail-closed when Redis is unavailable
    Given the Redis store is unreachable
    When the pre-dispatch workflow attempts to persist routing state for card "PLT-905"
    Then dispatch is refused fail-closed with a redis-unavailable error
    And no silent default to "low" effort is used

  @happy @escalation
  Scenario: Rework escalation steps up one tier and green completion de-escalates and cleans up Redis
    Given card "PLT-906" is routed at tier "T2" and persisted in Redis key "routing:PLT-906"
    When card "PLT-906" records 2 failed sound-input rounds
    Then routing escalates to tier "T3" and updates Redis key "routing:PLT-906" and Temporal search attributes
    When card "PLT-906" completes with a green result
    Then the next routing baseline de-escalates
    And Redis key "routing:PLT-906" is deleted or expired on task completion

  @happy @dispatcher
  Scenario: Dispatcher passes chosen model and effort to agent invocation without silent low fallback
    Given card "PLT-907" has a valid routing decision with model "model-pro" and effort "high"
    When vm_dispatch invokes agy_dispatch for "PLT-907"
    Then AGY_MODEL is set to "model-pro" and AGY_EFFORT is set to "high"
    And the invocation arguments honour both model and effort

  @happy @schedule
  Scenario: Periodic routing-reconcile schedule idempotently reconciles queued and running tasks
    Given the Temporal Schedule "routing-reconcile" is registered every 15m with overlap policy SKIP
    And queued card "PLT-908" has no routing decision while running card "PLT-909" has 2 REQUEST_CHANGES verdicts
    When "routing-reconcile" executes twice consecutively
    Then "PLT-908" receives a valid routing decision in Redis and Temporal
    And "PLT-909" escalates one tier exactly once across both runs

  @happy @recalibration
  Scenario: Nightly recalibration respects sample threshold and raises drift alarm
    Given the agent_economics ledger contains 22 measured jobs for model "model-a" band "S2" with 18% cost-per-step drift
    And only 7 measured jobs for model "model-b" band "S3"
    When the local nightly recalibration job runs over the 7-14 day window
    Then "model-a" band "S2" replaces its public benchmark anchor and emits a cost-per-step drift alarm
    And "model-b" band "S3" keeps its benchmark anchor and is reported as thin

  @happy @telemetry
  Scenario: 15-minute status report and daily Turkish summary render top summary and per-run detail lines from Redis and ledger only
    Given active Redis routing keys and append-only ledger records exist for completed, running, and fail-closed refused dispatches in the window
    And config defaults specify a different unused model and effort
    When the orchestrator generates the 15-minute status report and the daily Turkish summary for 09:00 UTC+4
    Then both reports open with a top summary of agent counts by effort, model, family, role, running vs finished, and fail-closed refusals
    And both reports list every agent run in the window on its own line with role-based agent name, family, card, model, provider, effort, thinking mode and budget, temperature, max output tokens, context window used, tier, rework round, duration, tokens/units, estimated cost, and status
    And zero values are inferred from config defaults and zero personal names or host paths appear

  @governance @ci-gate
  Scenario: Golden Principles v4.0 ADD-ONLY CI gate passes for RULE-GOV-05
    Given RULE-GOV-05 and DEC-16 are appended to the canonical v4.0 golden-principles files
    When the golden-principles integrity gate runs
    Then RULE-GOV-05 is indexed as BLOCKER with valid SOURCES.sha256
    And zero existing v4.0 lines are modified, merged, or dropped
