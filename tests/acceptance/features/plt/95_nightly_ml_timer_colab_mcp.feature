@UC-PLT-62 @PLT-FS-13 @PLT-F95 @PLT-165
Feature: Nightly ML Training Timer and Colab Adapter Pipeline
  As the Platform ML Engineering team
  I want a reproducible nightly ML training pipeline with a systemd timer (01:00 Europe/Istanbul, Persistent=false), Colab CLI/MCP adapter, triple leak gate, locked eval v2 integrity check, per-night unit budget guard, guaranteed runtime teardown, and strict advisory KEEP/REVERT reporting
  So that nightly fine-tuning runs safely on the Linux VM with zero secret leaks, zero eval contamination, and bounded compute spend

  @UC-PLT-62 @PLT-FS-13 @PLT-F95 @p0 @data
  Scenario: Data builder creates a new runNdata folder and never overwrites an existing run
    Given run4data already exists
    When next_run_data_dir runs
    Then it selects run5data and never overwrites run4data

  @UC-PLT-62 @PLT-FS-13 @PLT-F95 @p0 @security
  Scenario: Triple leak gate detects secrets including sk- tokens and records counts only
    Given a staged dataset containing an "sk-" API key pattern
    When run_triple_leak_gate runs
    Then it fails closed with hit count > 0 and never includes the matched secret string in its output

  @UC-PLT-62 @PLT-FS-13 @PLT-F95 @p0 @eval
  Scenario: Locked eval v2m SHA-256 is verified before and after the run
    Given locked eval v2m with expected SHA-256 47c0ebdd5ea95a290222e6d092ea8c571f1e0de206409da629fcc2c97740fb45
    When verify_locked_eval_v2 checks the file
    Then a matching hash passes and any tampered hash fails closed

  @UC-PLT-62 @PLT-FS-13 @PLT-F95 @p0 @eval
  Scenario: Zero overlap between training data and locked eval v2m is enforced
    Given a training row sharing an id, source_hash, exact prompt, or normalized prefix with locked eval v2m
    When check_zero_overlap runs
    Then it fails closed with overlap > 0

  @UC-PLT-62 @PLT-FS-13 @PLT-F95 @p0 @budget
  Scenario: Per-night unit budget guard aborts before creating runtime when balance is insufficient
    Given included Pro+ balance is 5.0 units and per-night budget is 10.0 units
    When run_nightly_pipeline checks units before the run
    Then it aborts without creating a Colab runtime

  @UC-PLT-62 @PLT-FS-13 @PLT-F95 @p0 @teardown
  Scenario: Runtime is always deleted in teardown even when training fails
    Given a Colab runtime is created and SFT training raises an error
    When run_nightly_pipeline unwinds
    Then delete_runtime is called and list_runtimes confirms 0 active runtimes

  @UC-PLT-62 @PLT-FS-13 @PLT-F95 @p0 @keep-revert
  Scenario: Strict advisory KEEP requires beating run4_sft on all 3 metrics and zero drops on areas with n>=5
    Given candidate beats run4_sft on balanced accuracy, macro-F1, and change-request recall with no area n>=5 lower
    When evaluate_keep_or_revert runs
    Then decision is "KEEP" (advisory only, never auto-promoted)

  @UC-PLT-62 @PLT-FS-13 @PLT-F95 @p0 @keep-revert @negative
  Scenario: Strict advisory REVERT triggers if any area with n>=5 drops even by 0.01
    Given candidate beats run4_sft on all 3 global metrics but area "payments" (n=12) drops by 0.01
    When evaluate_keep_or_revert runs
    Then decision is "REVERT"

  @UC-PLT-62 @PLT-FS-13 @PLT-F95 @p0 @drive
  Scenario: Drive upload supports dry-run verification inside runtime
    Given dry_run is true for Drive upload
    When the pipeline reaches step 7
    Then it records dry_run_ok without modifying live Drive

  @UC-PLT-62 @PLT-FS-13 @PLT-F95 @p0 @telegram
  Scenario: Anonymous Turkish Telegram summary is masked and capped at 600 chars
    Given a completed nightly run result
    When format_turkish_telegram_summary runs
    Then the message is <= 600 chars, contains no secrets, and is in Turkish

  @UC-PLT-62 @PLT-FS-13 @PLT-F95 @p0 @systemd
  Scenario: Systemd timer uses 01:00 Europe/Istanbul and Persistent=false
    Given deploy/vm/nightly-ml/nightly-ml-training.timer
    When inspected
    Then it specifies "01:00:00 Europe/Istanbul" and "Persistent=false"

  @UC-PLT-62 @PLT-FS-13 @PLT-F95 @p0 @adapter
  Scenario: Colab CLI adapter is primary and MCP adapter interface is defined without Vertex/ADC/API keys
    Given ColabCliAdapter and ColabMcpAdapter
    When inspected
    Then ColabMcpAdapter targets https://colaboratory.googleapis.com/mcp with OAuth only

  @UC-PLT-62 @PLT-FS-13 @PLT-F95 @p0 @portability
  Scenario: Nightly ML module and deploy scripts contain zero Mac dependencies
    Given src/orchestrator/nightly_ml.py and deploy/vm/nightly-ml/nightly.sh
    When scanned for Mac-only references
    Then zero limactl, /Users/, or keychain references exist
