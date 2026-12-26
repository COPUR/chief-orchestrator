@PLT-169 @UC-PLT-65 @PLT-FS-16 @PLT-F98
Feature: Gate A Checklist Automation
  As the platform orchestrator
  I want Gate A to run automatically via the configured gate_a_checker role and spawn subagent_worker for gaps
  So that valid cards are auto-approved without waiting on Ali while invalid cards fail closed.

  Scenario: Passing Gate A auto-approves order and records Kaneo and Ali report
    Given an intake draft with standalone Gherkin, AIDLC I1-I8 evidence, completed dependencies, valid repo, and consistent BA mapping
    When GateAAutomationWorkflow runs Gate A
    Then /etc/agent-host-agents/order-approvals.json records approved_by "orchestrator-gate-a", order_sha256, and approved_at
    And the decision is recorded as a Kaneo comment and in Ali's report

  Scenario: Gate A spawns subagent_worker per gap and passes on retry
    Given an intake draft missing its standalone Gherkin file
    When GateAAutomationWorkflow runs Gate A with bounded retries
    Then subagent_worker is invoked to generate the missing Gherkin file
    And Gate A re-runs the checklist and auto-approves the order

  Scenario: Gate A fails closed after bounded retries
    Given an intake draft with an unresolvable dependency gap
    When GateAAutomationWorkflow exhausts bounded retries
    Then no approval is written to order-approvals.json
    And the blocked reason is recorded on Kaneo and in Ali's report

  Scenario: Gate A refuses to run on separation of duties violation
    Given drafter and gate_a_checker resolve to the same provider and model
    When GateAAutomationWorkflow evaluates Gate A
    Then Gate A refuses with reason "separation_of_duties_violation"
    And no approval is written
