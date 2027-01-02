@ORCH-84 @PLT-789 @UC-PLT-03 @PLT-FS-03 @PLT-F03 @mvp-1 @regression
Feature: Gemini task intake, deterministic validation, Engineering Lead approval, and VM dispatch handoff
  As the platform orchestrator
  I want BA mapping entries drafted into Kaneo cards and short ORDERS v2 files inside the Linux VM
  So that every draft passes locked deterministic validation and waits for Engineering Lead approval before dispatch

  Scenario: Draft generated from BA mapping passes locked deterministic validation with to-do status and draft label
    Given a complete BA mapping entry with family, use case, feature set, feature, Gherkin ref, workflow ID, and summary
    When Gemini task intake drafts the Kaneo card and order file
    Then the locked mapping validator passes with zero invented names, zero self-approval, and a chief prompt of at most 1500 characters

  Scenario: Missing mapping fields, invented names, self-approval, or over-length prompts fail closed
    Given a BA mapping entry missing a required field or a draft with an invented identifier, forbidden status, or over-length prompt
    When drafting or deterministic validation runs
    Then validation fails closed with explicit error codes and blocks acceptance

  Scenario: Handoff to VM dispatch enforces feature flag, Engineering Lead approval, and hold markers
    Given an intake draft prepared for ORCH-82 VM dispatch
    When handoff runs with gemini_intake disabled, without Engineering Lead approval, or with an active family hold marker
    Then dispatch is skipped or rejected before launching a chief worker
