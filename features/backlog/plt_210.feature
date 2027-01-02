@PLT-210 @UC-PLT-94 @PLT-FS-45 @PLT-F139 @mvp-1 @kaneo-backlog
Feature: Draft pull request state and visible comments on red verification
  As the platform engineering lead
  I want red verification runs to open or convert pull requests to draft and update one secret-safe failure comment on both the pull request and Kaneo card
  So that failed checks are never silent and unfinished work cannot be mistaken for ready to review

  Scenario: Red verification on a card branch opens a draft PR and posts failure comments
    Given card PLT-310 has branch commits at head "b2c3d4e" and no open pull request
    When verification finishes red on checks "unit-tests" and "coverage-gate"
    Then a draft pull request is opened for card PLT-310
    And one failure comment naming "unit-tests" and "coverage-gate" appears on the PR and card PLT-310

  Scenario: Ready PR turning red converts to draft and updates the existing comment
    Given card PLT-311 has ready pull request 95 and an existing failure comment marker
    When re-verification fails on check "golden-principles"
    Then pull request 95 converts to draft and the existing PR and card PLT-311 comments update in place

  Scenario: Secret values in failing check output are masked before commenting
    Given card PLT-312 fails check "integration-check" whose output contains a credential token
    When the failure comment is formatted for the pull request and Kaneo card
    Then the token is replaced with a redaction marker and zero raw secrets are written

  Scenario: Draft PR converts back to ready only after the normal gate passes green
    Given pull request 96 for card PLT-313 is in draft state after red verification
    When a commit is pushed without passing the full verification gate
    Then pull request 96 remains in draft until a normal verification gate run passes green
