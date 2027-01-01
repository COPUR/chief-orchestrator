# DM-SOV 9/14 — Federated Two-Country Decision-Model Target: Architecture Design Note (`ORCH-43`)

> **STATUS: ROADMAP ONLY — marked roadmap, nothing claimed as running.**
> This document defines the **target roadmap architecture** for multi-country, sovereignty-preserving decision-model scaling across one banking group with subsidiaries in **Türkiye (`TR`)** and the **UAE (`AE`)**. No cross-country federated training or live multi-country inference pipeline is deployed or running today; live rollout stays blocked behind `cfg["federated_two_country_design"]["deployment_stop_order_active"] = true` (`allow_live_deployment = false`) until explicitly lifted by the human owner.

- **Traceability**: `ORCH-43` / `UC-ORCH-BACKLOG` / `ORCH-FS-BACKLOG` / `ORCH-F-43`
- **Epic**: Decision-Model Data Sovereignty (`DM-SOV 9/14`, target federated two-country design note)
- **Governance Stop-Order Debts Cleared**: `DEBT-ORCH-CD7307AC`, `DEBT-ORCH-36A6BA22`, `DEBT-ORCH-4694F7D6` (enforced fail-closed via `deployment_stop_order_active: true` and `assert_live_rollout_authorized()`)
- **Verification Module**: `src/orchestrator/decision_llm/federated_two_country_design.py` (configured exclusively through `cfg["federated_two_country_design"]` in `src/orchestrator/config.py`)

---

## 1. Two-Country Subsidiary Topology (`TR` and `AE` Active-Active Pairs — Roadmap)

| Subsidiary | Country Code | Active-Active Sovereign Dual-Site Pair | Raw-Data Egress Across Border | Dedicated Cryptographic Key Alias |
|---|---|---|---|---|
| Türkiye Subsidiary | `TR` | `tr-west-1` (`tr-dc1-primary`) <-> `tr-central-1` (`tr-dc2-active`) | **Forbidden (`0` raw records)** | `kms/tr-subsidiary-sovereignty-cmk-v1` |
| UAE Subsidiary | `AE` | `ae-north-1` (`ae-dc1-primary`) <-> `ae-south-1` (`ae-dc2-active`) | **Forbidden (`0` raw records)** | `kms/ae-subsidiary-sovereignty-cmk-v1` |

- Within each country, synchronous raw-data replication stays strictly inside the domestic active-active pair (verified fail-closed by `DM-SOV 11/14`, `ORCH-45` `in_country_replication.py`).
- Neither subsidiary can read, decrypt, or access the other subsidiary's raw decision records or KMS keys.

---

## 2. Shared Open-Weight Base Model & In-Country LoRA Training (Roadmap)

1. **Shared Open-Weight Base Model (`Qwen/Qwen3.5-9B` / `Qwen3.5-9B`)**:
   - Identical pinned open-weight base model artifacts are mirrored into each subsidiary's sovereign environment and verified by SHA-256 digest before use.
   - Base weights stay frozen; all institutional learning happens via low-rank adaptation (LoRA) weight deltas.
2. **In-Country LoRA Training on Anonymized Data**:
   - Raw decision logs never leave `TR` or `AE`.
   - Each subsidiary executes local anonymization (`ORCH-35`), triple leak scanning (`gitleaks` + extended secret/PII patterns), and in-country LoRA fine-tuning inside its own sovereign boundary.

---

## 3. Adapter-Only Cross-Border Transfer, Four-Eyes Approval & Group FedAvg (Roadmap)

1. **Adapter-Only Cross-Border Transfer Behind Signed Hashed Manifest & Four-Eyes Approval**:
   - Only finite floating-point LoRA adapter weight tensors (`lora_a`, `lora_b`) may cross the country border to the group aggregation plane (`raw_data_egress_allowed: false`).
   - Every outbound adapter bundle carries an **HMAC-SHA256 signed hashed manifest** (`ORCH-36` / `ORCH-44`) pinning exact file hashes and requires **four-eyes human approval** (two distinct authorized human approvers — creator and independent country sovereignty approver) prior to export.
