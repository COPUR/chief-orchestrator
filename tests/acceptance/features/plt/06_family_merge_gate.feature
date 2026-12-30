@PLT-286 @UC-PLT-139 @PLT-FS-90 @PLT-F189 @mvp-v2.0 @regression
Feature: Per-family orchestrator merge gate and strict head-pinned architect verdicts
  As the owner governing all enrolled family repositories
  I want every family repository to merge only through the orchestrator merge gate with head-pinned architect verdicts
  So that stale approvals, unscoped repositories, and unaudited direct merges are rejected fail-closed

  Background:
    Given config/orchestrator.yaml declares per-family merge_gate policies validated through src/orchestrator/config.py
    And strict head-pinned verdict comments use "[<role>] VERDICT: APPROVE|REQUEST_CHANGES|REJECT head=<40-hex>"

  @p0 @happy
  Scenario: Enrolled family PR with fresh head-pinned architect quorum passes the merge gate and posts the audit marker
    Given an enrolled family repository PR has cicd-devsecops and at least 2 BDAT architect approvals on the exact head SHA
    And any sensitive auth, token, RBAC, secret, CI, or gate change also carries a security or technology architect approval
    When evaluate_approvals and merge_execute run for the PR head
    Then the merge gate passes and posts the head-pinned MERGE-GATE PASS marker before squash-merging

  @p0 @negative
  Scenario: Stale approvals on older commits, untrusted authors, or unenrolled repositories fail closed
    Given a PR carries verdict comments referencing an older head SHA, an untrusted author, or an unenrolled repository
    When mergegates.evaluate_verdicts evaluates the PR snapshot
    Then the gate fails closed without posting a MERGE-GATE marker or merging
