@PLT-747 @UC-PLT-747 @PLT-FS-747 @PLT-F-747
Feature: Align nightly ML acceptance spec on main with live v2m locked eval hash
  As the owner
  I want the nightly ML acceptance spec on main to match the live v2m locked eval hash
  So that documentation and automated spec checks agree with production

  Scenario: Spec references v2m locked eval hash
    Given the acceptance spec is parsed by the contract test
    When the locked eval version and hash are checked
    Then they match the live v2m locked eval identifier
    And the old v2 hash is no longer asserted

  Scenario: Contract test fails on hash drift
    Given a mismatched eval hash is supplied in a unit test
    When the spec verifier runs
    Then it fails closed with a clear drift diagnostic
    And no silent pass occurs

  Scenario: No runtime code modified
    Given the PR diff is inspected
    When changed files are checked
    Then only spec and spec-verification tests are touched
    And all CI checks pass
