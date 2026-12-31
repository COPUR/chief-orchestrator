@PLT-753 @UC-PLT-753 @PLT-FS-753 @PLT-F-753
Feature: Align PR #52 (DSM-6 zero-egress masking audit) with current nightly leak scan
  As the owner
  I want PR #52 aligned with the current nightly leak scan (including first-name hit detection) and verified on current main
  So that training runs never leak personal identifiers

  @happy @zero-egress @first-name
  Scenario: First-name hit is caught and masked before egress
    Given a synthetic dataset contains a personal first name alongside plate/card/phone tokens
    When the DSM-6 masking audit runs
    Then all sensitive tokens are masked and the triple leak gate passes
    And zero network egress occurs

  @negative @fail-closed @triple-gate
  Scenario: Unmasked leak aborts deterministically
    Given an unmasked identifier slips into output
    When the triple leak gate scans the artifact
    Then it aborts with a non-zero exit and safe rule identifier
    And no raw PII is echoed in logs

  @precision-recall @nightly-alignment
  Scenario: Precision, recall, and locked eval hash stay aligned with live nightly ML rules
    Given synthetic raw and masked logs containing PLATE, CARD, PHONE, and NAME records
    When the DSM-6 masking audit evaluates precision, recall, and nightly extended leak rules
    Then per-type precision and recall are computed for PLATE, CARD, PHONE, and NAME
    And the pinned locked eval SHA-256 matches the live nightly ML v2m hash

  @hygiene @ci
  Scenario: PR #52 stays green on current main
    Given PR #52 is updated in place
    When CI and hygiene checks run
    Then all checks pass with >= 85% coverage
    And no duplicate PR is opened
