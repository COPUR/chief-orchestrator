Feature: Golden principles gap addition
  Scenario: Append additions without altering v4.0 lines
    Given PLT-171 modules and 457-line owner file
    When additions apply to 10-db-jpa and 40-security-oidc-k8s
    Then RULE-DB-14 [BLOCKER], RULE-DB-07 addendum, RULE-SEC-10 [CRITICAL], RULE-SEC-11 [BLOCKER] exist
    And baseline lines, RULE-DB-07, RULE-DB-13 unchanged; RULE-CONC-07/08 & 50-* absent

  Scenario: Metadata, ledger, skills, gates enforce additions
    Given severity maps, rules-index, DEC-15, SOURCES.sha256, v4.0-folder ledger
    When generator, validator, Gate A/B run
    Then lines 1..457 hash/classify, PLT-171 locked test/hash stay unchanged/green, BLOCKERs fail gates
