@UC-PLT-131 @PLT-FS-82 @PLT-F181 @PLT-248
Feature: Guard script validation, Linux fallback, and runtime-revision drift preflight
  As the owner operating the platform orchestrator
  I want mac_guard to validate guard scripts with strict or Linux-fallback modes and workers to detect runtime-revision drift
  So that stale workers or missing/unexecutable/malformed guard scripts never cause 4-retry FileNotFoundError storms

  @p0 @fallback @missing
  Scenario: Missing guard script in fallback mode uses native Linux sampling without FileNotFoundError
    Given the configured guard script path does not exist and guard mode is "fallback"
    When mac_guard executes
    Then it uses native Linux resource sampling with zero FileNotFoundError
    And emits a structured redacted warning with reason_code "guard_script_missing"

  @p0 @fallback @unexecutable @malformed
  Scenario: Unexecutable or malformed guard script in fallback mode falls back cleanly
    Given the configured guard script is not executable or emits malformed output and guard mode is "fallback"
    When mac_guard executes
    Then it falls back to native Linux resource sampling with redacted structured telemetry

  @p0 @strict @fail-fast
  Scenario: Missing or invalid guard script in strict mode raises a non-retryable configuration error
    Given the configured guard script is missing or unexecutable and guard mode is "strict"
    When mac_guard executes
    Then it raises a classified non-retryable ApplicationError on attempt 1 with owner_action_required true

  @p0 @drift @preflight
  Scenario: Worker startup and preflight detect runtime-revision drift and gate stale workers
    Given the worker revision differs from the active runtime revision
    When runtime-revision drift preflight runs
    Then it emits redacted "runtime_revision_drift" telemetry and gates the stale worker when enforcement is enabled
