@PLT-299 @ORCH-33 @UC-PLT-139 @PLT-FS-90 @PLT-F189 @mvp-v2.0 @regression
Feature: GUI orchestrator simulator end-to-end journey and volume baseline
  As the platform orchestrator
  I want an end-to-end container simulator journey and volume baseline gate
  So that delivery, rework escalation, deferred recovery, halt handling, and latency regressions are verified deterministically

  Scenario: Happy path completes end-to-end with a single acknowledged receipt
    Given the locked simulator journey fixture with verified SHA-256 digest
    When the GUI orchestrator executes a valid card without filesystem scans on the hot path
    Then the workflow completes with zero rework rounds and exactly one acknowledged receipt

  Scenario: Hermes desktop bundle is refused before delivery
    Given an order targeting a forbidden Hermes desktop bundle identifier
    When idempotent delivery is attempted
    Then delivery is refused and no receipt is recorded

  Scenario: Failure path exhausts bounded rework and escalates
    Given a card whose verification evidence fails CI and quality gates
    When the GUI orchestrator executes bounded rework rounds
    Then the workflow escalates after reaching the configured rework limit

  Scenario: Deferred first attempt backs off and delivers once
    Given a card deferred on its first delivery attempt
    When the workflow backs off and retries delivery
    Then the workflow completes on the second attempt with a single acknowledged receipt

  Scenario: Mid-backoff halt signal stops the workflow cleanly
    Given a deferred card waiting in backoff
    When a halt signal is received before retry
    Then the workflow stops cleanly and reports halted status

  Scenario: Simulator volume suite enforces baseline latency and zero duplicates
    Given the locked simulator volume baseline
    When the simulator processes a batch of cards
    Then duplicate deliveries and errors are zero and p95 latency regressions above ten percent fail
