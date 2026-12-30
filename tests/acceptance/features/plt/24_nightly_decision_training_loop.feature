@PLT-289 @ORCH-24 @UC-PLT-139 @PLT-FS-90 @PLT-F189 @mvp-v2.0 @regression
Feature: Temporal nightly decision training loop with skip, leak, and GPU fallback gates
  As the owner operating the decision-LLM training pipeline
  I want a Temporal-orchestrated nightly training loop with zero-leak gating, minimum-example skip, GPU fallback, and guaranteed session teardown
  So that mistake memory stays fresh, leaked data never reaches training, and Colab compute sessions never leak units on failure

  Background:
    Given decision_pipeline.nightly_loop is configured through src/orchestrator/config.py with enabled false by default
    And RBAC enforces the pipeline.train permission before running the nightly pipeline

  @p0 @happy
  Scenario: Full nightly pipeline executes ordered stages with GPU fallback, unit persistence, and artifact download
    Given enough labelled decision chains exist with zero detected leaks
    When NightlyDecisionTrainingWorkflow runs run_nightly_pipeline_activity
    Then stages execute in order from collect_and_join through stratified_eval and keep_or_revert
    And GPU allocation falls back A100 to L4 to T4 while logging gpu_used, persisting compute units, and stopping the session in finally

  @p0 @negative
  Scenario: Too few labelled examples skip training while updating mistake memory, leaks block training, and failures stop sessions in finally
    Given fewer than min_new_labelled_examples chains exist or a non-zero leak report is returned or training times out
    When run_nightly_pipeline evaluates the nightly run
    Then too few examples return skipped_too_few_examples after updating mistake memory
    And any leak returns blocked_leak without starting training
    And any training failure persists artifacts and stops the runtime session in finally
