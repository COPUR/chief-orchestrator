@PLT-221 @UC-PLT-105 @PLT-FS-56 @PLT-F150 @mvp-1 @regression @kaneo-backlog
Feature: Per-card CI, agent, and inference economics ledger and budget alerts
  As the platform engineering lead
  I want an append-only provider-agnostic economics ledger recording per-dispatch agent, token, and CI metrics, posting one deduplicated Kaneo breach alert on budget overruns, generating nightly band-and-role summaries, and failing open on storage faults
  So that CI, agent, and inference budget overruns are visible early without vendor lock-in, fake token estimates, or blocked dispatches

  Scenario: Completed dispatch records agent, token, and pull-request CI metrics
    Given card "PLT-380" finishes attempt 1 in band "S2" under alias "implementer-tier" with 1 push and 1 CI run
    And the adapter reports 14000 input, 3000 output, and 8000 cached tokens
    When the economics ledger records the dispatch outcome
    Then role, band "S2", alias "implementer-tier", effort, duration, attempts 1, rounds 0, first-pass true, tokens, 1 CI run, and 1 push are stored

  Scenario: Provider omitting token telemetry records not reported without fake estimates
    Given card "PLT-381" finishes via an adapter that omits token usage fields
    When the economics ledger records the dispatch outcome
    Then token usage is stored as "not reported" alongside accurate dispatch and CI counts

  Scenario: Budget breach posts one deduplicated card comment and appears in nightly summary
    Given configuration caps pushes per pull request at 3 and review rounds at 2 for band "S2"
    When card "PLT-382" records push 4 and review round 3 across consecutive updates
    Then 1 deduplicated breach comment exists on "PLT-382" and the nightly summary lists "PLT-382" under band "S2" breaches

  Scenario: Ledger storage failure never blocks or fails a card dispatch
    Given the local economics ledger store is unavailable when card "PLT-383" finishes
    When the chief triggers ledger recording for "PLT-383"
    Then the error is logged locally and card "PLT-383" completes normally without failure
