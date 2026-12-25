@UC-PLT-61 @PLT-FS-12 @PLT-F94 @PLT-163
Feature: Daily Cross-Repo PR Management Across All 8 Product-Family Repositories
  As the Platform Chief Orchestrator running inside the Linux VM
  I want a daily Temporal schedule that triages open PRs across all 8 product-family repositories using Gemini Carbon High, routes fixes to owning chiefs, hands Gate-B-ready PRs to GateBAutoMergeWorkflow, and reports idempotently to Kaneo and Telegram
  So that PR queues stay clean, safe, and autonomous without self-merging or manual approval prompts

  @UC-PLT-61 @PLT-FS-12 @PLT-F94 @p0 @schedule
  Scenario: Daily Temporal schedule is registered paused by default with Asia/Dubai 07:00 cron and SKIP overlap
    Given Temporal client in namespace "agentops"
    When ensure_daily_pr_schedule runs with default settings
    Then schedule "daily-cross-repo-pr-management" is created on queue "chief-plt" with cron "0 7 * * *", timezone "Asia/Dubai", overlap SKIP, and paused=true

  @UC-PLT-61 @PLT-FS-12 @PLT-F94 @p0 @config
  Scenario: All 8 product-family repositories are configured for daily PR management
    Given the daily PR management repository registry
    When the 8 product-family repos are listed
    Then den, con, opf, msf, lend, cbdc, plt, and chief-orchestrator are all present

  @UC-PLT-61 @PLT-FS-12 @PLT-F94 @p0 @triage
  Scenario: Triage command invokes agy with gemini-4-carbon-high, effort high, and required skills
    Given a PR triage prompt
    When build_triage_command runs
    Then "--model gemini-4-carbon-high" and "--effort high" are passed

  @UC-PLT-61 @PLT-FS-12 @PLT-F94 @p0 @triage @negative
  Scenario: Invalid model or effort fails closed
    Given an invalid effort "extreme" or empty model
    When build_triage_command runs
    Then it raises ValueError and never executes agy

  @UC-PLT-61 @PLT-FS-12 @PLT-F94 @p0 @routing
  Scenario: PR with conflicts, red CI, low coverage, or regression routes fix order to owning chief
    Given an open PR in "COPUR/EV_PnC_Consent_decision" with failing CI or coverage < 85%
    When daily PR triage runs
    Then a fix order is routed to "chief-con" and no force-push or merge occurs

  @UC-PLT-61 @PLT-FS-12 @PLT-F94 @p0 @review
  Scenario: Informational review comment is answered with masked evidence
    Given an open PR with an informational review comment
    When daily PR triage runs
    Then a masked reply is posted on the PR

  @UC-PLT-61 @PLT-FS-12 @PLT-F94 @p0 @review
  Scenario: Code-change review comment is routed to owning chief
    Given an open PR with a code-change review request
    When daily PR triage runs
    Then a fix order is routed to the owning family chief

  @UC-PLT-61 @PLT-FS-12 @PLT-F94 @p0 @cleanup
  Scenario: Duplicate or superseded PR is closed with explanatory audit comment and never merged
    Given an open PR marked duplicate or superseded by policy
    When daily PR triage runs
    Then the PR is closed with an audit comment and never merged

  @UC-PLT-61 @PLT-FS-12 @PLT-F94 @p0 @gate-b
  Scenario: Gate-B-ready PR is handed off to GateBAutoMergeWorkflow without self-merge or Telegram approval prompt
    Given an open PR with green CI, >= 85% bundle and per-module coverage, green manifest, and mergeable=true
    When daily PR triage runs
    Then it hands off to GateBAutoMergeWorkflow without self-merging or asking Ali for approval

  @UC-PLT-61 @PLT-FS-12 @PLT-F94 @p0 @gate-b @negative
  Scenario: PR with any red gate is never handed off to Gate B
    Given an open PR with min-module coverage 84.0%
    When daily PR triage runs
    Then it is NOT handed off to Gate B and is routed to the owning chief

  @UC-PLT-61 @PLT-FS-12 @PLT-F94 @p0 @idempotency
  Scenario: Idempotency per (run_date, repo, pr_number, head_sha, action_kind) prevents duplicate actions
    Given an action for (run_date, repo, pr_number, head_sha, action_kind) was already executed
    When the daily sweep runs again on the same date and head SHA
    Then the duplicate action is skipped idempotently

  @UC-PLT-61 @PLT-FS-12 @PLT-F94 @p0 @reporting
  Scenario: Quiet day writes ORCH Kaneo summary and stays quiet on Telegram
    Given zero PR actions were taken during the daily sweep
    When reporting runs
    Then an ORCH daily summary is written to Kaneo
    And zero Telegram messages are sent

  @UC-PLT-61 @PLT-FS-12 @PLT-F94 @p0 @security @portability
  Scenario: Outbound payloads mask secrets and module has zero Mac dependencies
    Given outbound PR, Kaneo, and Telegram payloads containing a token
    When formatted and scanned for Mac-only references
    Then secrets are masked and zero limactl, /Users/, or keychain references exist
