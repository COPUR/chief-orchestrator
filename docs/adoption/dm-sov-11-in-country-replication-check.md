# DM-SOV 11/14 — Active-Active In-Country Synchronous Replication Check (`ORCH-45`)

- **Traceability**: `ORCH-45` / `UC-ORCH-BACKLOG` / `ORCH-FS-BACKLOG` / `ORCH-F-45`
- **Epic**: Decision-Model Data Sovereignty (`DM-SOV 11/14`, active-active in-country synchronous raw-data replication check)
- **Implementation Module**: `src/orchestrator/decision_llm/in_country_replication.py` (configured exclusively through `cfg["in_country_replication"]` in `src/orchestrator/config.py`)
- **Operating Policy**: `enabled: true`, `require_synchronous_mode: true`, and `forbid_cross_country_raw_replication: true` enforced fail-closed at configuration load time and runtime, with zero network calls (`max_network_calls: 0`).

---

## 1. Replication Topology as Single-Loader Configuration

Active-active country pairs are declared exclusively in `cfg["in_country_replication"]["country_pairs"]` (overridable via Twelve-Factor `CHIEF_IN_COUNTRY_REP_TOPOLOGY_JSON`, `CHIEF_IN_COUNTRY_REP_EVIDENCE_DIR`, `CHIEF_IN_COUNTRY_REP_AUDIT_LOG`, and `CHIEF_IN_COUNTRY_REP_MAX_SYNC_LAG_MS` in `src/orchestrator/config.py`):

- Each country pair (`AE`, `TR`, or additional configured ISO-3166 alpha-2 partitions) defines two distinct active-active sites (`site_a`, `site_b`) across distinct country-exclusive availability zones (`ae-north-1` / `ae-south-1`, `tr-west-1` / `tr-central-1`).
- `_validate_in_country_replication()` rejects any configuration where `site_a.country` or `site_b.country` differs from the parent country code, where node IDs or zones collide across countries, or where `site_a` and `site_b` share the same fault zone.

---

## 2. Fail-Closed In-Country Active-Active Verification

`evaluate_replication_topology_and_links()` and Temporal workflow `InCountryReplicationCheckWorkflow` verify observed raw-data replication links before any evidence file is written:

1. **Zero Out-of-Country Replication Targets (`cross_country_replication_target` / `outside_country_active_active_pair`)**:
   - Rejects any link where `target_country != source_country`.
   - Defeats spoofed country labels by cross-checking `target_node_id` and `target_zone` against the global `node_to_country` and `zone_to_country` topology index; pointing an `AE` link at a `TR` node or an unapproved zone (`eu-west-1`) fails closed immediately with zero partial files written.
2. **Synchronous Quorum & Transport Invariants**:
   - Enforces `replication_mode` in `{"synchronous", "sync_quorum"}` with `ack_quorum: true` (`asynchronous_raw_replication_forbidden`).
   - Enforces `tls_in_transit: true` (`unencrypted_replication_link`) and `0 <= replication_lag_ms <= max_sync_lag_ms` (`sync_lag_budget_exceeded`).
3. **Bidirectional Active-Active Pair Completeness (`incomplete_active_active_pair`)**:
   - Every configured country pair must verify active synchronous raw-data links in both directions (`site_a -> site_b` and `site_b -> site_a`) without self-loops or duplicate directional links.

---

## 3. Tamper-Evident Local Evidence, RBAC & I/O Budget

- **Evidence Pack (`in-country-replication-evidence-v1`)**: Atomically stored at `<evidence_dir>/<check_id>/replication_evidence.json` with deterministic `topology_sha256`, `links_sha256`, and `evidence_sha256`, plus an append-only hash-chained audit entry in `var/decision-llm/in-country-replication-audit.jsonl`. Re-running an identical check returns `idempotent_replay: true` with zero writes; tampered evidence or audit entries fail closed via constant-time `hmac.compare_digest`.
- **RBAC**: `replication.sovereignty.check` and `replication.sovereignty.read` are restricted to authenticated `lead`, `orchestrator`, and `trainer` roles (`viewer`, `release-manager`, and anonymous callers fail closed).
- **Zero-Network I/O Budget**: `max_reads: 8`, `max_writes: 4`, `max_network_calls: 0`, `max_latency_ms: 500`.
