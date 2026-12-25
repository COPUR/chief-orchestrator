@PLT-169 @UC-PLT-65 @PLT-FS-16 @PLT-F105
Feature: Gate A Runtime Wiring and Hardening
  As the platform orchestrator
  I want a dedicated Gate A control-plane worker on task queue gate-a with fail-closed adapters, Kaneo comments, multi-repo registry, safe Telegram delivery, and sole-writer 0444 approvals
  So that automated Gate A runs isolated from family chief workers on the Lima VM.

  Scenario: Family chief worker does NOT register GateAAutomationWorkflow or run_gate_a_activity
    When the family chief Temporal worker registry is inspected
    Then GateAAutomationWorkflow is NOT in WORKFLOWS and run_gate_a_activity is NOT in ACTS

  Scenario: Dedicated gate-a worker runs on task queue gate-a with concurrency capped at 2
    When the dedicated Gate A control-plane worker is constructed
    Then its task queue is "gate-a" and max_concurrent_activities is at most 2

  Scenario: Runtime workflow ID equals draft_sha256 for idempotent draft processing
    Given a draft order file on disk
    When the runtime workflow ID is computed
    Then it equals the 64-hex SHA-256 hash of the draft so the same draft is never processed twice

  Scenario: Intake-folder watcher and 30-minute sweep start GateAAutomationWorkflow for unapproved drafts
    Given an unapproved draft file in the intake folder
    When the intake watcher and 30-minute sweep run
    Then GateAAutomationWorkflow is started on task queue "gate-a" with workflow ID equal to draft_sha256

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

  Scenario: Safe sole-writer preserves existing entries and notes at mode 0444
    Given an existing 0444 order-approvals.json with notes and prior approvals
    When the safe sole-writer appends an orchestrator-gate-a approval
    Then all prior entries and notes are preserved and file mode remains 0444

  Scenario: Safe sole-writer fails closed on corrupt JSON
    Given a corrupt order-approvals.json file
    When the safe sole-writer runs
    Then it fails closed without overwriting the file

  Scenario: Setup script installs dedicated chief-orch-worker@gate-a as sole approvals writer
    When deploy/vm/setup-chief-workers.sh is inspected
    Then it installs chief-orch-worker@gate-a with sole-writer approvals permissions and watcher/sweep wiring

  Scenario: Gate A core and worker modules contain zero hard-coded model or provider names
    When gate_a_automation.py and gate_a_worker.py are scanned
    Then zero hard-coded vendor model or provider names are present
