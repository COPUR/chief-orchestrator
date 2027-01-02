# DM-SOV 10/14 — Federated LoRA Aggregation Prototype (Simulation Only, `ORCH-44`)

- **Traceability**: `ORCH-44` / `UC-ORCH-BACKLOG` / `ORCH-FS-BACKLOG` / `ORCH-F-44`
- **Epic**: Decision-Model Data Sovereignty (`DM-SOV 10/14`, simulation-only federated LoRA adapter aggregation across simulated country partitions)
- **Implementation Module**: `src/orchestrator/decision_llm/federated_aggregation.py` (configured exclusively through `cfg["federated_aggregation"]` in `src/orchestrator/config.py`)
- **Operating Mode**: `simulation_only: true` and `synthetic_data_only: true` enforced fail-closed at configuration load time and runtime. No production or personal records are permitted, and zero network calls (`max_network_calls: 0`) occur.

---

## 1. Architecture & Partition Boundary Isolation

Each simulated country partition (default `AE` and `TR`) operates inside an isolated directory layout:

1. **Partition-Private Vault (`<partition_dir>/private/synthetic_records.jsonl`)**:
   - Holds synthetic decision-routing records (`simulation_only=true`, `data_origin="synthetic_only"`), including any partition-local prompt/completion text and sentinel markers.
   - Never exported, mounted, or read by the aggregator.
2. **Partition Outbound Boundary (`<partition_dir>/outbound/`)**:
   - Contains strictly two files (`ALLOWED_OUTBOUND_FILES`):
     - `adapter_weights.json`: pure finite floating-point LoRA low-rank matrices (`lora_a` `[rank, in_features]` and `lora_b` `[out_features, rank]`) per target module (`q_proj`, `v_proj`).
     - `adapter_manifest.json`: `federated-lora-manifest-v1` metadata (`country_partition`, `sample_count`, `lora_rank`, `lora_alpha`, `adapter_sha256`, `raw_records_included: false`, `simulation_only: true`, `data_origin: "synthetic_only"`) signed via **HMAC-SHA256**.

---

## 2. Cryptographic Pre-Aggregation Gate & FedAvg Reproduction

Before reading or averaging any tensor values, `aggregate_partition_bundles()` executes two fail-closed checks on every partition outbound directory:

1. **HMAC-SHA256 Manifest Verification (`verify_partition_manifest`)**:
   - Constant-time `hmac.compare_digest` verification of `signature` and `manifest_sha256` with a runtime key (`>= 16` bytes, never stored in git).
   - Constant-time verification that `sha256(adapter_weights.json)` equals `manifest.adapter_sha256`.
   - Enforces `simulation_only == true`, `data_origin == "synthetic_only"`, `raw_records_included == false`, distinct approved `country_partition` codes (`>= 2` partitions), and matching adapter dimensions.
2. **Partition Boundary Inspection (`inspect_boundary_for_raw_records`)**:
   - Rejects any unexpected file or subdirectory in `outbound/`.
   - Recursively rejects any raw-record field (`prompt`, `completion`, `text`, `records`, `raw_records`, `synthetic_records`, `examples`, `messages`, `transcript`, `raw_data`), any partition-private sentinel string, or any non-numeric/non-finite tensor entry.
3. **Sample-Weighted Federated Averaging (`FedAvg`)**:
   - Given partition sample counts $n_p$ and $N = \sum_p n_p$, reproduces the combined LoRA matrices:
     $$A_{\text{combined}} = \sum_{p} \frac{n_p}{N} A_p, \qquad B_{\text{combined}} = \sum_{p} \frac{n_p}{N} B_p$$
   - Persists `combined_adapter_weights.json`, `aggregation_receipt.json`, and an append-only hash-chained audit entry in `var/decision-llm/federated-aggregation-audit.jsonl`.

---

## 3. Local Safety Limits & RBAC

- **RBAC**: `federated.aggregate.run` and `federated.aggregate.read` restricted to authenticated `lead`, `orchestrator`, and `trainer` roles (`viewer`, `release-manager`, and anonymous callers fail closed).
- **Resource & I/O Caps**: `max_lora_rank: 32`, `max_tensor_elements: 65536`, `max_synthetic_records_per_partition: 500`, `max_memory_bytes: 16777216` (16 MiB), and zero-network I/O budget (`max_reads: 12`, `max_writes: 8`, `max_network_calls: 0`, `max_latency_ms: 500`).
