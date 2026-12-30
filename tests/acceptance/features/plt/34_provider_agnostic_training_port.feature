@PLT-310 @ORCH-53 @UC-PLT-139 @PLT-FS-90 @PLT-F189 @mvp-v2.0 @regression
Feature: Provider-agnostic training port, controller gates, and adapter contracts
  As the platform orchestrator
  I want training compute decoupled behind a neutral TrainingPort and ArtifactStorePort with above-port gates
  So that every training adapter obeys RBAC, triple-leak, locked-eval SHA, budget, and release-verification guarantees

  Scenario: Single configuration loader supplies provider-agnostic training defaults
    Given the orchestrator configuration loaded through the single config loader
    When training runtime and budget settings are inspected
    Then paid compute defaults to disallowed, neutral budget units are positive, and required stages are sft, dpo, eval, and resume

  Scenario: Reusable twelve-check adapter contract suite validates neutral runtime adapters
    Given a valid training bundle, manifest, and locked evaluation digest
    When the reusable adapter contract suite runs across two neutral runtime adapters
    Then all twelve contract invariants pass within the configured evaluation tolerance

  Scenario: Above-port controller enforces RBAC, triple-leak zero, locked-eval integrity, and release verification
    Given a TrainingController wired with a neutral runtime adapter and ArtifactStorePort
    When unauthorized, leaky, corrupted-eval, and clean training runs are submitted
    Then unauthorized and leaky runs abort before provisioning, corrupted-eval runs abort with verified release, and clean runs complete with cost records and stored artifacts

  Scenario: Budget guard refuses paid compute without recorded owner approval
    Given a training runtime configured with a paid billing class adapter and no recorded owner approval
    When the training controller attempts to run
    Then a typed BudgetRefused error is raised before provisioning any runtime
