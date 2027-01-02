# Agent-Host Tier 3 Disk Emergency & Generational GC Hardening (`PLT-290`)

- **Card**: `PLT-290` (`lwsmttx7qijcp6hw4qif4xgt`)
- **Repository**: `COPUR/chief-orchestrator`
- **Traceability**: `UC-PLT-BACKLOG` -> `PLT-FS-BACKLOG` -> `PLT-F-290` -> `features/backlog/plt_290.feature` & `tests/acceptance/features/plt/290_agent_host_tier3_disk_emergency.feature`
- **Implementation**: `src/orchestrator/disk_emergency_gc.py` (`AgentHostDiskEmergencyWorkflow`, `DiskEmergencyGcEngine`, `orchestrator.config.agent_host_disk_emergency_env`)

---

## 1. Root Cause of the `95.0% -> 93.7%` Tier 3 Emergency

When agent-host disk usage reached `95.0%`, legacy Tier 3 cleanup reclaimed only `1.3%` (`93.7%` after cleanup) and kept CI runners and `dispatch-hold` paused until usage dropped below `90%`:

1. **Orphaned Isolated Dispatch Workspaces**: Finished per-run isolated clones retained regenerable caches or completed trees outside legacy Docker/Gradle/Maven cache sweeps.
2. **Stale CLI Step & Task Output Files**: Multi-gigabyte `.system_generated/steps` and `.system_generated/tasks` output files accumulated outside SQLite conversation compression.
3. **Missing Post-Cleanup Auto-Resume & Episode Deduplication**: Legacy `execute()` never released `runner-paused` / `dispatch-hold` immediately when post-cleanup usage dropped below `90%`, and emitted duplicate Kaneo emergency cards on repeated high-disk sweeps within the same episode.

---

## 2. Hardened Tier 3 Reclaimers, Hysteresis, and Deduplication

- **Isolated Workspace Reclaimer**: Deletes finished, clean, published isolated workspaces (`isolated_workspaces_reclaimed`) when closed and older than threshold; for finished workspaces with unpublished edits, preserves the repository and strips only regenerable cache directories (`isolated_workspace_caches_reclaimed`).
- **CLI Step/Task Log Reclaimer**: Reclaims closed stale `.system_generated/{steps,tasks}` output files (`cli_system_logs_reclaimed`) while always preserving `transcript_full.jsonl`, symlinks, open file descriptors, and protected names.
- **Hysteresis & Episode Deduplication**: Sets `runner-paused` and `dispatch-hold` at `>= 95.0%`, auto-resumes immediately if post-cleanup usage drops below `90%`, and emits at most one Kaneo emergency notice per active high-disk episode alongside logical-category-only metrics and a hash-chained audit log.
