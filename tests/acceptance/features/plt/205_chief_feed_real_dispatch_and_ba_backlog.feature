@PLT-267
Feature: ChiefFeedWorkflow real ChiefWorkflow dispatch, board query, durable dedupe, and BA backlog generation
  As the owner operating the platform orchestrator
  I want ChiefFeedWorkflow to query the real chief-<FAMILY> board, signal real ChiefWorkflow enqueue, dedupe durably across restarts, and generate real BA intake artifacts
  So that idle chiefs automatically receive approved work without duplicate dispatches or stubbed no-ops

  @p0 @enqueue
  Scenario: chief_feed_enqueue_order signals chief-<FAMILY> ChiefWorkflow enqueue and returns enqueued=true only after success
    Given a Gate-A-approved order for family "PLT"
    When chief_feed_enqueue_order runs against the Temporal client
    Then it signals workflow "chief-PLT" with "enqueue" and payload {card_key, order_path, attempt_key, task_id}
    And returns enqueued=true only after the signal succeeds and raises on signal failure

  @p0 @board
  Scenario: chief_feed_inspect_board queries real chief-<FAMILY> board and fails closed if unreadable
    Given a running chief-PLT workflow reporting running=0 and queued=0
    When chief_feed_inspect_board runs
    Then it returns running=0, queued=0, and idle=true
    And if the board query fails or is unreadable it fails closed with idle=false

  @p0 @dedupe
  Scenario: Cross-run and restart deduplication skips finished cards and selects the next approved order
    Given PLT-265 is already recorded in board vm_dispatches or the durable feed ledger and PLT-266 is approved
    When find_next_approved_order_for_family runs
    Then it skips PLT-265 by attempt_key and card_key and selects PLT-266

  @p0 @ba-backlog
  Scenario: Empty selectable backlog generates a BA card and order draft for Gate A without self-approval
    Given no selectable approved order exists for family "PLT" and valid 12-Factor BA refs config exists
    When ba_mvp_iteration_generate runs
    Then it writes a card and order draft to the intake folder with registry or "unmapped" IDs and never writes to order-approvals.json
    And enforces at most 1 pending BA draft per family

  @p0 @ba-error
  Scenario: Missing or unreadable BA refs config fails explicitly
    Given the configured BA refs path does not exist
    When ba_mvp_iteration_generate runs
    Then it raises an explicit error without silently succeeding

  @p0 @visibility @pause
  Scenario: Existing FeedBranch, FeedNextCard, FeedIdle search attributes and pause flag remain unchanged
    Given ChiefFeedWorkflow runs with paused=true or after a dispatch
    Then it uses only FeedIdle, FeedNextCard, and FeedBranch with zero new search attributes
