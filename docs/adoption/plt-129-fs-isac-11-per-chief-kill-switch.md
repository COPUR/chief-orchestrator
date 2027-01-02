# `[FS-ISAC #11]` Tested Per-Chief Kill Switch for AI Agents (`PLT-129`)

- **Card**: `PLT-129` (`y63ag9lvmfrf6i2ofbf5cgtd`)
- **Control**: `FS-ISAC #11` — *Secure AI agents by design: tested per-chief kill switch (30-day horizon)*
- **Traceability**: `UC-PLT-BACKLOG` / `PLT-FS-BACKLOG` / `PLT-F-129` · `UC-PLT-06` / `PLT-FS-05` / `PLT-F08`
- **Workflow ID Pattern**: `/plt/per-chief-kill-switch/platform-security-resilience/mvp-1/tested-chief-kill-switch/v01/trigger-chief-kill-switch`
- **KPI Target**: `tested_per_chief_kill_switches >= 100` (100% of registered AI chiefs exercised by automated drill)
- **Enforcement Module**: `src/orchestrator/chief_kill_switch.py` (`orchestrator.config.chief_kill_switch_env`)

---

## 1. Security-by-Design & Per-Chief Isolation Controls

1. **Per-Chief Identity, RBAC & Credential Isolation**:
   - Every AI chief (`DEN`, `CON`, `PLT`, `LEND`, `OPF`, `FIN`, `PAY`) registers with a distinct identity and worker RBAC role while keeping all credentials strictly out of model prompts (`verify_credentials_isolated_from_model_payload`).
   - Only authorized operator roles (`security-officer`, `release-manager`, `chief-admin`, `product-owner`) may trigger or resume a chief's kill switch; viewers and peer chiefs fail closed (`KILL_SWITCH_ACTOR_UNAUTHORIZED`).
2. **Numeric Stop-Time SLA (`5000 ms`) & Zero Blast Radius on Peer Chiefs**:
   - Triggering one chief's kill switch halts `can_accept_work` and `can_run_work` for that chief within `max_stop_time_ms` (`5000 ms` default, configurable via `CHIEF_KILL_SWITCH_MAX_STOP_MS`) while all other chiefs continue taking and running work uninterrupted.
   - Re-triggering an already-stopped chief is idempotent (`already_stopped=True`).

---

## 2. Hash-Chained Audit Log Contract & 100% Drill KPI

- **SHA-256 Hash-Chained Audit Log**: Every trigger and resume writes a secret-masked (`orchestrator.mask.mask`) JSONL record linked by `prev_hash` -> `entry_hash`. Any tampering is caught immediately by `verify_audit_chain()` (`AUDIT_ENTRY_HASH_MISMATCH`).
- **Automated 100% Drill (`tested_per_chief_kill_switches >= 100`)**: `run_all_chiefs_kill_switch_drill` exercises halt -> peer-isolation check -> resume across all 7 registered chiefs in CI, verifying `100.0%` coverage and SLA compliance.
