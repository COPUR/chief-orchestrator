# Tier 3 Disk-Emergency Dispatch-Hold Circuit-Breaker & Stale Temp Reclaimer (`PLT-806`)

- **Card**: `PLT-806` (`fxqb0hy7a9r6dkjxahkrhojy`)
- **Repository**: `COPUR/chief-orchestrator`
- **Traceability**: `UC-PLT-BACKLOG` -> `PLT-FS-BACKLOG` -> `PLT-F-806` -> `features/backlog/plt_806.feature` & `tests/acceptance/features/plt/806_tier3_dispatch_hold_admission_and_temp_gc.feature`
- **Implementation**: `src/orchestrator/disk_emergency_admission.py`, `src/orchestrator/disk_emergency_gc.py`, `src/orchestrator/chief_feed.py`, `src/orchestrator/vm_dispatch.py`, `src/orchestrator/workflows.py`, `src/orchestrator/config.py` (`disk_emergency_admission_env`), `deploy/vm/agy_dispatch.sh`

---

## 1. Root Cause of the `98.2% -> 98.0%` Tier 3 Emergency Saturation Loop

When agent-host disk usage climbed to `98.2%` before Tier 3 cleanup and remained at `98.0%` after cleanup (`8.0%` above the `< 90%` resume threshold):

1. **Unenforced `dispatch-hold` Marker**: `agent-host-gc` wrote `dispatch-hold` and `tier3-pause`, but neither `ChiefFeed` (`inspect_chief_board`), `vm_dispatch.dispatch_vm_chief_order`, nor `deploy/vm/agy_dispatch.sh` checked those markers before preparing new `400-900 MB` isolated Git clones.
2. **Stale `/tmp` Virtualenvs & Test Sandboxes**: Hundreds of megabytes of closed stale `/tmp` directories (`plt54-venv`, `tsx-*`, `npm-*`, `trivy-*`, `temporal-test-server-*`, `pytest-of-*`) accumulated outside workspace and CLI step-log reclaimers.

---

## 2. Hardened Dispatch-Hold Admission Circuit-Breaker & Safe Temp Reclaimer

- **Single-Loader Config (`disk_emergency_admission_env`)**: Configures `block_at_used_pct` (`95.0%`), `resume_below_pct` (`90.0%`), `hold_marker_paths`, and optional hysteresis latch file with fail-closed threshold validation.
- **End-to-End Dispatch-Hold Enforcement (`tier3_disk_emergency_hold` / `disk_hold_wait`)**:
  - `ChiefFeed` (`inspect_chief_board` & `inspect_chief_board_async`) marks the family held (`idle=False`, `reason="tier3_disk_emergency_hold"`) while Tier 3 hold or `< 90%` hysteresis is active.
  - `vm_dispatch.dispatch_vm_chief_order` returns non-destructive `status="disk_hold_wait"` without spawning `agy_dispatch.sh`, without burning idempotency keys, and without triggering `FailureRecoveryWorkflow` rework escalation in `ChiefWorkflow` (`workflow.patched("tier3-disk-hold-wait-v1")`).
  - `deploy/vm/agy_dispatch.sh` fails closed (`exit 75`) before `agy_isolated_workspace.py prepare` whenever `dispatch-hold` exists.
- **Safe Stale Temp Reclaimer (`temp_artifacts_reclaimed`)**: `DiskEmergencyGcEngine._reclaim_stale_temp_artifacts` reclaims closed stale regenerable temp trees while strictly protecting `el206`, `el209d`, symlinks, recent directories, and open file descriptors.
