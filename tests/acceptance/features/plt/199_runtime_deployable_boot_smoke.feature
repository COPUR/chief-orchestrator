@UC-PLT-139 @PLT-FS-90 @PLT-F189 @PLT-257
Feature: Clean-main runtime deployability and CI startup boot-smoke gates for Gate A and Telegram bridge
  As the owner operating the platform
  I want merged main to start the Gate A worker and deploy the Telegram bridge without manual host patches or drop-ins, guarded by CI boot-smoke checks
  So that every merged commit is directly runtime-deployable and missing symbols or service configuration drift fail CI before deployment

  @UC-PLT-139 @PLT-FS-90 @PLT-F189 @p0 @happy-path @gate-a
  Scenario: Gate A worker subprocess boots cleanly from an unpatched checkout using Twelve-Factor runtime configuration
    Given a clean checkout of the repository with isolated temporary intake, approvals, and configuration settings
    When the CI boot-smoke test launches the Gate A worker entry point as a subprocess against an isolated local Temporal endpoint
    Then the Gate A worker loads its runtime environment without AttributeError, ImportError, or manual code patches while preserving PLT-254 quarantine configuration
    And the worker reaches the Temporal connection attempt or worker-started state and fails only when Temporal is unreachable, never from a missing symbol

  @UC-PLT-139 @PLT-FS-90 @PLT-F189 @p0 @happy-path @telegram-bridge
  Scenario: Telegram bridge subprocess boots cleanly in dry-run mode without live external calls
    Given minimal isolated bridge configuration with dry-run mode enabled and temporary bridge state and Colab CLI config folders
    When the CI boot-smoke test launches the Telegram bridge process
    Then the bridge completes its dry-run startup loop and exits cleanly with zero AttributeError, ImportError, or crash
    And zero live Telegram API requests or live Colab CLI sessions are invoked

  @UC-PLT-139 @PLT-FS-90 @PLT-F189 @p0 @deploy @systemd
  Scenario: Repository Telegram bridge service unit encodes interpreter, Colab CLI PATH, and writable Colab CLI config permissions
    Given the repository deploy artifacts for the Telegram bridge service
    When the CI deploy-configuration check inspects the service unit and setup instructions
    Then ExecStart uses the configured runtime Python interpreter providing temporalio without requiring a manual systemd drop-in
    And the service PATH includes the per-user local bin folder holding the Colab CLI executable
    And ProtectSystem is set to "strict" with ReadWritePaths permitting writes to both the bridge state folder and the service user's Colab CLI config folder

  @UC-PLT-139 @PLT-FS-90 @PLT-F189 @p0 @negative @regression @static-check
  Scenario: Static entry-point symbol check and boot smoke fail CI on missing orchestrator symbols or configuration drift
    Given a checked-out tree where a worker entry point references an undefined orchestrator symbol or a drifted runtime configuration key
    When the CI static entry-point symbol check and startup boot-smoke suite run
    Then the static check reports the undefined orchestrator symbol and fails the gate
    And the startup boot-smoke test fails immediately instead of masking the missing symbol behind permissive test monkeypatching
