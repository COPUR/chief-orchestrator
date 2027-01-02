@PLT-223 @UC-PLT-107 @PLT-FS-58 @PLT-F152 @UC-PLT-BACKLOG @PLT-FS-BACKLOG @PLT-F-223 @mvp-1 @regression
Feature: Clean-room verified installation and operations documentation from zero

  Scenario: Clean-room walkthrough runs documented commands from zero to green health checks
    Given an empty clean-room environment with prerequisites and named placeholder secrets
    When the harness extracts and runs the documented bootstrap and health-check commands
    Then every command exits 0 and all orchestrator health checks report ready

  Scenario: Documented upgrade and rollback commands succeed in clean-room verification
    Given a clean-room instance bootstrapped strictly from the documented first-run commands
    When the harness runs the documented upgrade replay check and rollback dry-run commands
    Then both commands exit 0 with zero errors

  Scenario: Drift between orchestrator CLI and documented command fails CI
    Given an orchestrator CLI flag or required config key changes without updating the guide
    When the clean-room walkthrough harness runs the documented commands in CI
    Then the step exits non-zero and fails the gate naming the outdated section

  Scenario: Undocumented secret name or leaked literal fails hygiene validation
    Given a documentation edit introduces an unlisted secret name or literal network address
    When the documentation hygiene validator runs in CI
    Then validation fails closed and names the offending section without echoing secrets
