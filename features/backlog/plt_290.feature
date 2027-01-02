@PLT-290 @UC-PLT-BACKLOG @PLT-FS-BACKLOG @PLT-F-290 @mvp-1 @regression
Feature: Agent-host Tier 3 disk emergency cleanup, runner pause hysteresis, and episode deduplication

  Scenario: Tier 3 cleanup at 95.0% with 93.7% post-cleanup keeps runners paused until below 90% and deduplicates notices
    Given agent-host disk usage reaches 95.0% at or above the 95.0% Tier 3 threshold
    And emergency cleanup reclaims regenerable caches leaving disk usage at 93.7% above the 90.0% resume threshold
    When Tier 3 emergency cleanup executes twice during the same high-disk episode
    Then runner pause and dispatch-hold flags remain active with status "Tier 3 emergency cleanup ran on the agent-host. Disk used 95.0% before, 93.7% after. Runners paused until below 90%."
    And at most one Kaneo emergency notice is emitted for that active episode

  Scenario: Tier 3 cleanup reclaims finished isolated workspaces and CLI step logs and resumes below 90%
    Given agent-host disk usage reaches 95.0% with finished clean isolated workspaces and stale CLI step logs
    And active or dirty unpublished isolated workspaces and protected paths also exist
    When Tier 3 emergency cleanup runs and lowers post-cleanup disk usage below 90.0%
    Then finished clean isolated workspaces and stale CLI step logs are removed while dirty, open, and protected paths remain untouched
    And runner pause and dispatch-hold flags are released automatically

  Scenario: Invalid thresholds, symlinks, open files, or protected paths fail closed without partial deletion
    Given an invalid threshold configuration or a cleanup candidate that is open, symlinked outside its root, or matches a protected name
    When configuration loading or Tier 3 cleanup runs
    Then invalid configuration raises an explicit error and unsafe candidates are skipped with zero protected data deleted

  Scenario: Subsequent sweep below 90.0% releases paused runners and clears the emergency episode latch
    Given runners and dispatch-hold were paused by a prior Tier 3 emergency at 93.7% disk usage
    When a subsequent disk sweep measures usage at 87.5% below the 90.0% resume threshold
    Then runner pause and dispatch-hold flags are removed and the emergency episode latch resets cleanly
