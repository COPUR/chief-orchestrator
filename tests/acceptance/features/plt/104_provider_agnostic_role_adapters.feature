@PLT-169 @UC-PLT-65 @PLT-FS-16 @PLT-F104
Feature: Provider-Agnostic Role Adapters
  As the platform architect
  I want all Gate A roles configured by provider, model, and effort in config/orchestrator.yaml
  So that any frontier or stub model provider can be swapped by config with zero code changes.

  Scenario: Load role configurations from config/orchestrator.yaml
    Given config/orchestrator.yaml defines drafter, gate_a_checker, and subagent_worker roles
    When role configurations are loaded
    Then each role has provider, model, and effort fields

  Scenario: Swap provider in config to stub adapter and pass Gate A
    Given config swaps gate_a_checker to the stub provider adapter
    When GateAAutomationWorkflow runs Gate A
    Then Gate A passes and auto-approves using the stub adapter with zero code changes

  Scenario: Zero hard-coded model or provider names in Gate A logic
    When Gate A source code, prompts, and checklist are scanned
    Then zero hard-coded vendor model or provider names are present

  Scenario: Enforce separation of duties across roles regardless of effort
    Given drafter and gate_a_checker have the same provider and model with different effort
    When separation of duties is checked
    Then Gate A refuses with "separation_of_duties_violation"
