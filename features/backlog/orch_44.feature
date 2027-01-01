@ORCH-44 @UC-ORCH-BACKLOG @ORCH-FS-BACKLOG @ORCH-F-44 @kaneo-backlog
Feature: Federated LoRA adapter aggregation simulation prototype across country partitions (DM-SOV 10/14)
  As the accountable data-sovereignty owner
  I want a local, simulation-only federated averaging prototype over signed synthetic-only LoRA adapter bundles from two country partitions
  So that combined LoRA weights are deterministically reproduced while guaranteeing zero raw records cross partition boundaries, enforcing cryptographic manifest verification before aggregation, and staying within local resource and I/O safety limits

  @happy @journey @fedavg @partition-boundary
  Scenario: Two simulated country partitions train on synthetic data locally and aggregate signed LoRA adapters via FedAvg without raw records crossing boundaries
    Given federated aggregation configuration loaded exclusively through the single configuration loader with simulation_only and synthetic_data_only enabled
    And an authenticated lead, orchestrator, or trainer actor authorized for "federated.aggregate.run"
    And two isolated simulated country partitions "AE" and "TR" holding private synthetic records with partition-local sentinel strings
    When each partition derives a local LoRA adapter, exports a boundary-checked bundle with an HMAC-SHA256 signed manifest, and runs the Temporal federated aggregation workflow
    Then signed manifests and adapter SHA-256 digests are verified before aggregation and sample-weighted FedAvg reproduces the exact combined LoRA adapter tensors
    And zero raw synthetic records or partition-local sentinel tokens appear in any outbound partition bundle, manifest, combined adapter artifact, or hash-chained audit entry
    And local resource caps (rank, tensor elements, memory bytes, and zero-network I/O budget) are satisfied and documented in the committed prototype report

  @negative @fail-closed @boundary-smuggling @manifest-tamper
  Scenario: Raw record leakage across partition boundaries, unsigned or tampered manifests, incompatible shapes, or non-synthetic flags fail closed
    Given a partition bundle containing smuggled raw record fields or sentinel text, an invalid or missing HMAC-SHA256 manifest signature, tampered adapter weights, non-synthetic metadata, duplicate partitions, or mismatched LoRA shapes
    When partition boundary verification or federated aggregation runs
    Then it fails closed with an explicit FederatedAggregationError before combining weights and writes zero combined adapter artifacts

  @security @rbac @single-loader @safety-limits
  Scenario: RBAC, single-loader configuration invariants, audit hash-chain tamper detection, and local safety limits fail closed
    Given unprivileged actors, invalid single-loader "federated_aggregation" configuration, tampered audit chain entries, or safety/I/O budget overruns
    When federated aggregation execution, audit verification, or configuration loading runs
    Then unauthorized actors, unsafe configuration values, tampered hash chains, and resource or I/O budget breaches fail closed

  @idempotency
  Scenario: Re-running federated aggregation for the same run identifier and signed partition bundles is deterministic and idempotent
    Given a completed federated aggregation simulation run for two signed country partition bundles
    When the same federated aggregation run executes again with identical signed partition bundles
    Then it returns "idempotent_replay" true with the identical "combined_adapter_sha256" and appends zero duplicate artifacts or audit entries
