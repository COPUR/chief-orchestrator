@PLT-222 @UC-PLT-106 @PLT-FS-57 @PLT-F151 @UC-PLT-BACKLOG @PLT-FS-BACKLOG @PLT-F-222 @mvp-1 @regression
Feature: Close out open governance gate pull requests on existing branches

  Scenario: PR 83 test job finishes under 20 minutes with all tests intact
    Given open pull request 83 exceeded the 20-minute CI test cap
    And a failing-first test for the timeout cause is committed on pull request 83
    When the fix runs the full CI suite on pull request 83's existing branch
    Then all tests pass under 20 minutes with zero deleted, skipped, or weakened tests

  Scenario: PR 69 security finding is fixed without weakening scanner rules
    Given open pull request 69 has a red security scan finding
    And a failing-first test for the fix is committed on pull request 69
    When the fix is pushed to pull request 69's branch with scanner rules unchanged
    Then the security scan and CI pass green and pull request 69 is handed to Gate B

  Scenario: Listed PR branches update in confirmed order and hand off to Gate B
    Given proposed order "56, 83, 54, 76, 65, 53, 84, 58" is confirmed against real conflicts
    And a predecessor pull request in that order has landed
    When the next pull request branch updates with no new branch-update test
    Then CI passes under 20 minutes and the pull request is handed unmerged to Gate B
    And pull request 84 keeps PLT-197 dry-run until one green pilot sweep before config-only live merges

  Scenario: Conflict mismatch or red CI blocks Gate B handoff
    Given a predecessor pull request has landed and the next branch is updated
    When real conflicts require reordering or a CI check fails
    Then Gate B handoff stops with a masked update, zero chief merges, and no weakened rule or test
