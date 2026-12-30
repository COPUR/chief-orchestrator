@UC-PLT-145 @PLT-FS-96 @PLT-F195 @PLT-275
Feature: Non-blocking Gate A and Gate B with debt carry-forward, Temporal-native escalation, and Gate A heartbeat offloading

  Background:
    Given the orchestrator uses Temporal-native primitives only with zero new dependencies and no external bot in the loop
    And Gate A and Gate B record non-security findings as DEBT without idling the family

  @UC-PLT-145 @PLT-FS-96 @PLT-F195 @p0 @gates @debt
  Scenario: Gate A and Gate B store non-security findings as DEBT, attach Debt to clear under 1500 chars to next order, and verify clearance
    Given Gate A or Gate B records a non-security finding for family "DEN" repo "COPUR/daily-ev-news-agent"
    When the DEBT record is persisted in the debt ledger store
    Then the family continues running without blocking
    And the next order for "DEN" attaches open debt IDs under a "Debt to clear" section capped at 1500 characters
    And when the next PR clears those debt IDs, Gate B verifies clearance and marks the debt records cleared

  @UC-PLT-145 @PLT-FS-96 @PLT-F195 @p0 @security @blocker
  Scenario: Security BLOCKER refuses main merge and routes a P0 fix while the family continues other work
    Given a PR has a Security BLOCKER finding (secrets detected or critical CVE)
    When Gate B evaluates the PR
    Then merge to main is refused and a P0 security fix task is routed immediately
    And the family remains active on other unblocked cards

  @UC-PLT-145 @PLT-FS-96 @PLT-F195 @p0 @escalation @redraft
  Scenario: Sound failure or timeout escalates tier via Temporal child workflow while bad or unmapped input triggers BA redraft without idling the family
    Given a family run fails or times out with a sound specification
    When Temporal-native FailureRecoveryWorkflow runs
    Then it invokes a child workflow to escalate the capability tier and keeps the family active
    And when a failure stems from bad or unmapped input it triggers BA redraft via config/ba-choreography-refs.yaml and Kaneo

  @UC-PLT-145 @PLT-FS-96 @PLT-F195 @p0 @routing @debt-escalation
  Scenario: Coding floor enforces thinking and non-empty Debt to clear uplifts tier by at least +1 with full telemetry
    Given config/routing-table.yaml enforces thinking and reasoning for coding roles
    And an order carries a non-empty "Debt to clear" list of debt IDs
    When compute_routing_decision evaluates the order
    Then the selected tier is at least +1 above the base tier with thinking enabled, effort above low, and non-empty rationale
    And debt_escalation=true, debt_ids, and tier_uplift are logged in routing decision, memo/search attributes, ledger, and Telegram summary with debt count and age

  @UC-PLT-145 @PLT-FS-96 @PLT-F195 @p0 @gate-a @heartbeat
  Scenario: Gate A offloads synchronous provider checklist and remediation via asyncio.to_thread with activity heartbeats
    Given execute_gate_a runs a synchronous provider checklist and remediation step
    When the Temporal Gate A activity executes
    Then synchronous calls run on worker threads via asyncio.to_thread and emit activity.heartbeat signals without blocking the event loop
