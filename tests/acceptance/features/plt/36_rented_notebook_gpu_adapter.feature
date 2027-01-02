@PLT-317 @ORCH-55 @UC-PLT-139 @PLT-FS-90 @PLT-F189 @mvp-v2.0 @regression
Feature: Rented notebook GPU adapter behind provider-neutral RuntimeTrainingPort
  As the platform orchestrator
  I want rented notebook GPU execution isolated behind RuntimeTrainingPort
  So that the core training port stays provider-neutral while passing all twelve adapter contract checks and masking errors

  Scenario: Rented notebook adapter satisfies all twelve reusable ADR contract invariants
    Given a deterministic local CLI simulator and a valid training bundle with locked evaluation digest
    When the reusable twelve-check adapter contract suite runs against RentedNotebookGpuAdapter
    Then all twelve invariants pass, stages execute in background, and zero active sessions remain after release

  Scenario: Provider errors are masked and mapped to typed port exceptions with honest missing cost fields
    Given authentication expiry, capacity exhaustion, mid-stage session loss, or missing usage metrics
    When RentedNotebookGpuAdapter provisions, runs stages, or snapshots cost
    Then typed AuthFailed, CapacityUnavailable, RuntimeLost, or TrainingPortError exceptions are raised with credentials redacted and unmeasured cost fields stay null

  Scenario: Controller shadow comparison matches neutral baseline within tolerance while training_port stays provider-neutral
    Given TrainingController configured with RentedNotebookGpuAdapter versus FakeNeutralRuntimeAdapter
    When both run the same locked evaluation bundle
    Then evaluation metrics stay within tolerance, release is verified, and training_port.py contains zero provider-specific tokens
