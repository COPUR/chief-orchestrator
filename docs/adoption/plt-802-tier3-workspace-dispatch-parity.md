# Tier 3 Disk Emergency Isolated Workspace Dispatch-Metadata Parity (`PLT-802`)

- **Card**: `PLT-802` (`ksr4addsoi5afj3m0o2akwtz`)
- **Repository**: `COPUR/chief-orchestrator`
- **Traceability**: `UC-PLT-BACKLOG` -> `PLT-FS-BACKLOG` -> `PLT-F-802` -> `features/backlog/plt_802.feature` & `tests/acceptance/features/plt/802_tier3_isolated_workspace_dispatch_parity.feature`
- **Implementation**: `src/orchestrator/disk_emergency_gc.py`, `deploy/vm/agy_isolated_workspace.py`, `src/orchestrator/config.py` (`agent_host_disk_emergency_env`)

---

## 1. Root Cause of the `95.4% -> 90.7%` Tier 3 Cleanup Residual

When Tier 3 emergency cleanup ran on the agent-host at `95.4%` disk usage, cleanup reclaimed `4.7%` (`90.7%` after) and left CI runners paused (`0.7%` above the `< 90%` resume threshold):

1. **Metadata Filename Mismatch**: `deploy/vm/agy_isolated_workspace.py` writes `run-*/dispatch.json`, whereas `DiskEmergencyGcEngine._reclaim_isolated_workspaces` previously checked only `run-*/.isolated-dispatch.json`, skipping finished isolated clones.
2. **Ephemeral Test Artifacts Blocking Teardown**: Untracked regenerable files left by local verification (`.coverage`, `.workdir.json`, `coverage.xml`, `__pycache__`) caused `git status --porcelain` in `agy_isolated_workspace.py:finish()` to mark clean published clones as dirty and retain `400-900 MB` directories indefinitely.
3. **Stale Remote-Tracking Refs & Fixed 60-Minute Tier 3 Window**: Clones whose branches were published upstream after initial clone preparation appeared unpushed locally without refreshing `origin` heads, and `3600s` Tier 3 staleness retained rapid-burst finished clones during active pressure.

---

## 2. Hardened Dispatch-Metadata Parity, Artifact Stripping, and Upstream Ref Sync

- **Dual Metadata Contract (`dispatch.json` + `.isolated-dispatch.json`)**: `DiskEmergencyGcEngine` resolves real `dispatch.json` first (preserving backward compatibility with `.isolated-dispatch.json`) and provides a built-in Git savedness probe when no custom test double is injected.
- **Ephemeral Artifact Stripping Before Savedness Check**: Both `agy_isolated_workspace.py` (`strip_ephemeral_test_artifacts` inside `finish()`) and `disk_emergency_gc.py` strip untracked regenerable directories and files (`.coverage`, `.workdir.json`, `coverage.xml`, `.pytest_cache`, `__pycache__`, `.venv-ci`, `.gradle`, `htmlcov`) before checking `git status --porcelain`, while strictly preserving tracked files and genuine unpublished source modifications.
- **Configurable Tier 3 Staleness & Upstream Ref Sync**: `agent_host_disk_emergency_env` exposes `tier3_stale_workspace_minutes` (`CHIEF_DISK_GC_TIER3_STALE_WORKSPACE_MINUTES`, default `15`) and `sync_remote_before_reclaim` (`CHIEF_DISK_GC_SYNC_REMOTE_BEFORE_RECLAIM`, default `true`) so upstream-published branches are recognized deterministically and reclaimed below `90%`.
