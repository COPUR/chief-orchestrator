@UC-PLT-135 @PLT-FS-86 @PLT-F185 @PLT-252
Feature: GitHub Issues label and PR write-back, zero-Kaneo guard, and SmartDock cutover seeding
  As the owner cutting SmartDock over to GitHub-Issues-native intake
  I want status labels and a single PR comment maintained on GitHub Issues with zero Kaneo writes and open SMD cards seeded once
  So that COPUR/SmartDock Issues reflect live delivery state without duplicate comments, premature closure, or duplicate wave-1 dispatch

  @UC-PLT-135 @PLT-FS-86 @PLT-F185 @p0 @happy-path @writeback
  Scenario: Issue transitions through single-active agent labels, updates one marker PR comment, and closes only after PR merge
    Given repository "COPUR/SmartDock" configures ready_label "ready-for-agent" and status labels "agent-claimed", "agent-in-progress" and "agent-blocked"
    When issue 24 ("SMD-24") is claimed, begins execution, and opens pull request "COPUR/SmartDock#88"
    Then claim replaces "ready-for-agent" with "agent-claimed", execution replaces "agent-claimed" with "agent-in-progress" (leaving 1 agent status label), and 1 marker comment links "COPUR/SmartDock#88"
    And subsequent PR updates edit that same marker comment in place without creating a second comment
    And while pull request 88 is unmerged a completion write-back is refused with code "pr_not_merged"
    And once pull request 88 merges with confirmed merge SHA "9f8e7d6", issue 24 is closed as "completed" and all agent status labels are removed

  @UC-PLT-135 @PLT-FS-86 @PLT-F185 @p0 @zero-kaneo @security
  Scenario: GitHub-sourced repository performs zero Kaneo writes or reads across intake, dispatch, workflows and Gate B
    Given repository "COPUR/SmartDock" has source "github"
    When item "SMD-24" runs through claim, chief dispatch, workflow status updates, Gate B blocked report, and Gate B merge completion
    Then zero HTTP or SQL calls are sent to Kaneo
    And any direct call to the Kaneo client for "COPUR/SmartDock" raises "ZeroKaneoGuardError" before I/O

  @UC-PLT-135 @PLT-FS-86 @PLT-F185 @p0 @cutover-seeding @dry-run
  Scenario: Cutover seed script defaults to dry-run and inspects live open SMD card states without writing
    Given open SmartDock cards include in-flight cards ("SMD-10", "SMD-11", "SMD-13", "SMD-14", "SMD-16" with open PRs; "SMD-12", "SMD-15" held) and open backlog cards while completed cards are done
    When the cutover seed script runs without "--apply"
    Then it checks card and PR states dynamically at run time, previews the issues and claim_ledger rows to create, and writes zero GitHub Issues or database rows

  @UC-PLT-135 @PLT-FS-86 @PLT-F185 @p0 @cutover-seeding @idempotency
  Scenario: Cutover seed script with --apply creates one issue per open SMD card, seeds in-flight claims, never sets ready-for-agent, and creates zero duplicates on rerun
    Given open (not done) SmartDock cards include in-flight "SMD-10", "SMD-11", "SMD-12", "SMD-13", "SMD-14", "SMD-15", "SMD-16" and open unstarted SMD cards
    When the owner runs the cutover seed script once with "--apply" and then reruns it with "--apply"
    Then each open SMD card has exactly 1 GitHub Issue in "COPUR/SmartDock" with board title/content, link "https://github.com/users/COPUR/projects/38", and a hidden idempotency marker
    And zero seeded issues receive label "ready-for-agent"
    And in-flight cards receive their single matching agent status label ("agent-in-progress" or "agent-blocked") and are seeded in PostgreSQL claim_ledger
    And the rerun creates zero duplicate issues, comments, or claim_ledger rows

  @UC-PLT-135 @PLT-FS-86 @PLT-F185 @p0 @security @masking
  Scenario: Outbound GitHub Issue write-back masks credential substrings cleanly
    Given a blocked gate diagnostic for issue 24 ("SMD-24") accidentally contains a token-like credential string
    When "GitHubSink" transitions issue 24 to "agent-blocked" and updates the marker comment
    Then all secret substrings are redacted by "orchestrator.mask.mask" before transmission or audit logging
