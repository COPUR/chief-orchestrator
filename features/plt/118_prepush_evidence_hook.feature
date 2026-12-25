@UC-PLT-73 @PLT-FS-24 @PLT-F118 @RULE-GATE-01 @RULE-GATE-02 @RULE-GATE-03 @RULE-GOV-03
Feature: Advisory pre-push evidence hook for chief worktrees
  As a chief agent working in a git worktree
  I want an idempotent pre-push hook that runs tests and coverage and writes advisory JSON evidence
  So that broken pushes are caught early while keeping Card A's independent verification gate authoritative.

  Scenario: Worktree hook install, green pre-push run, and advisory validation succeed
    Given a clean feature-branch git worktree
    When install_prepush_hook and run_prepush_check execute with green tests and >=85% coverage
    Then the hook is installed idempotently, advisory JSON evidence is written, and validate_prepush_evidence passes for advisory_pr_reference

  Scenario: Merge gate never accepts pre-push evidence even if forged
    Given an advisory pre-push evidence file
    When validate_prepush_evidence is called with purpose merge_gate
    Then it fails closed with advisory_evidence_not_authoritative

  Scenario: Failing tests, skipped tests, low coverage, protected branches, dirty worktrees, and self-approved exceptions block push
    Given a worktree with failing or skipped tests, coverage below 85%, protected branch push, dirty worktree, or self-approved exception
    When run_prepush_check executes
    Then allow_push is False with BLOCKER findings
