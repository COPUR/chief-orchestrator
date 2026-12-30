@PLT-778 @ORCH-56 @UC-PLT-139 @PLT-FS-90 @PLT-F189 @mvp-v2.0 @regression
Feature: Bounded local container runtime adapter behind RuntimeTrainingPort
  As the platform orchestrator
  I want local CPU/demo container execution isolated behind RuntimeTrainingPort with resource safety checks
  So that demo training runs stay bounded, free-billed, and never launch containers under unsafe host pressure

  Scenario: Local container adapter satisfies all twelve reusable ADR contract invariants
    Given a deterministic local container runner, safe host resource readings, and a valid training bundle with locked evaluation digest
    When the reusable twelve-check adapter contract suite runs against LocalContainerRuntimeAdapter
    Then all twelve invariants pass, container invocations enforce memory and CPU limits with network isolation, billing stays free, and zero containers remain after release

  Scenario: Local container adapter refuses launch when host resources exceed safety thresholds
    Given host load exceeds twenty, swap is at or above ten gigabytes, or freeable memory is below ten gigabytes
    When LocalContainerRuntimeAdapter attempts to provision a container
    Then CapacityUnavailable is raised before invoking Docker and the refusal is recorded with its reasons

  Scenario: Controller completes a free local container run with verified release
    Given TrainingController configured with LocalContainerRuntimeAdapter and a locked evaluation bundle
    When a training run executes end to end
    Then the run completes with verified container release and zero neutral cost units under free billing
