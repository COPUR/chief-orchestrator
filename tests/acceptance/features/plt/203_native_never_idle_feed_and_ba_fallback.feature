@PLT-264
Feature: Native Temporal never-idle chief feed schedule and BA MVP-iteration fallback
  As the owner operating the platform orchestrator
  I want a native Temporal Schedule and ChiefFeedWorkflow for every chief family with BA MVP-iteration fallback
  So that idle chiefs automatically receive the next Gate-A-approved order or trigger BA backlog generation without manual nudging

  @p0 @schedule
  Scenario: Native Temporal Schedule covers all configured chief families in agentops
    Given the chief feed schedule configuration for chief-PLT, chief-DEN, chief-CON, chief-OPF, chief-MSF, chief-LEND, chief-PLT-BA, and chief-BDAT-BA
    When the feed schedule specs are built for namespace "agentops"
    Then each family has workflow ID "/plt/orchestrator/chief-feed/v01/{family}" with interval, pause flag, and optional family-idle signal

  @p0 @dispatch
  Scenario: Idle chief board enqueues next spec-ready Gate-A-approved order
    Given a chief family board with running=0 and queued=0 and an approved unheld order
    When ChiefFeedWorkflow runs a feed tick
    Then it enqueues the next order once with an idempotent attempt key and sets branch to "dispatch"

  @p0 @busy
  Scenario: Busy chief board does not enqueue additional work
    Given a chief family board with running=1 or queued=1
    When ChiefFeedWorkflow runs a feed tick
    Then it enqueues nothing and sets branch to "none"

  @p0 @pause @hold
  Scenario: Paused feed or active family hold suppresses dispatch
    Given the feed pause flag is enabled or a family hold marker is active
    When ChiefFeedWorkflow runs a feed tick
    Then it enqueues nothing and sets branch to "none"

  @p0 @ba-fallback
  Scenario: Empty ready backlog launches BA MVP-iteration child workflow
    Given an idle chief family with zero Gate-A-approved ready orders
    When ChiefFeedWorkflow runs a feed tick
    Then it launches BaMvpIterationWorkflow using 12-Factor external BA/choreography config refs
    And assigns registry-only IDs or "unmapped" and routes output back via Gate A with branch "ba-iteration"

  @p0 @visibility
  Scenario: ChiefFeedWorkflow exposes idle, last_dispatch, next_card, and branch via query and search attributes
    Given ChiefFeedWorkflow has completed a tick
    When the state query is invoked
    Then it returns idle, last_dispatch, next_card, and branch in ("dispatch", "ba-iteration", "none")

  @p0 @idempotency
  Scenario: Duplicate feed tick with the same card and attempt key is idempotent
    Given a card has already been enqueued with attempt key "PLT-264:sha1"
    When another feed tick or family-idle signal arrives for the same card
    Then it does not enqueue a duplicate dispatch

  @p0 @tier @namespace
  Scenario: Feed preserves PLT-259 capability tier and aligns with fam-* namespaces provider-agnostically
    Given a ready order carrying capability_tier "elevated" for family "PLT"
    When ChiefFeedWorkflow enqueues the order
    Then the enqueue payload preserves capability_tier "elevated" with zero hard-coded vendor model names
