@PLT-278 @UC-PLT-139 @PLT-FS-90 @PLT-F189 @mvp-v2.0 @regression
Feature: Debt-escalated T4 rework routing with Gemini neon xhigh verification
  As the owner operating the PLT delivery stream
  I want debt-carrying family work items to escalate to tier T4 on gemini-4-neon-xhigh with xhigh effort and fail-closed verification
  So that open Gate B debt is cleared reliably without letting unscored legacy orders stall healthy family delivery

  Background:
    Given the routing table enforces Gemini neon and carbon concrete models with tier T4 mapped to "gemini-4-neon-xhigh" and "xhigh" effort
    And the orchestrator uses Temporal-native ChiefFeedWorkflow, ChiefWorkflow, and vm_dispatch with zero new dependencies

  @p0 @happy @debt-escalation
  Scenario: Family work item carrying open Gate B debt escalates to T4 gemini-4-neon-xhigh with xhigh effort
    Given family "PLT" repo "COPUR/chief-orchestrator" has open Gate B debt records in the configured debt store
    And approved order "PLT-278" carries scored complexity band "S3"
    When ChiefFeedWorkflow selects and enqueues "PLT-278" through ChiefWorkflow into vm_dispatch
    Then the routing decision escalates to tier "T4" with concrete model "gemini-4-neon-xhigh", effort "xhigh", thinking mode "on", and debt_escalation true
    And vm_dispatch passes AGY_MODEL "gemini-4-neon-xhigh" and AGY_EFFORT "xhigh" to agy_dispatch.sh
    And the dispatched order carries exactly one "Debt to clear:" section capped at 1500 characters
    And the routing memo and agent_economics ledger record the T4 debt escalation audit entry

  @p0 @boundary @non-debt
  Scenario: Scored family work item with zero open Gate B debt remains on its standard band-mapped tier
    Given family "PLT" repo "COPUR/chief-orchestrator" has zero open Gate B debt records
    And approved order "PLT-278" carries scored complexity band "S3"
    When compute_routing_decision and ChiefFeedWorkflow evaluate "PLT-278"
    Then the work item routes to standard tier "T3" with concrete model "gemini-4-neon-high", effort "high", and debt_escalation false
    And it does not escalate to tier "T4" or model "gemini-4-neon-xhigh"

  @p0 @negative @feed-isolation
  Scenario: Unscored legacy order without band or routing decision is skipped fail-closed without blocking healthy scored orders
    Given family "PLT" repo "COPUR/chief-orchestrator" has open Gate B debt records
    And an approved legacy order "PLT-187" lacks complexity band, capability tier, and routing decision
    And an approved scored order "PLT-278" with band "S3" is waiting in the same intake folder
    When chief_feed_next_approved_order evaluates family "PLT"
    Then "PLT-187" is skipped fail-closed with explicit reason "missing_scored_band" and zero T4 dispatch
    And healthy scored order "PLT-278" is selected and escalated to T4 "gemini-4-neon-xhigh" unblocked in the same tick

  @p0 @verification @gemini-xhigh
  Scenario: Gemini neon xhigh verification approves compliant T4 routing and quarantines repeated verification failures
    Given a T4 debt-escalated routing decision for "PLT-278"
    When verify_t4_gemini_xhigh_routing validates the decision against config/routing-table.yaml
    Then a compliant "gemini-4-neon-xhigh" and "xhigh" decision with thinking enabled passes verification
    And a non-Gemini concrete model, mismatched effort, or disabled thinking fails closed
    And verification failures beyond the configured bounded retry limit mark the item quarantined

  @p0 @idempotency
  Scenario: Repeated feed ticks over already-escalated debt items or already-skipped legacy orders emit zero duplicate dispatches or debt blocks
    Given an approved order already containing a "Debt to clear:" section is evaluated by attach_open_debt_to_approved_order
    And an unscored legacy order "PLT-187" was already skipped on an earlier tick of chief_feed_next_approved_order
    When a subsequent feed tick runs for family "PLT"
    Then the dispatched order contains at most one "Debt to clear:" section strictly within 1500 characters
    And the already-skipped legacy order emits zero duplicate skip ledger entries and zero duplicate T4 dispatches

  @p0 @intake-bridge @xhigh
  Scenario: Intake bridge accepts xhigh effort for T4 rework drafting and rejects invalid or unset efforts fail-closed
    Given the intake bridge validates per-order drafting effort for T4 rework
    When validate_effort receives "xhigh"
    Then it returns "xhigh" cleanly
    And unset, empty, or unknown effort values raise ValueError fail-closed
