@PLT-93 @UC-PLT-52 @PLT-FS-07 @PLT-F65 @mvp-1 @regression @kaneo-backlog
Feature: EV PnC 9-repository >= 85% JaCoCo and go-cover CI coverage gate
  As the platform engineering lead
  I want all 9 EV PnC repositories lacking a coverage gate to enforce >= 85% JaCoCo or go-cover CI thresholds with measured percentage summaries and WIP-max-2 one-PR-per-repo rollout planning
  So that CI fails closed whenever bundle or module coverage drops below 85% while keeping CI free-only and rollout WIP bounded

  Scenario: All 9 EV PnC repositories with >= 85% JaCoCo or go-cover gates and measured summaries pass CI
    Given the 6 Gradle Java 25 EV PnC repositories enforce JaCoCo >= 85% with measured step summaries
    And the 3 Go 1.27 EV PnC repositories enforce go-cover >= 85% with measured step summaries
    When the fleet coverage gate evaluates all 9 repositories
    Then all 9 repositories pass green with measured percentage summaries recorded

  Scenario: CI fails closed when JaCoCo or go-cover coverage falls below 85%
    Given "COPUR/EV_PnC_Consent_registry" reports JaCoCo line coverage at 84.2%
    And "COPUR/EV_PNC_planner" reports go-cover statement coverage at 79.5%
    When the fleet coverage gate evaluates those repositories
    Then CI fails closed naming both repositories and their sub-85% coverage figures

  Scenario: Rollout planner enforces one PR per repository and respects WIP max 2
    Given 9 EV PnC repositories require coverage-gate pull requests and 1 PR is already open in flight
    When the rollout planner schedules the next wave under WIP max 2
    Then at most 1 new single-repository PR is scheduled and re-running is idempotent

  Scenario: Bypassed CI checks, sub-0.85 JaCoCo rules, or missing summaries fail closed
    Given a repository workflow sets continue-on-error or configures JaCoCo minimum at 0.70
    When the fleet coverage gate inspects the workflow and build configuration
    Then validation fails closed with explicit policy violations
