@UC-PLT-135 @PLT-FS-86 @PLT-F185 @PLT-252
Feature: GitHub status and PR write-back, zero-Kaneo guard, sync exclusion and SmartDock cutover seeding
  As the owner cutting SmartDock over to GitHub-native intake
  I want status and PR links written back to GitHub with zero Kaneo writes, sync exclusion enforced, and in-flight SMD cards seeded
  So that board 38 reflects live delivery state without Kaneo interference or duplicate dispatch of wave-1 cards

  @UC-PLT-135 @PLT-FS-86 @PLT-F185 @p0 @happy-path @writeback
  Scenario: Board item moves through In Progress and In Review with PR link, and moves to Done only after PR merge
    Given repository "COPUR/SmartDock" maps claimed to "In Progress", in_review to "In Review", blocked to "Blocked", done to "Done", and PR field to "PR"
    When item "SMD-24" is claimed and opens pull request "COPUR/SmartDock#88"
    Then board 38 item for "SMD-24" is updated to status "In Review" and text field "PR" is set to "COPUR/SmartDock#88"
    And while pull request 88 is unmerged a "done" write-back request is refused with code "pr_not_merged"
    And once pull request 88 merges with confirmed merge SHA "9f8e7d6", board 38 status updates to "Done"

  @UC-PLT-135 @PLT-FS-86 @PLT-F185 @p0 @zero-kaneo @security
  Scenario: GitHub-sourced repository performs zero Kaneo writes or reads across intake, dispatch and Gate B
    Given repository "COPUR/SmartDock" has source "github"
    When item "SMD-24" runs through claim, chief dispatch, Gate B blocked report, and Gate B merge completion
    Then zero HTTP or SQL calls are sent to Kaneo
    And any direct call to the Kaneo client for "COPUR/SmartDock" raises "ZeroKaneoGuardError" before I/O

  @UC-PLT-135 @PLT-FS-86 @PLT-F185 @p0 @sync-exclusion @fail-closed
  Scenario: Kaneo-to-GitHub sync excludes SmartDock board 38 and enabling intake fails closed if exclusion is missing
    Given repository "COPUR/SmartDock" is configured with source "github" and board 38
    When the sync job queries "GET /api/intake/sync-exclusions"
    Then board 38 for "COPUR/SmartDock" is listed as excluded while "kaneo"-source boards remain eligible
    And if board 38 is not registered in the active sync exclusion set, enabling intake for "COPUR/SmartDock" is rejected with HTTP status 409

  @UC-PLT-135 @PLT-FS-86 @PLT-F185 @p0 @cutover-seeding @idempotency
  Scenario: Seeding first-wave SmartDock cards prevents duplicate claim and dispatch after intake is enabled
    Given first-wave cards "SMD-10", "SMD-11", "SMD-12", "SMD-13", "SMD-14", "SMD-15" and "SMD-16" are seeded via "POST /api/intake/config/repos/smartdock/seed-claims" by role "owner"
    When SmartDock intake is enabled and board 38 is polled while those items match ready or active statuses
    Then all seven seeded cards return "already_claimed" and zero duplicate orders or workflows are created
    And repeating the seed call is idempotent and writes an append-only audit record

  @UC-PLT-135 @PLT-FS-86 @PLT-F185 @p0 @security @masking
  Scenario: Outbound GitHub write-back masks credential substrings and handles sink failures cleanly
    Given a blocked gate diagnostic for "SMD-24" accidentally contains a token-like credential string
    When "GitHubSink" renders and delivers the blocked status and issue/PR update
    Then all secret substrings are redacted by "orchestrator.mask.mask" before transmission or audit logging
