@PLT-169 @UC-PLT-65 @PLT-FS-16 @PLT-F105
Feature: Gate A Runtime Wiring and Hardening
  As the platform orchestrator
  I want Gate A wired into the live worker, fail-closed adapters, Kaneo comments, multi-repo registry, safe Telegram delivery, and privileged 0444 approvals writer
  So that automated Gate A runs safely in production on the Lima VM.

  Scenario: Worker registers GateAAutomationWorkflow and run_gate_a_activity
    When the Temporal worker registry is inspected
    Then GateAAutomationWorkflow is in WORKFLOWS and run_gate_a_activity is in ACTS

  Scenario: Intake bridge poll triggers GateAAutomationWorkflow idempotently for unapproved drafts
    Given an intake draft without a valid SHA-256 approval
    When intake bridge poll_once runs with a Gate A trigger hook
    Then GateAAutomationWorkflow is triggered idempotently per card_key and order_sha256

  Scenario: AdapterRegistry fails closed on unknown provider
    When AdapterRegistry resolves an unknown provider name
    Then an unknown-provider error is raised instead of falling back to stub

  Scenario: Real provider adapter executes role config with shell=False and fails closed on bad JSON
    Given a configured subprocess provider adapter
    When the subprocess returns valid JSON or invalid JSON
    Then valid JSON produces structured verdicts and invalid JSON or non-zero exit fails closed

  Scenario: Gate A posts secret-redacted decision comments to Kaneo
    Given a Gate A decision with role metadata and order sha256
    When Kaneo decision comment posting runs
    Then the comment includes status, role metadata, order sha256, and redacts any secrets

  Scenario: Multi-repo RepoRegistry allows PLT multi-repo set and derives families from config
    Given RepoRegistry built from config/orchestrator.yaml
    Then PLT accepts COPUR/chief-orchestrator, COPUR/EV_PNC_docs, and COPUR/n8n-mcp
    And unknown or mismatched repos fail closed

  Scenario: Telegram env loader supports TELEGRAM_ALLOWED_CHAT_ID and writes state only on success
    Given a telegram.env file with TELEGRAM_ALLOWED_CHAT_ID and TELEGRAM_BOT_TOKEN
    When Telegram delivery fails
    Then last_sent_date is NOT written and sent is False

  Scenario: Safe privileged approvals writer preserves existing entries and notes at mode 0444
    Given an existing 0444 order-approvals.json with notes and prior approvals
    When the safe privileged approvals writer appends an orchestrator-gate-a approval
    Then all prior entries and notes are preserved and file mode remains 0444

  Scenario: Safe privileged approvals writer fails closed on corrupt JSON
    Given a corrupt order-approvals.json file
    When the safe privileged approvals writer runs
    Then it fails closed without overwriting the file

  Scenario: Setup script installs privileged approvals writer helper compatible with non-root worker
    When deploy/vm/setup-chief-workers.sh is inspected
    Then it installs the privileged approvals writer helper for non-root alicopur workers
