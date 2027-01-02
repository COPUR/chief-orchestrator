@UC-PLT-63 @PLT-FS-14 @PLT-F96 @PLT-166
Feature: Local Deterministic DSM-6 Masking Quality Audit (Zero Egress, Counts Only)
  As the Platform Security and Data Science teams
  I want a deterministic, zero-egress local Python audit comparing raw vs masked logs strictly in memory and emitting counts-only audit.json
  So that masking precision and PII leaks are measured without raw text ever leaving the machine

  @UC-PLT-63 @PLT-FS-14 @PLT-F96 @p0 @pairing
  Scenario: Pairs raw and masked logs by identical filename and ignores MANIFEST.json and unmatched raw files
    Given 3 raw log files and 2 matching masked log files plus MANIFEST.json
    When pair_log_files runs
    Then 2 pairs are returned and unpaired_raw_count is 1

  @UC-PLT-63 @PLT-FS-14 @PLT-F96 @p0 @sampling
  Scenario: Deterministic seeded sampling stratifies by PLATE, CARD, PHONE, NAME plus random subset
    Given paired synthetic logs with <PLATE>, <CARD>, <PHONE>, <NAME>, and unmasked records
    When sample_records runs twice with the same seed
    Then both runs produce identical sample counts and stratified breakdown

  @UC-PLT-63 @PLT-FS-14 @PLT-F96 @p0 @metrics
  Scenario: Computes per-type precision, recall, real PII leak count, and recommendation
    Given paired raw and masked records in memory
    When run_masking_audit evaluates them
    Then audit.json contains per-type precision and recall for PLATE, CARD, PHONE, NAME, real_pii_leak_count, and recommendation

  @UC-PLT-63 @PLT-FS-14 @PLT-F96 @p0 @permissions
  Scenario: Output directory is created with chmod 700
    Given a target audit output directory
    When run_masking_audit writes audit.json
    Then the output directory has permissions 0700

  @UC-PLT-63 @PLT-FS-14 @PLT-F96 @p0 @zero-egress
  Scenario: Static AST import guard forbids HTTP, socket, RPC, cloud SDK, and LLM imports
    Given src/orchestrator/masking_audit.py
    When its AST imports are inspected
    Then zero forbidden network or LLM modules are imported

  @UC-PLT-63 @PLT-FS-14 @PLT-F96 @p0 @zero-egress
  Scenario: Mandatory no-egress test blocks all sockets and verifies zero canary raw strings in outputs
    Given synthetic fixtures containing unique canary raw strings and monkeypatched socket failing on connect
    When run_masking_audit executes
    Then zero socket connect attempts occur and stdout, stderr, logs, and audit.json contain zero canary strings

  @UC-PLT-63 @PLT-FS-14 @PLT-F96 @p0 @triple-gate
  Scenario: Triple gate on audit.json runs mask.py, gitleaks, and extended sk- scan and fails closed
    Given an audit.json output file
    When triple_gate_audit_json runs
    Then clean output passes with 0 hits and any non-zero hit fails closed with counts only

  @UC-PLT-63 @PLT-FS-14 @PLT-F96 @p0 @locked-eval
  Scenario: Locked eval v2m SHA-256 is verified before and after execution
    Given locked eval v2m with expected SHA-256 47c0ebdd5ea95a290222e6d092ea8c571f1e0de206409da629fcc2c97740fb45
    When the checksum mismatches
    Then run_masking_audit aborts fail-closed

  @UC-PLT-63 @PLT-FS-14 @PLT-F96 @p0 @recommendation
  Scenario: High leak count triggers quarantine recommendation while low precision triggers fix the masker
    Given synthetic paired records with a real PII leak
    When run_masking_audit evaluates them
    Then recommendation is "quarantine"

  @UC-PLT-63 @PLT-FS-14 @PLT-F96 @p0 @portability
  Scenario: Audit module contains zero Mac dependencies
    Given src/orchestrator/masking_audit.py
    When scanned for Mac-only references
    Then zero limactl, /Users/, or keychain references exist
