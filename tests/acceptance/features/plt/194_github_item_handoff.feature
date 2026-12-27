@UC-PLT-134 @PLT-FS-85 @PLT-F184 @PLT-251
Feature: Config-driven chief routing, Gate A separation of duties, chief queue hand-off and time-boxed coverage ratchet
  As the owner dispatching GitHub-sourced work to a family chief
  I want claimed items drafted, Gate-A checked by a distinct role, enqueued to the configured chief, and gated by an auto-expiring coverage ratchet
  So that no order ever self-approves and SmartDock ratchets safely from SMD-12 baseline to 85 percent at SMD-23

  @UC-PLT-134 @PLT-FS-85 @PLT-F184 @p0 @happy-path
  Scenario: Claimed GitHub item passes mapping, role-based order draft, Gate A by distinct role, and enqueues to configured chief
    Given repository "COPUR/SmartDock" routes to chief "PLT" on queue "chief-plt" with role profiles "drafter_standard" and "reviewer_gate_a"
    And claimed item "SMD-24" contains a complete "## Use-case mapping" block
    When the intake hand-off pipeline processes "SMD-24"
    Then role "drafter_standard" produces a valid ORDERS v2 draft without hard-coded model literals
    And role "reviewer_gate_a" records Gate A approval bound to "SMD-24" and the order SHA-256 hash
    And "ChiefWorkflow" on queue "chief-plt" in namespace "agentops" receives exactly one "enqueue" signal for "SMD-24"

  @UC-PLT-134 @PLT-FS-85 @PLT-F184 @p0 @security @separation-of-duties
  Scenario: Self-approval or order hash drift between drafting and enqueue is refused
    Given an order draft exists for claimed item "SMD-24" authored by role "drafter_standard"
    When Gate A approval is attempted by the same role "drafter_standard" or the order content changes after approval
    Then verification fails closed with status "self_approval_refused" or "approval_sha_mismatch"
    And "ChiefWorkflow" receives zero "enqueue" signals for "SMD-24"

  @UC-PLT-134 @PLT-FS-85 @PLT-F184 @p0 @mapping-gap @negative
  Scenario: Claimed GitHub item missing use-case mapping fields is blocked before order drafting
    Given claimed item "SMD-26" on "COPUR/SmartDock" is missing "FeatureSetId" and "Gherkin" in its description
    When the intake hand-off pipeline processes "SMD-26"
    Then "SMD-26" is marked "blocked_mapping_gap" with missing fields "FeatureSetId, Gherkin"
    And no order drafter process or chief enqueue is triggered

  @UC-PLT-134 @PLT-FS-85 @PLT-F184 @p0 @ratchet
  Scenario: Pre-SMD-23 SmartDock PR passes when meeting SMD-12 baseline and fails on module regression
    Given "COPUR/SmartDock" has an active coverage ratchet with baseline_card "SMD-12" at 74.0% bundle and 70.0% for module "dock.core", ending at "SMD-23"
    And terminal card "SMD-23" has not yet merged
    When Gate B evaluates card "SMD-18" with 75.2% bundle coverage, 69.5% on "dock.core", and 88.0% on a new module
    Then Gate B blocks merge on "coverage_ratchet_regression" naming module "dock.core"

  @UC-PLT-134 @PLT-FS-85 @PLT-F184 @p0 @ratchet @auto-expiry
  Scenario: SMD-23 requires 85 percent coverage and merging SMD-23 permanently turns off the SmartDock ratchet
    Given "COPUR/SmartDock" has an active coverage ratchet ending on terminal card "SMD-23"
    When Gate B evaluates and merges "SMD-23" with 86.4% bundle coverage and 85.5% minimum module coverage
    Then the "COPUR/SmartDock" coverage ratchet is automatically marked inactive in the runtime config store with an audit entry
    And the next SmartDock PR with 84.9% coverage on any module is blocked on "coverage_ge_85_bundle_and_modules"
