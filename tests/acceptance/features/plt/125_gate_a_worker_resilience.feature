@UC-PLT-80 @PLT-FS-31 @PLT-F125 @RULE-CONC-02 @RULE-SEC-01
Feature: Gate A worker resilience, non-blocking intake watcher, and safe card parsing
  As the platform squad
  I want the Gate A worker to start workflows non-blockingly, isolate already-started and terminated runs,
  parse inline and standalone card keys safely, fall back to systemd credentials, and exit 0 on SIGTERM
  So that Gate A never crashes, blocks later drafts, or leaks secrets.

  Scenario: Already-started and terminated workflows do not crash or block later drafts
    Given an intake directory with already-running, terminated, and new valid order drafts
    When process_intake_once and watch_intake run
    Then already-started workflows log no traceback, watcher does not block, and later drafts proceed

  Scenario: Unparseable card keys fail fast to needs_refinement and missing Kaneo cards are non-retryable
    Given an order draft with a missing/unparseable card key or a missing Kaneo card
    When run_gate_a_activity executes
    Then unparseable ids record needs_refinement on first attempt and missing cards record CARD_MISSING
