@PLT-305 @ORCH-34 @UC-PLT-139 @PLT-FS-90 @PLT-F189 @mvp-v2.0 @regression
Feature: Feature-flagged 1-chief live pilot with Lead release gate and shadow safety
  As the platform orchestrator
  I want live GUI delivery to remain off by default behind an explicit feature flag and Lead release gate
  So that only the designated pilot chief can run live delivery under resource-gate and halt protections

  Scenario: Live pilot defaults to off and falls back to the container simulator
    Given default orchestrator configuration with live pilot disabled and unreleased
    When delivery is requested for the pilot chief by an authorized orchestrator actor
    Then delivery executes through the container simulator without touching the live GUI or applying shadow advice

  Scenario: Unauthorized role is denied live pilot delivery
    Given a viewer actor lacking gui.deliver permission
    When live pilot delivery is requested
    Then the request is rejected with a permission error

  Scenario: High host load defers live pilot delivery before pausing Docker
    Given live pilot is enabled and Lead-released for the pilot chief
    When the runtime resource probe reports load above the configured ceiling
    Then delivery returns deferred_resources without pausing Docker or touching the live GUI

  Scenario: Non-pilot chief remains isolated on the container simulator
    Given live pilot is enabled and Lead-released for a single designated pilot chief
    When delivery is requested for a different chief
    Then delivery runs in container simulator mode without touching the live GUI

  Scenario: Released live pilot logs delivery evidence and respects halt signals
    Given live pilot is enabled, Lead-released, and within resource limits
    When a pilot delivery completes and a halt signal is later raised
    Then atomic pilot evidence is recorded with zero applied shadow advice and subsequent deliveries return halted
