@PLT-806 @UC-PLT-BACKLOG @PLT-FS-BACKLOG @PLT-F-806 @mvp-1 @regression
Feature: Agent-host Tier 3 disk emergency dispatch-hold admission circuit-breaker and stale temp artifact reclamation
  As the platform reliability owner for the agent-host
  I want ChiefFeed, VM dispatch, and isolated workspace launches to honor Tier 3 dispatch-hold markers and hysteresis until disk usage recovers below 90%, while Tier 3 GC reclaims stale temporary build/test artifacts
  So that a 98.2% -> 98.0% disk emergency halts new isolated clone creation without false rework escalation and reclaims regenerable /tmp bloat safely

  Scenario: Active Tier 3 dispatch-hold at 98.0% pauses ChiefFeed enqueueing and blocks VM dispatch from spawning new clones until below 90%
    Given agent-host Tier 3 cleanup ran from 98.2% before to 98.0% after and left dispatch-hold and tier3-pause active
    When ChiefFeed inspects board readiness and VM dispatch evaluates order admission
    Then ChiefFeed marks the family held with reason "tier3_disk_emergency_hold" and enqueues zero orders
    And VM dispatch refuses clone creation with disk_hold_wait status until disk usage drops below 90% and the hold markers clear

  Scenario: Tier 3 sweep reclaims stale /tmp virtualenvs, scanner caches, and test sandboxes while preserving protected directories
    Given agent-host disk usage is 98.2% and temp_root contains closed stale plt54-venv, trivy, tsx, npm, and temporal-test-server trees alongside protected el206 and el209d directories
    When AgentHostDiskEmergencyWorkflow executes a Tier 3 emergency sweep
    Then closed stale regenerable temp trees are reclaimed under temp_artifacts_reclaimed
    And protected el206 and el209d directories, recent directories, and open-FD paths remain completely untouched

  Scenario: Invalid disk admission threshold configuration or unsafe symlink in temp_root fails closed
    Given disk admission settings violate resume_below_pct < block_at_used_pct or temp_root contains a symlink escaping outside temp_root
    When the configuration loader or Tier 3 temp reclaimer evaluates the input
    Then invalid configuration raises ConfigError and escaping symlinks are rejected without partial state or deletion

  Scenario: Repeated dispatch-hold admission checks and Tier 3 sweeps during the 98.2% -> 98.0% episode are idempotent
    Given a Tier 3 emergency episode at 98.2% -> 98.0% already latched dispatch-hold and recorded one emergency notice
    When admission checks and Tier 3 sweeps run repeatedly before usage drops below 90%
    Then zero duplicate emergency notices or duplicate hold deferrals are created and recovery below 90% resumes dispatch cleanly
