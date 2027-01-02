@PLT-95 @UC-PLT-45 @PLT-FS-10 @PLT-F67 @mvp-1 @regression @kaneo-backlog
Feature: Api-Souq-Plus GitHub Actions CI running unit tests and registry contract gate
  As the platform DevSecOps engineer
  I want Api-Souq-Plus to enforce a free self-hosted GitHub Actions pull-request workflow running existing unit tests and the API registry contract and breaking-change gate as a required status check
  So that malformed manifests, failing tests, or unversioned breaking API changes cannot land on main

  Scenario: Rendered Api-Souq-Plus CI workflow runs unit tests and registry contract gate green as a required PR check
    Given Api-Souq-Plus defines the SHA-pinned self-hosted "registry / validate-and-build" pull-request workflow
    And the main ruleset requires status check "registry / validate-and-build"
    When a pull request passes unit tests with >= 85% coverage and valid non-breaking OpenAPI 3.1 contracts
    Then the PR CI and contract gate passes green

  Scenario: Breaking OpenAPI operation removal or invalid manifest fails the PR contract gate
    Given a baseline contract in Api-Souq-Plus exposes "GET /v1/catalog/apis" at version "1.1.0"
    When a pull request removes "GET /v1/catalog/apis" without a major version bump or omits required manifest fields
    Then the registry contract gate fails closed naming the breaking operation and manifest errors

  Scenario: Unpinned Actions, pull_request_target, write permissions, or missing required check fail closed
    Given a candidate CI workflow uses pull_request_target, mutable "@v4" tags, or omits the required check from the ruleset
    When the Api-Souq-Plus CI security and ruleset verifier evaluates the snapshot
    Then validation fails closed with explicit security and governance violations

  Scenario: Live push to Api-Souq-Plus holds fail-closed until explicit product-owner approval
    Given CHIEF_ASP_REPO_PUSH_APPROVED is false
    When an automation run requests a live CI workflow push to the private registry repository
    Then the live push is blocked with ASP_OWNER_PUSH_APPROVAL_PENDING while dry-run rendering remains idempotent
