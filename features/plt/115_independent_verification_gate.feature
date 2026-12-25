@UC-PLT-70 @PLT-FS-21 @PLT-F115 @RULE-GATE-01 @RULE-GATE-03 @RULE-SEC-01
Feature: Independent clean-container PR verification gate with signed evidence
  As the platform orchestrator
  I want every PR merge to require signed independent clean-container verification on the exact head SHA
  So that no trust-based, stale, forged, low-coverage, or unisolated result can open the merge gate.

  Scenario: Clean container run signs evidence, posts summaries, and opens the merge gate
    Given a PR head SHA with green GitHub CI and an orchestrator signing key
    When independent verification runs in a fresh, network-disabled, mount-free container
    Then HMAC-SHA256 signed evidence with authority independent_container is produced
    And masked summaries are posted to the PR and Kaneo
    And merge_gates marks independent_verification green

  Scenario: Missing, unsigned, forged, or tampered evidence keeps the merge gate red
    Given missing, unsigned, wrong-key forged, or post-signing tampered evidence
    When verify_evidence and merge_gates evaluate the PR
    Then the gate stays RED and blocks merge

  Scenario: Stale SHA, advisory evidence, red suite, CI disagreement, low coverage, blocker finding, or isolation breach keeps the gate red
    Given evidence with a stale SHA, advisory flag, failed suite, CI disagreement, coverage below 85%, open BLOCKER finding, or workspace/secret breach
    When verify_evidence evaluates the evidence
    Then the gate stays RED with machine-readable reason codes
