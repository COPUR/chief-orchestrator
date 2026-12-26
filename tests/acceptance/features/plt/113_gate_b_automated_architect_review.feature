@PLT-174 @UC-PLT-68 @PLT-FS-19 @PLT-F113
Feature: Automated Gate B Architect Review Producer
  As the platform orchestrator
  I want an automated, provider-agnostic architect review step in Gate B
  So that every PR head receives an independent architect verdict against golden principles and BIAN/Spring rules.

  Scenario: Clean review posts APPROVE verdict on exact head via GitHub App
    When run_architect_review evaluates a clean PR diff with a distinct reviewer model
    Then a COMMENT review with [technology-architect] VERDICT: APPROVE naming head[:7] is posted and gate_ok is True

  Scenario: Open BLOCKER finding forces REQUEST_CHANGES and keeps gate red
    When the reviewer reply includes a [BLOCKER][RULE-*] finding even with VERDICT: APPROVE
    Then VERDICT: REQUEST_CHANGES is posted and gate_ok is False

  Scenario: Separation of duties blocks reviewing with the authoring chief model
    When architect_reviewer resolves to the same provider and model as author_run
    Then model_runner is not called and gate_ok is False

  Scenario: Idempotency skips reposting on the same head SHA and ignores older heads
    Given an existing verdict on the exact head SHA or an older head SHA
    When run_architect_review runs
    Then exact-head verdicts are reused without reposting and older-head verdicts trigger a fresh review

  Scenario: Missing golden principles or unparsable model reply fails closed
    When golden_principles_dir is unavailable or the model reply has no valid VERDICT
    Then gate_ok is False and no APPROVE verdict is posted