2. **Group Federated Averaging (`FedAvg`)**:
   - The group aggregation plane verifies every country manifest signature, adapter SHA-256 digest, and zero-raw-record boundary invariant before computing sample-weighted `FedAvg` across `TR` and `AE` adapters (`ORCH-44` simulation prototype).
3. **Signed Group Adapter Redistribution & Per-Country Local Adapter**:
   - The combined group adapter is signed and redistributed back to `TR` and `AE`.
   - Each subsidiary retains a **per-country local adapter** layered on top of the redistributed group adapter so domestic regulatory, language, and banking policy nuances stay strictly inside the country boundary.

---

## 4. Per-Country and Group Locked Eval & Keep-or-Revert Gate (Roadmap)

- **Dual-Tier Locked Evaluation**:
  - Each country (`TR`, `AE`) maintains an immutable SHA-256 locked domestic evaluation set, and the group plane maintains a locked group benchmark.
- **Automatic `keep-or-revert`**:
  - A redistributed group adapter or updated country-local adapter is promoted ONLY if BOTH the group locked eval AND the subsidiary's domestic locked eval meet quality and recall thresholds without regression; any regression triggers automatic `keep-or-revert` rollback to the previous champion adapter.

---

## 5. Per-Country Keys, Audit Store, Accountable Human & Local Regulator Audit (Roadmap)

1. **Per-Country Cryptographic Keys**:
   - `TR` (`kms/tr-subsidiary-sovereignty-cmk-v1`) and `AE` (`kms/ae-subsidiary-sovereignty-cmk-v1`) maintain strictly disjoint HSM/KMS key hierarchies; cross-country key sharing fails closed (`shared_country_key_forbidden`).
2. **Per-Country Audit Store & Human Accountable**:
   - Each subsidiary runs an independent local append-only, hash-chained AAA audit store (`ORCH-40`) recording every access, upload, download, export approval, and teardown event alongside the group audit chain.
   - Each country (`country_sovereignty_officer_tr`, `country_sovereignty_officer_ae`) and the group (`group_sovereignty_owner`) name an explicit **human `Accountable (A)`** (`ORCH-46` RACI); the model is **never** Accountable.
3. **Local Regulator Audit Readiness**:
   - Domestic banking and data protection regulators in Türkiye (`TR_BANKING_AND_DATA_PROTECTION_AUTHORITY`) and the UAE (`AE_BANKING_AND_DATA_PROTECTION_AUTHORITY`) can inspect complete sovereign evidence packs (anonymization logs, signed manifests, four-eyes approvals, synchronous active-active proofs, locked eval outcomes, and hash-chained AAA logs) entirely inside their own jurisdiction with zero cross-border raw-data dependency.

---

## 6. Governance Stop-Order Gate & Zero-Network I/O Budget

- **Stop-Order Control (`DEBT-ORCH-CD7307AC`, `DEBT-ORCH-36A6BA22`, `DEBT-ORCH-4694F7D6`)**: `deployment_stop_order_active` defaults to `true` and `allow_live_deployment` defaults to `false` in `src/orchestrator/config.py`. `assert_live_rollout_authorized()` blocks any live rollout fail-closed (`stop_order_hold_active`) until the human owner explicitly lifts the stop order with a non-self-approved `design_sha256`-matched sign-off.
- **RBAC & I/O Budget**: `federated.design.evaluate` (`lead`, `orchestrator`), `federated.design.read` (`lead`, `orchestrator`, `trainer`), `federated.design.rollout_authorize` (`lead` only); zero-network I/O budget (`max_reads: 8`, `max_writes: 4`, `max_network_calls: 0`, `max_latency_ms: 500`).
