@PLT-209 @UC-PLT-93 @PLT-FS-44 @PLT-F138 @mvp-1 @kaneo-backlog
Feature: Safe automated merge-conflict resolution for open pull requests
  As the platform engineering lead
  I want open conflicting pull requests resolved in credential-free temporary worktrees and fast-forward pushed only when zero conflict markers remain, build and tests pass, test integrity holds, and remote head is fresh
  So that conflicting pull requests unstall safely without force-pushing, weakening tests, or overwriting newer commits

  Scenario: Clean conflict resolution pushes fast-forward via trusted publisher
    Given open pull request 91 for card PLT-301 conflicts with base at head "a1b2c3d"
    And the agent merges base in an isolated worktree with zero conflict markers, green build, green tests, and intact tests
    When the trusted push step confirms remote head is still "a1b2c3d"
    Then the merge commit is fast-forward pushed without force-push

  Scenario: Resolution that removes or weakens a test is blocked
    Given open pull request 92 for card PLT-302 conflicts with base
    When the resolved tree deletes, skips, or weakens an existing test
    Then push is blocked and one masked report is posted on pull request 92 and card PLT-302

  Scenario: Remaining conflict markers or failing tests abort and report
    Given open pull request 93 for card PLT-303 conflicts with base
    When conflict markers remain or any test fails in the isolated worktree
    Then zero commits are pushed and pull request 93 and card PLT-303 receive a masked failure comment

  Scenario: Stale pull request head aborts without overwriting new commits
    Given resolution started for pull request 94 at head "d4e5f6a" and remote head moved to "f7a8b9c"
    When the trusted push step checks head freshness
    Then push aborts without force-push and reports the stale head on pull request 94 and card PLT-304
