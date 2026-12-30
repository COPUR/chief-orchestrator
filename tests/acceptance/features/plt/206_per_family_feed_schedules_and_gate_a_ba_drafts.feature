@UC-PLT-143 @PLT-FS-94 @PLT-F193 @PLT-268
Feature: Config-derived per-family never-idle feed schedules, Gate-A-passable BA fallback drafts, and capability-tier dispatch
  As the owner operating the platform orchestrator
  I want native Temporal feed schedules reconciled idempotently from configuration for every product family, Gate-A-passable concrete BA fallback drafts with target-repo Gherkin paths, and capability-tier propagation into VM dispatch
  So that every product family runs periodic never-idle ticks safely without manual schedule setup, rejected placeholder drafts, infinite BA blocks, or lost effort tiers

  @UC-PLT-143 @PLT-FS-94 @PLT-F193 @p0 @schedule @config-derived
  Scenario: Startup schedule reconciliation creates missing per-family schedules with SKIP overlap and preserves existing paused states
    Given configuration defines active chief worker families "PLT, DEN, CON, OPF, MSF, LEND, CBDC" and excludes BA-only queues "PLT-BA, BDAT-BA"
    And Temporal namespace "agentops" already has "chief-feed-plt", paused "chief-feed-con" with an owner hold note, paused "chief-feed-plt-ba", and no "chief-feed-cbdc" schedule
    When the designated worker startup or CLI runs idempotent chief feed schedule reconciliation
    Then "chief-feed-cbdc" and any other missing family schedule are created with interval 300 seconds, overlap "SKIP", workflow "/plt/orchestrator/chief-feed/v01/CBDC", and queue "chief-cbdc"
    And existing "chief-feed-con" and "chief-feed-plt-ba" remain paused with their existing notes untouched and are never recreated or unpaused

  @UC-PLT-143 @PLT-FS-94 @PLT-F193 @p0 @schedule @missing-chief-loop
  Scenario: Family without a running ChiefWorkflow loop completes the feed tick cleanly with branch none and a visible reason
    Given family "CBDC" has an active "chief-cbdc" worker but no running "chief-CBDC" ChiefWorkflow execution
    When ChiefFeedWorkflow executes a scheduled tick for family "CBDC"
    Then the tick completes cleanly without failing, sets idle false and branch "none", dispatches nothing, launches zero BA iterations, and records reason "chief_workflow_not_running"

  @UC-PLT-143 @PLT-FS-94 @PLT-F193 @p0 @ba-fallback @concrete-increment @gate-a
  Scenario: Starved Java and Node families produce concrete BA drafts with real mapped IDs, target-repo Gherkin paths, delivery contracts, and Gate A approval
    Given idle boards and empty selectable backlogs for Java family "LEND" and Node family "DEN" with verified BA choreography refs and fake Kaneo transport
    When ChiefFeedWorkflow runs the BA fallback and Gate A evaluates the generated drafts using production RepoRegistry and config
    Then each draft carries real mapped UseCaseId, FeatureSetId, and FeatureId from the family specs and never "unmapped - Gate A to assign"
    And the "DEN" order references repo-relative Gherkin under "nodejs/tests/features/den/" and verified ChoreographyRef "docs/README.md" with zero host paths and zero files written under orchestrator "tests/acceptance/features/den/"
    And the "LEND" order references repo-relative Gherkin under "src/test/resources/features/lend/", includes TDD, coverage >= 85%, Java 25, and BIAN/Spring transaction rules, embeds concrete happy and negative Gherkin plus increment-derived COSMIC CFP in the card spec, and passes Gate A without "invalid_target_repo"

  @UC-PLT-143 @PLT-FS-94 @PLT-F193 @p0 @ba-fallback @unmapped-guard @negative
  Scenario: Unresolvable family mapping or exhausted increment catalog submits no draft and records a visible ba_status
    Given an idle family whose BA config has no resolvable mapped UseCaseId, FeatureSetId, and FeatureId for any undelivered increment
    When ChiefFeedWorkflow runs a feed tick on an empty selectable backlog
    Then zero Kaneo cards and zero intake drafts are created
    And ChiefFeedWorkflow completes with branch "none" and a visible ba_status explaining why no draft was submitted

  @UC-PLT-143 @PLT-FS-94 @PLT-F193 @p0 @ba-fallback @rework-bounded @idempotency
  Scenario: Gate-A-blocked BA draft re-drafts at refined scope reusing the same Kaneo card up to the bounded limit
    Given family "OPF" has an unapproved BA draft for card "OPF-82" that Gate A marked "BLOCKED" or quarantined
    When ChiefFeedWorkflow runs subsequent ticks up to and beyond the configured max BA re-draft limit
    Then before the limit it refines the draft in place reusing card "OPF-82" without creating a duplicate Kaneo card
    And once the limit is reached while still blocked it stops re-drafting and reports branch "none" with ba_status "ba_redraft_exhausted"

  @UC-PLT-143 @PLT-FS-94 @PLT-F193 @p0 @kaneo @gate-a @regression
  Scenario: Kaneo card creation and Gate A lookup resolve tasks across top-level board columns, planned tasks, and explicit TaskId
    Given Kaneo returns project tasks with top-level "columns" and "plannedTasks" and a BA draft for "DEN-130" or "OPF-82"
    When Gate A resolves the card for checklist validation and decision commenting
    Then lookup resolves the task via verified TaskId or across board columns and plannedTasks without false HTTP 404 errors

  @UC-PLT-143 @PLT-FS-94 @PLT-F193 @p0 @gate-a @provider-json @negative
  Scenario: Gate A subprocess adapter unwraps CLI JSON envelopes and fails closed on invalid JSON
    Given Gate A evaluates a draft for "DEN" or "CBDC" under project "ELMS" through SubprocessProviderAdapter
    When the provider CLI returns a JSON envelope or fenced JSON verdict versus malformed non-JSON text
    Then valid enveloped JSON verdicts parse cleanly with zero false "invalid_target_repo" or "provider_invalid_json" gaps while malformed text fails closed with "provider_invalid_json"

  @UC-PLT-143 @PLT-FS-94 @PLT-F193 @p0 @dispatch @effort-tier
  Scenario: Capability tier flows from ChiefFeedWorkflow enqueue through ChiefWorkflow into VM dispatch environment
    Given an approved ready order carrying CapabilityTier "elevated" is enqueued by ChiefFeedWorkflow onto "chief-PLT"
    When ChiefWorkflow executes dispatch_vm_chief_order for that card
    Then dispatch_vm_chief_order passes resolved effort "medium" via AGY_EFFORT in the dispatcher environment and records capability_tier and effort in vm_dispatches
