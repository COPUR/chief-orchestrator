@PLT-781 @ORCH-57 @UC-PLT-139 @PLT-FS-90 @PLT-F189 @mvp-v2.0 @regression
Feature: Provider-agnostic template lora_gpu and demo_cpu training hooks
  As the platform orchestrator
  I want template lora_gpu and demo_cpu stage hooks routed through RuntimeTrainingPort and TrainingController
  So that numeric precision comes strictly from neutral accelerator capability flags and artifacts land in the configured store

  Scenario: Numeric precision is chosen strictly from neutral capability flags rather than tier names
    Given accelerator capability tiers with bf16 enabled, GPU without bf16, and CPU-only flags
    When numeric precision is selected from neutral capabilities
    Then bf16 capability selects bf16, non-bf16 GPU selects fp16, and CPU selects fp32 without inspecting vendor tier names

  Scenario: Template lora_gpu hook executes sft, dpo, and eval through the neutral runtime port
    Given a valid masked training bundle and a configured GPU runtime adapter
    When the template lora_gpu hook runs
    Then sft, dpo, and eval stages complete through TrainingController, precision matches neutral capabilities, release is verified, and metrics are written to the store

  Scenario: Template demo_cpu hook executes sft and eval through the same neutral runtime port
    Given a valid masked training bundle and a configured CPU runtime adapter
    When the template demo_cpu hook runs
    Then sft and eval stages complete with fp32 precision and verified release

  Scenario: Missing adapter or empty capability list falls back safely to mode-appropriate precision
    Given a template hook resolving precision when an adapter is absent or reports no capabilities
    When precision resolution runs for GPU and CPU defaults
    Then GPU defaults fall back to fp16 and CPU defaults fall back to fp32 without raising errors
