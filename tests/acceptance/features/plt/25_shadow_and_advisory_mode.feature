@PLT-294 @ORCH-27 @UC-PLT-139 @PLT-FS-90 @PLT-F189 @mvp-v2.0 @regression
Feature: Decision pipeline shadow mode record-only advisor and gated promotion to advisory mode
  As the owner governing autonomous decision-LLM rollout
  I want shadow mode to record parallel model advice without affecting deterministic rules and gate advisory promotion behind explicit approval and agreement thresholds
  So that model advice is scored strictly on closed loops without weakening deterministic gates

  Background:
    Given decision_pipeline.shadow_mode and decision_pipeline.advisory_mode default to enabled false in src/orchestrator/config.py
    And RBAC enforces pipeline.shadow and model.promote permissions

  @p0 @happy
  Scenario: Shadow mode records advice without applying it and promotes to advisory mode only when threshold, lead RBAC, and owner approval are met
    Given shadow mode runs in parallel with deterministic rule evaluation
    When model advice is recorded and scored strictly after loops close
    Then shadow_applied and gate_bypassed remain false
    And promotion to advisory mode succeeds only when agreement meets the configured threshold with lead RBAC and owner approval

  @p0 @negative
  Scenario: Timeout or resource errors fall back to rules, gate-loosening proposals are rejected, and unapproved promotions fail closed
    Given the shadow model times out or submits a gate-loosening proposal or promotion lacks approval or threshold
    When shadow evaluation or advisory promotion runs
    Then deterministic rules apply unchanged, gate-loosening proposals are rejected without mutating config, and advisory_enabled stays false
