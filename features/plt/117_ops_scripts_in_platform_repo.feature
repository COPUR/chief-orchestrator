@UC-PLT-72 @PLT-FS-23 @PLT-F117 @RULE-CONC-02 @RULE-DIST-01 @RULE-SEC-01
Feature: VM ops scripts in platform repository (Kaneo->GitHub sync, status report, deploy units)
  As the platform squad
  I want one-way Kaneo to GitHub Projects v2 sync, deterministic Telegram status reporting,
  and idempotent systemd unit deployment under orchestrator.ops_platform
  So that all ops automation is config-driven, anonymized, resilient to 429, and tested in CI.

  Scenario: One-way sync dry-run and apply are idempotent, masked, and never delete boards
    Given Kaneo projects and a GitHub Projects v2 board
    When run_kaneo_github_sync executes in dry-run and apply modes
    Then dry-run performs zero mutations, apply syncs idempotently, and PII/secrets are masked

  Scenario: Kaneo client enforces <= 1 req/s throttle, Retry-After, jittered backoff, and circuit breaker
    Given Kaneo returns HTTP 429 or persistent 503
    When run_kaneo_github_sync calls Kaneo
    Then requests are throttled, Retry-After is honoured, retries are bounded, and the breaker opens and half-opens

  Scenario: Deterministic Telegram status report respects active TSİ window and redacts secrets
    Given system/user units, containers, and Kaneo tasks
    When build_and_send_status_report runs inside or outside active TSİ hours
    Then out-of-window runs skip sending, in-window runs send redacted summaries, and tokens never leak on error

  Scenario: Systemd unit installer is idempotent and rejects inline secrets or placeholders
    Given ops deploy configuration
    When install_ops_units runs
    Then valid configs install service and timer units idempotently and invalid or secret-bearing configs fail closed
