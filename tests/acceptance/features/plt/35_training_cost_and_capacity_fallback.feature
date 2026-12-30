@PLT-312 @ORCH-54 @UC-PLT-139 @PLT-FS-90 @PLT-F189 @mvp-v2.0 @regression
Feature: Provider-neutral training cost records and budget-aware capacity fallback
  As the platform orchestrator
  I want missing cost readings reported honestly without synthetic defaults and failed capacity attempts verified released before fallback
  So that training runs never silently spend paid compute, exceed neutral budgets, or leak active runtimes

  Scenario: Missing cost readings remain null and list missing fields explicitly
    Given a training adapter snapshot with unmeasured provider and neutral cost fields
    When the neutral cost record is formatted
    Then unmeasured fields remain null, measured is false, and every missing field is reported in missing_fields

  Scenario: Capacity unavailability releases and verifies the failed runtime before trying the next tier
    Given an ordered attempt list where the primary tier loses capacity after provisioning
    When the training controller executes the run
    Then the primary runtime is released and verified released before provisioning the fallback tier

  Scenario: Fallback skips unapproved paid or over-budget tiers and aborts on unverified release
    Given fallback candidates including an unapproved paid adapter and an over-budget included adapter
    When the primary tier fails with verified release versus unverified release
    Then verified release skips paid and over-budget adapters to reach a free tier, while unverified release aborts immediately

  Scenario: Configuration loader rejects unknown attempt adapters, non-boolean gates, and unsafe store paths
    Given invalid training runtime attempt adapters, non-boolean gate flags, or path-traversal artifact names
    When configuration loading or artifact storage is invoked
    Then typed configuration or value errors are raised
