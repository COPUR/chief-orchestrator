@UC-PLT-96 @PLT-FS-47 @PLT-F141 @mvp-1
Feature: Enforced Temporal workflow versioning for in-flight safety

  Scenario: Inventory catalogs every registered workflow and existing patch marker
    Given the repository defines chief and bridge workflows containing existing workflow.patched markers
    When the workflow inventory check runs
    Then every registered workflow, task queue, and existing patch ID is cataloged and the check passes green

  Scenario: Altering workflow activity sequence without a version marker fails CI
    Given a registered workflow executes "validate-card" followed by "dispatch-chief"
    When a pull request inserts a timer or activity between them without adding workflow.patched
    Then the versioning check fails the CI gate and names the unguarded workflow diff

  Scenario: Guarding a workflow change with workflow.patched and updating inventory passes
    Given a pull request guards a new signal branch with workflow.patched("cancel-queued-card-v1") and updates the inventory
    When the versioning check compares head against base
    Then the versioning check passes green

  Scenario: Retiring a patch branch while older runs remain open is blocked
    Given patch "legacy-outcome-v1" has one open execution in "the family namespace" predating deprecation
    When the patch-removal check evaluates retiring "legacy-outcome-v1"
    Then the check fails closed until zero pre-deprecation executions remain open
