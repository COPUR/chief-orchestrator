@UC-PLT-59 @PLT-FS-11 @PLT-F92 @PLT-162
Feature: Autonomous Orchestrator Gate B Evaluation, Squash-Merge, and Report-Only Notifications
  As the Platform Chief Orchestrator running inside the Linux VM
  I want to evaluate Gate B autonomously on every candidate PR, squash-merge only when all gates are green on the exact head SHA, and send masked report-only notifications to Telegram, Kaneo, and GitHub
  So that Gate B merges require zero manual approval waits while enforcing strict quality, coverage, and security gates

  @UC-PLT-59 @PLT-FS-11 @PLT-F92 @p0 @model-effort
  Scenario: Per-order model and effort are passed to agy in bridge and agy_dispatch.sh
    Given an order specifies model "gemini-helium-high" and effort "high"
    When the intake drafter and agy_dispatch.sh build the agy command
    Then "--model gemini-helium-high" and "--effort high" are passed

  @UC-PLT-59 @PLT-FS-11 @PLT-F92 @p0 @model-effort @negative
  Scenario: Invalid or unset effort fails closed
    Given an order specifies an invalid effort "ultra" or leaves effort unset
    When effort validation runs
    Then it fails closed with a validation error
    And when effort is unset it fails closed without defaulting to "low"

  @UC-PLT-59 @PLT-FS-11 @PLT-F92 @p0 @gate-b
  Scenario: Gate B evaluates >= 85% bundle and per-module coverage without human approval wait
    Given a PR has green CI, 85.0% bundle coverage, 85.0% min-module coverage, green manifest, clean TDD/security/policy, and mergeable=true
    When Gate B evaluation runs
    Then all gates pass without waiting for human or Telegram approval

  @UC-PLT-59 @PLT-FS-11 @PLT-F92 @p0 @gate-b @negative
  Scenario: Gate B blocks when any single module is below 85% coverage
    Given a PR has 92.0% bundle coverage but min-module coverage is 84.9%
    When Gate B evaluation runs
    Then coverage_ge_85_bundle_and_modules fails and merge is blocked

  @UC-PLT-59 @PLT-FS-11 @PLT-F92 @p0 @merge
  Scenario: All-green Gate B executes squash-merge and sends report-only notifications
    Given all Gate B checks are green on head SHA "abc1234"
    When evaluate_and_execute_gate_b runs
    Then it executes squash-merge on "abc1234"
    And it sends report-only Telegram, Kaneo, and PR comment notifications

  @UC-PLT-59 @PLT-FS-11 @PLT-F92 @p0 @merge @negative
  Scenario: Head SHA drift immediately before merge aborts merge
    Given all Gate B checks passed on head SHA "abc1234"
    And a new commit moves the PR head to "def5678" before squash-merge
    When evaluate_and_execute_gate_b re-checks the head SHA
    Then the merge is aborted with action "head_sha_drifted"

  @UC-PLT-59 @PLT-FS-11 @PLT-F92 @p0 @idempotency
  Scenario: Idempotent decision store prevents double-merge and duplicate notifications
    Given a Gate B decision for (repo, pr_number, head_sha) is already recorded
    When evaluate_and_execute_gate_b is retried for the same key
    Then it returns action "idempotent_replay" without merging or notifying again

  @UC-PLT-59 @PLT-FS-11 @PLT-F92 @p0 @red-gate
  Scenario: Red gate blocks merge, reports blocker, and routes fix order to owning chief
    Given CI is red on a PR owned by family "CON"
    When evaluate_and_execute_gate_b runs
    Then no merge is performed
    And a blocker report is sent to Telegram, Kaneo, and PR comment
    And a fix order is routed to chief "CON"

  @UC-PLT-59 @PLT-FS-11 @PLT-F92 @p0 @security
  Scenario: Outbound Telegram, Kaneo, and PR reports mask secrets
    Given gate evidence contains a secret token string
    When outbound notifications are formatted
    Then all secrets are masked via orchestrator.mask.mask

  @UC-PLT-59 @PLT-FS-11 @PLT-F92 @p0 @negative
  Scenario: Unmergeable PR is blocked even when CI and coverage are green
    Given CI and coverage are green but mergeable is false
    When Gate B evaluation runs
    Then merge is blocked on "mergeable"

  @UC-PLT-59 @PLT-FS-11 @PLT-F92 @p0 @negative
  Scenario: Deleted or weakened test fails cumulative manifest gate
    Given tdd violations include "test_removed"
    When Gate B evaluation runs
    Then cumulative_manifest_pass fails and merge is blocked

  @UC-PLT-59 @PLT-FS-11 @PLT-F92 @p0 @portability
  Scenario: Gate B module and agy_dispatch.sh contain zero Mac dependencies
    Given src/orchestrator/gate_b.py and deploy/vm/agy_dispatch.sh
    When scanned for Mac-only references
    Then zero limactl, /Users/, or keychain references exist
