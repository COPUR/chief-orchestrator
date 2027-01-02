@PLT-802 @UC-PLT-BACKLOG @PLT-FS-BACKLOG @PLT-F-802 @mvp-1 @regression
Feature: Agent-host Tier 3 disk emergency isolated workspace dispatch-metadata parity and artifact-tolerant reclamation
  As the platform reliability owner for the agent-host
  I want Tier 3 emergency cleanup and isolated workspace teardown to reconcile real dispatch.json metadata, upstream-published branches, and regenerable test artifacts
  So that a 95.4% Tier 3 emergency sweep reclaims finished isolated clones below the 90% resume threshold instead of stalling at 90.7%

  Scenario: Tier 3 sweep at 95.4% reclaims dispatch.json workspaces with regenerable artifacts and upstream-published heads below 90%
    Given agent-host disk usage is 95.4% and finished isolated workspaces carry real dispatch.json metadata
    And those workspaces hold only regenerable test artifacts and commits already published upstream
    When AgentHostDiskEmergencyWorkflow executes a Tier 3 emergency sweep
    Then regenerable artifacts are stripped, upstream-published isolated workspaces are reclaimed, and disk usage drops from 95.4% below 90%
    And runner-paused and dispatch-hold flags are cleared immediately without leaving runners paused at 90.7%

  Scenario: Finished isolated workspace with unpublished source edits or unmerged local commits is preserved
    Given agent-host disk usage reaches 95.4% and a finished dispatch.json workspace contains modified source files or unmerged commits
    When AgentHostDiskEmergencyWorkflow executes a Tier 3 emergency sweep
    Then the workspace source repository is retained while regenerable caches and .coverage artifacts inside it are stripped
    And if post-cleanup disk usage remains at 90.7% then runner-paused stays active until usage drops below 90%

  Scenario: Corrupt dispatch metadata, symlink escape, or open file descriptor fails closed without deleting active work
    Given finished run directories include a corrupt dispatch.json file, a symlink escaping workspaces_root, and an open workspace path
    When the Tier 3 isolated workspace reclaimer inspects those directories
    Then each unsafe or active run directory is rejected with an explicit skip reason and zero partial deletion occurs

  Scenario: Re-running Tier 3 cleanup and isolated workspace finish reconciliation is idempotent
    Given a Tier 3 emergency sweep at 95.4% -> 90.7% already paused runners and emitted one episode notice
    When the same Tier 3 sweep and isolated workspace finish check run a second time during the same episode
    Then zero duplicate emergency notices are emitted and already-reclaimed run directories remain clean without error
