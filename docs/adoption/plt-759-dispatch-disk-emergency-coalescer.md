# Dispatch-Time Duplicate Disk-Emergency Order Coalescer (`PLT-759`)

- **Card**: `PLT-759` (`ehwrfqc6ga1xjkyjui0ia59b`)
- **Repository**: `COPUR/chief-orchestrator`
- **Traceability**: `UC-PLT-BACKLOG` -> `PLT-FS-BACKLOG` -> `PLT-F-759` -> `features/backlog/plt_759.feature` & `tests/acceptance/features/plt/759_dispatch_time_disk_emergency_order_coalescing.feature`
- **Implementation**: `src/orchestrator/disk_emergency_order_coalescer.py` & `src/orchestrator/chief_feed.py` (`find_next_approved_order_for_family`, `DiskEmergencyOrderCoalescer`, `DiskEmergencyOrderCoalesceWorkflow`, `orchestrator.config.disk_emergency_dispatch_coalescer_env`)

---

## 1. Root Cause of Pre-Approved Duplicate Emergency Dispatches (`98.6% -> 95.4%`)

Even after backlog-conversion coalescing landed (`PLT-295`), dozens of previously converted and Gate-A-approved `ORDERS v2` files for `"Agent-host disk emergency: tier 3 cleanup ran"` (such as `PLT-759` reporting `98.6%` disk usage before cleanup, `95.4%` after cleanup, and runners paused until below `90%`) remained queued in the intake directory. `find_next_approved_order_for_family` in `src/orchestrator/chief_feed.py` continued selecting each pre-approved duplicate emergency order one after another, cloning a fresh workspace per duplicate card ahead of real feature work.

---

## 2. Dispatch-Selection Suppression, Ledger Coalescing, and Temporal Sweep

- **Dispatch-Selection Coalescing**: `find_next_approved_order_for_family` invokes `DiskEmergencyOrderCoalescer.should_suppress_order` on any un-released emergency order. Whenever an earlier emergency order was already dispatched (`.debt-dispatched` or `seen_card_keys`) or an earlier primary order exists in intake, follow-on duplicate orders (`98.6%` -> `95.4%`) are skipped and recorded atomically in `disk-emergency-dispatch-coalesced.json` so normal feature orders dispatch immediately.
- **Operator Override & Hold Support**: Cards explicitly listed in `released_cards` bypass suppression, while `CHIEF_FEED_DISK_ORDER_HOLD_PATH` (`disk_emergency_dispatch_coalescer_env`) allows pausing emergency order dispatches when a live Tier 3 hold file is present.
- **Batch Reconciliation Workflow**: `DiskEmergencyOrderCoalesceWorkflow` reconciles an intake directory deterministically and idempotently with a hash-chained audit trail.
