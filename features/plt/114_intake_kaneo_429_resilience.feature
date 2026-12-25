@UC-PLT-69 @PLT-FS-20 @PLT-F114 @RULE-CONC-02 @RULE-DIST-01
Feature: Intake Kaneo HTTP 429 resilience, circuit breaker, throttling, and per-tick cache
  As the platform squad intake bridge
  I want bounded jittered retries, Retry-After compliance, a circuit breaker,
  per-card and per-family isolation, and throttled cached detail fetches
  So that a Kaneo 429 or transient 503 never aborts a polling tick.

  Scenario: Every Kaneo HTTP call sets an explicit positive timeout
    Given the Kaneo intake bridge is configured
    When the poller lists to-do cards and hydrates deferred descriptions
    Then every outbound HTTP request specifies a positive timeout

  Scenario: HTTP 429 with Retry-After honors the server wait
    Given Kaneo responds with HTTP 429 and Retry-After 7 seconds once
    When the poller lists to-do cards
    Then the client waits at least 7 seconds and succeeds on retry

  Scenario: Persistent HTTP 429 uses bounded exponential backoff with full jitter
    Given Kaneo persistently responds with HTTP 429 without Retry-After
    When the poller lists to-do cards
    Then retries are bounded and wait intervals are jittered

  Scenario: Repeated 503 failures open the circuit breaker and half-open after cooldown
    Given Kaneo repeatedly responds with HTTP 503
    When consecutive failures reach the configured threshold
    Then subsequent calls fail fast without hitting Kaneo
    And after the cooldown elapses a half-open probe succeeds

  Scenario: One family 429 does not abort remaining families in the tick
    Given one configured family fails with HTTP 429
    When a poll tick executes
    Then the failing family is skipped and all remaining families are polled

  Scenario: One card detail failure is skipped without aborting sibling cards
    Given a family has a failing deferred card and a healthy sibling card
    When the poller hydrates deferred card descriptions
    Then the failing card is skipped and the sibling card is returned

  Scenario: Deferred detail fetches are throttled and cached within a tick
    Given multiple deferred cards exist and a card appears across families
    When a poll tick executes
    Then uncached detail fetches are spaced by the configured rate limit
    And the shared card detail is fetched only once in the tick
