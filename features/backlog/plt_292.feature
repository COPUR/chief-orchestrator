@PLT-292 @UC-PLT-BACKLOG @PLT-FS-BACKLOG @PLT-F-292 @mvp-1 @regression
Feature: Agent-host Tier 3 multi-runner DinD cache reclamation and duplicate disk-emergency coalescing

  Scenario: Repeat Tier 3 emergency at 95.6% to 94.3% coalesces onto the active episode and blocks clone-spawning dispatches
    Given an active Tier 3 disk emergency episode keeping runners paused until below 90%
    When a subsequent Tier 3 sweep records 95.6% disk usage before cleanup and 94.3% after cleanup
    Then the reading is appended to the single active emergency episode with zero duplicate backlog cards created
    And new workspace-cloning dispatches are refused until disk usage drops below 90%

  Scenario: Idle self-hosted CI runner DinD caches and old exited non-protected containers are pruned without touching volumes
    Given disk usage reaches 95.6% with idle self-hosted CI runner DinD daemons and exited non-protected containers
    And busy CI runners and protected stateful containers and volumes also exist
    When Tier 3 runner DinD emergency reclamation executes
    Then inner builder cache and unused images are pruned only on idle runners and old exited non-protected containers are removed
    And busy runners, protected stateful containers, and all Docker volumes remain untouched

  Scenario: Invalid configuration, runner becoming busy mid-prune, or protected container names fail closed
    Given invalid threshold settings or an idle CI runner that starts a job immediately before inner pruning
    When configuration validation or inner DinD reclamation runs
    Then invalid settings raise an explicit error and mid-prune busy runners abort inner pruning with zero partial state mutation

  Scenario: Post-reclaim recovery below 90.0% unpauses runners and closes the coalesced emergency episode
    Given runners are paused after the 95.6% to 94.3% Tier 3 emergency episode
    When inner DinD reclamation lowers disk usage to 88.4% below the 90.0% resume threshold
    Then the dispatch circuit-breaker and runner pause release automatically and the coalesced episode closes cleanly
