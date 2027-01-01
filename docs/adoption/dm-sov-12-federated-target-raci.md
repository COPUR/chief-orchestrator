# DM-SOV 12/14 — Group and Country RACI for the Federated Decision-Model Target (`ORCH-46`)

- **Traceability**: `ORCH-46` / `UC-ORCH-BACKLOG` / `ORCH-FS-BACKLOG` / `ORCH-F-46`
- **Epic**: Decision-Model Data Sovereignty (`DM-SOV 12/14`, group and per-country human accountability RACI for the federated target)
- **Implementation Module**: `src/orchestrator/decision_llm/federated_raci.py` (configured exclusively through `cfg["federated_raci"]` in `src/orchestrator/config.py`)
- **Article Publication Gate**: **`owner_review_status: "pending_owner_review"`** and **`allow_article_use: false`** by default — external article citation is blocked fail-closed until reviewed by the human owner.

---

## 1. Stakeholder Catalog & Human-Only Accountability Law

Every stakeholder in the federated target RACI declares an explicit `kind` (`human`, `automation`, or `model`) and `scope` (`GROUP`, `AE`, `TR`):

| Stakeholder Role Identifier | Kind | Scope | Can Ever Hold `Accountable (A)`? |
|---|---|---|---|
| `group_sovereignty_owner` | `human` | `GROUP` | **Yes** (`GROUP` rows only) |
| `group_platform_engineering_lead` | `human` | `GROUP` | **Yes** (`GROUP` rows only) |
| `group_security_officer` | `human` | `GROUP` | **Yes** (`GROUP` rows only) |
| `country_sovereignty_officer_ae` | `human` | `AE` | **Yes** (`AE` country rows only) |
| `country_engineering_lead_ae` | `human` | `AE` | **Yes** (`AE` country rows only) |
| `country_sovereignty_officer_tr` | `human` | `TR` | **Yes** (`TR` country rows only) |
| `country_engineering_lead_tr` | `human` | `TR` | **Yes** (`TR` country rows only) |
| `federated_aggregator_worker` | `automation` | `GROUP` | **Never** (`non_human_accountable_forbidden`) |
| `decision_llm_model` | `model` | `GROUP` | **Never** (`model_accountable_forbidden`) |

---

## 2. Canonical Group & Country RACI Chart (`GROUP`, `AE`, `TR`)

Every row assigns **exactly one human `Accountable (A)`** matching the row's scope (`GROUP`, `AE`, or `TR`) and **zero `Accountable` assignments to any model or automation component**:

| Row ID | Scope | Governance Activity | Accountable (Human) | Responsible | Consulted | Informed |
|---|---|---|---|---|---|---|
| `grp-01-federated-policy-and-schema` | `GROUP` | Group federated LoRA schema, aggregation policy, and cross-border raw-data prohibition | `group_sovereignty_owner` | `group_platform_engineering_lead` | `country_sovereignty_officer_ae`, `country_sovereignty_officer_tr`, `group_security_officer` | `country_engineering_lead_ae`, `country_engineering_lead_tr` |
| `grp-02-signed-adapter-aggregation-and-audit` | `GROUP` | Cryptographic manifest verification, sample-weighted FedAvg, and group audit chain | `group_platform_engineering_lead` | `group_platform_engineering_lead`, `federated_aggregator_worker` | `group_security_officer` | `decision_llm_model`, `group_sovereignty_owner` |
| `grp-03-owner-review-and-article-publication-gate` | `GROUP` | Owner governance review sign-off prior to any external article or report citation | `group_sovereignty_owner` | `group_platform_engineering_lead` | `country_sovereignty_officer_ae`, `country_sovereignty_officer_tr`, `group_security_officer` | `country_engineering_lead_ae`, `country_engineering_lead_tr` |
| `ae-01-in-country-raw-data-and-active-active-pair` | `AE` | AE raw decision-data residency and synchronous in-country active-active replication | `country_sovereignty_officer_ae` | `country_engineering_lead_ae` | `group_security_officer` | `group_sovereignty_owner` |
| `ae-02-local-anonymization-and-partition-lora-training` | `AE` | AE on-partition anonymization, leak scan, and local LoRA adapter derivation | `country_engineering_lead_ae` | `country_engineering_lead_ae` | `country_sovereignty_officer_ae`, `group_security_officer` | `decision_llm_model` |
| `ae-03-outbound-adapter-manifest-signing-and-release` | `AE` | AE zero-raw-record boundary check and HMAC-SHA256 adapter manifest release approval | `country_sovereignty_officer_ae` | `country_engineering_lead_ae` | `group_security_officer` | `federated_aggregator_worker`, `group_platform_engineering_lead` |
| `tr-01-in-country-raw-data-and-active-active-pair` | `TR` | TR raw decision-data residency and synchronous in-country active-active replication | `country_sovereignty_officer_tr` | `country_engineering_lead_tr` | `group_security_officer` | `group_sovereignty_owner` |
| `tr-02-local-anonymization-and-partition-lora-training` | `TR` | TR on-partition anonymization, leak scan, and local LoRA adapter derivation | `country_engineering_lead_tr` | `country_engineering_lead_tr` | `country_sovereignty_officer_tr`, `group_security_officer` | `decision_llm_model` |
| `tr-03-outbound-adapter-manifest-signing-and-release` | `TR` | TR zero-raw-record boundary check and HMAC-SHA256 adapter manifest release approval | `country_sovereignty_officer_tr` | `country_engineering_lead_tr` | `group_security_officer` | `federated_aggregator_worker`, `group_platform_engineering_lead` |

---

## 3. Fail-Closed Enforcement, Owner Review Gate & I/O Budget

1. **Machine-Verified RACI Laws (`validate_raci_matrix`)**:
   - Rejects any model (`model_accountable_forbidden`), automation (`non_human_accountable_forbidden`), or disguised model/agent/bot (`disguised_model_as_human`) in `Accountable`.
   - Rejects zero or multiple `Accountable` entries (`missing_accountable`, `multiple_accountable_forbidden`), cross-scope mismatches (`cross_scope_accountable_mismatch`), and missing `GROUP` or country scopes (`scope_coverage_incomplete`).
2. **Owner Review Before Any Article Use (`assert_article_use_authorized`)**:
   - Locked fail-closed (`owner_review_pending`) until the owner sets `owner_review_status: "reviewed_by_owner"` and `allow_article_use: true` via the single config loader and provides a non-self-approved human `owner` review sign-off matching the stored `raci_sha256`.
3. **RBAC & Zero-Network I/O Budget**:
   - `federated.raci.evaluate` (`lead`, `orchestrator`), `federated.raci.read` (`lead`, `orchestrator`, `trainer`), and `federated.raci.article_use` (`lead` only); `viewer`, `release-manager`, and anonymous callers fail closed.
   - Zero-network I/O budget: `max_reads: 8`, `max_writes: 4`, `max_network_calls: 0`, `max_latency_ms: 500`.
