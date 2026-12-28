@PLT-267
Feature: ChiefFeedWorkflow real dispatch, board-history dedupe, fail-closed board guard, held-order filtering, and BA Gate A backlog generation
  As the owner operating the platform orchestrator
  I want ChiefFeedWorkflow to honour fail-closed board reads, skip finished board dispatches and held orders on every tick, signal ChiefWorkflow enqueue for spec-ready work, and generate complete Gate-A-routed BA backlog items when starved
  So that idle chiefs execute only ready approved orders without duplicate dispatches, fail-open runs, or broken BA fallbacks

  @p0 @dispatch @workflow @regression
  Scenario: Idle family ChiefFeedWorkflow signals ChiefWorkflow enqueue with the selected spec-ready order
    Given family "PLT" has an idle running ChiefWorkflow "chief-PLT" with running=0 and queued=0 and no active holds
    And intake contains a Gate-A-approved spec-ready order for card "PLT-266"
    When ChiefFeedWorkflow executes a feed tick for family "PLT"
    Then ChiefWorkflow "chief-PLT" receives the "enqueue" signal containing card_key "PLT-266", order_path, attempt_key, and task_id
    And ChiefWorkflow "chief-PLT" records the dispatch for "PLT-266" on its board
    And ChiefFeedWorkflow reports branch "dispatch" and next_card "PLT-266" only after the signal succeeds

  @p0 @dedupe @board-history @regression
  Scenario: Separate ChiefFeedWorkflow run skips orders already in chief board vm_dispatches even when the durable ledger is empty
    Given family "DEN" has an idle ChiefWorkflow "chief-DEN" whose board vm_dispatches already records finished card "DEN-128"
    And the durable feed dispatch ledger is empty on first deploy while "DEN-128" remains approved in intake
    When a new ChiefFeedWorkflow execution runs for family "DEN"
    Then ChiefFeedWorkflow skips "DEN-128" and sends zero "enqueue" signals for "DEN-128"

  @p0 @selection @held-orders @regression
  Scenario: Finished board dispatches and approved-but-held orders are skipped so selection dispatches the next spec-ready order
    Given family "PLT" has an idle ChiefWorkflow "chief-PLT" with historically finished dispatches recorded on its board
    And intake contains approved orders "AOUI-7", "AOUI-8", and "AOUI-9" marked with "Do not start until" or approval hold notes waiting on blockers
    And intake also contains Gate-A-approved spec-ready never-dispatched order "PLT-266"
    When ChiefFeedWorkflow executes a feed tick for family "PLT"
    Then ChiefFeedWorkflow skips the finished and held orders without hardcoded card IDs and signals "chief-PLT" enqueue for "PLT-266"

  @p0 @board @fail-closed @negative
  Scenario: Unreadable chief board fails closed in ChiefFeedWorkflow with zero dispatches and zero BA iterations
    Given querying the "chief-OPF" board fails and inspect returns board_unreadable true with running=0, queued=0, and idle false
    And intake contains a Gate-A-approved spec-ready order for family "OPF"
    When ChiefFeedWorkflow executes a feed tick for family "OPF"
    Then ChiefFeedWorkflow records idle false and branch "none" and sends zero "enqueue" signals and launches zero BA iterations

  @p0 @ba-fallback @idempotency @lend @regression
  Scenario: Empty selectable backlog for LEND resolves the configured lending Kaneo project and generates Gate A artifacts once per pending item
    Given family "LEND" has an idle "chief-LEND" board, zero selectable approved orders, shipped BA choreography refs resolved via production config, and a fake Kaneo transport
    When ChiefFeedWorkflow executes two consecutive feed ticks for family "LEND" before Gate A evaluates the generated item
    Then the first tick resolves family "LEND" to the configured lending Kaneo project "ELMS" without hardcoded logic
    And creates a Kaneo card in project "ELMS", a Gherkin feature file, a companion card spec, and an ORDERS v2 intake order with a standalone "Card:" line and Family "LEND" routed to Gate A without self-approval
    And reports status "submitted_to_gate_a" on the first tick while the second tick detects the pending BA item for "LEND" and creates no duplicate Gherkin file, order, or Kaneo card

  @p0 @ba-fallback @config-resolution @regression
  Scenario: Every feed family declared in BA choreography refs resolves to a configured Kaneo project via Twelve-Factor config
    Given the shipped BA choreography refs file and default production ChiefFeed configuration
    When Kaneo project resolution is evaluated for every configured feed family
    Then each family resolves to a configured Kaneo project ID and supports environment-variable override without code changes
    And an unconfigured project slug still fails explicitly without claiming Gate A submission

  @p0 @ba-fallback @error-handling @negative
  Scenario: Failure in any BA fallback step reports explicit failure status without claiming Gate A submission
    Given family "CON" has an idle "chief-CON" board, zero selectable approved orders, and a failing BA refs load or failing fake Kaneo tracker call
    When ChiefFeedWorkflow runs the empty-backlog BA fallback for family "CON"
    Then the BA fallback reports an explicit failure status rather than "submitted_to_gate_a" and leaves no unapproved partial order without a Card line
