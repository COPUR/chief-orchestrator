@PLT-238 @UC-PLT-121 @PLT-FS-72 @PLT-F171 @UC-PLT-BACKLOG @PLT-FS-BACKLOG @PLT-F-238 @mvp-1 @regression
Feature: Temporal Agent Kit compatibility probe on the acceptance Temporal server

  Scenario: Pinned probe session starts and reads AgentEvents on acceptance server 1.32.2
    Given an isolated Python 3.11+ environment pinning kit "0.17.0" and SDK "1.37.0" with no model extras and no provider API keys
    And the target is verified as the acceptance Temporal server "1.32.2" in namespace "fam-den"
    When the operator runs probe workflow "shadow-harness-probe-1" for one no-model turn
    Then the session completes and returns its Signal-backed AgentEvents in order
    And the probe records whether server "1.32.2" supports kit "0.17.0" without altering live services

  Scenario: Probe records kit worker memory and workflow history events per session
    Given completed probe session "shadow-harness-probe-1" on the acceptance Temporal server
    When telemetry is collected for the session and kit worker
    Then the recorded result includes worker resident memory in MiB and history event count and byte size

  Scenario: Probe fails closed when targeted at the live Temporal server
    Given a probe configuration pointing at the live Temporal server
    When the operator starts "shadow-harness-probe-2"
    Then preflight aborts before connecting and starts zero workflows on the live server

  Scenario: Probe rejects execution if a provider API key or model extra is present
    Given a probe environment containing a provider API key credential or model extra package
    When the probe preflight check runs
    Then preflight fails closed and starts zero kit sessions
