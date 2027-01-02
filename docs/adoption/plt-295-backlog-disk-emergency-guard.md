# Kaneo Backlog Disk-Emergency Conversion Guard & Incident Coalescing (`PLT-295`)

- **Card**: `PLT-295` (`g8u0rszs72pnufs7eca59p5p`)
- **Repository**: `COPUR/chief-orchestrator`
- **Traceability**: `UC-PLT-BACKLOG` -> `PLT-FS-BACKLOG` -> `PLT-F-295` -> `features/backlog/plt_295.feature` & `tests/acceptance/features/plt/295_kaneo_backlog_disk_emergency_guard.feature`
- **Implementation**: `src/orchestrator/kaneo_backlog.py` (`convert_backlog_cards`, `parse_disk_emergency_notice`, `orchestrator.config.kaneo_backlog_emergency_env`)

---

## 1. Root Cause of the `97.9% -> 97.6%` Backlog Conversion Feedback Loop

While agent-host disk usage climbed to `97.9%` before cleanup and `97.6%` after cleanup (with CI runners paused until below `90%`), `src/orchestrator/kaneo_backlog.py` (`convert_backlog_cards`) treated every queued `"Agent-host disk emergency: tier 3 cleanup ran"` Kaneo notice card (`priority="high"`) as a standalone `Band: S3` coding task, writing a new `ORDERS v2` draft (`PLT-290`, `PLT-292`, `PLT-295`, `PLT-298`, ...) on each feed tick and spawning additional isolated Git clones onto the saturated disk.

---

## 2. Backlog Hold Circuit-Breaker & Duplicate Emergency Coalescing

- **Active Disk-Hold Circuit-Breaker**: When `CHIEF_BACKLOG_DISK_HOLD_PATH` points to an active Tier 3 hold file (`kaneo_backlog_emergency_env`), `convert_backlog_cards` halts conversion immediately with `status="paused_disk_emergency"` and writes zero order files.
- **Deterministic Telemetry Parsing & Coalescing**: `parse_disk_emergency_notice` validates `before_pct`, `after_pct`, and `resume_below_pct` (`0..100%`, failing closed via `DiskEmergencyNoticeError` on malformed inputs). Whenever a primary disk-emergency order already exists in intake, `.debt-dispatched`, or `intake-quarantine`, subsequent duplicate emergency cards (`97.9%` -> `97.6%`) coalesce idempotently into `disk-emergency-coalesced.json` without creating new `ORDERS v2` drafts, while normal feature cards continue converting normally.
