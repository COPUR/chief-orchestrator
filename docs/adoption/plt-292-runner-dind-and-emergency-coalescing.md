# Multi-Runner Inner-DinD Reclamation & Disk-Emergency Incident Coalescing (`PLT-292`)

- **Card**: `PLT-292` (`i9hzboewn72lxxt3hbud31kb`)
- **Repository**: `COPUR/chief-orchestrator`
- **Traceability**: `UC-PLT-BACKLOG` -> `PLT-FS-BACKLOG` -> `PLT-F-292` -> `features/backlog/plt_292.feature` & `tests/acceptance/features/plt/292_runner_dind_emergency_and_incident_coalescing.feature`
- **Implementation**: `src/orchestrator/runner_dind_emergency_reclaimer.py` (`RunnerDindEmergencyWorkflow`, `RunnerDindEmergencyReclaimer`, `orchestrator.config.runner_dind_emergency_env`)

---

## 1. Root Cause of the `95.6% -> 94.3%` Cascade

Following the initial `95.0% -> 93.7%` Tier 3 sweep, disk usage rose to `95.6%` before cleanup and `94.3%` after cleanup while keeping runners paused until below `90%`:

1. **Unpruned Multi-Runner Inner-DinD Daemons & Exited Containers**: Only a single runner daemon was checked for inner Docker cache limits while sibling idle `copur-runner-` DinD containers and old exited test containers retained gigabytes of build cache, untagged images, and writable layers.
2. **Self-Amplifying Emergency Card Cascade**: Each consecutive high-disk tick emitted a brand-new backlog card, and dispatching each duplicate card cloned another isolated repository workspace onto the already-saturated disk.

---

## 2. Idle Multi-Runner DinD Reclamation, Dispatch Circuit-Breaker, and Episode Coalescing

- **Idle-Only Inner DinD Pruning**: `RunnerDindEmergencyReclaimer` inspects `copur-runner-` containers, verifies `Runner.Listener` is running with zero `Runner.Worker` processes and zero active inner containers, re-verifies idleness immediately before pruning, and prunes only inner builder cache and unused inner images. Busy runners, protected stateful containers (`kaneo`, `temporal`, `postgres`, `agent-squads`), and all Docker volumes are never touched.
- **Episode Coalescing & Dispatch Circuit-Breaker**: Consecutive high-disk sweeps append `before_pct -> after_pct` readings (`95.6%` -> `94.3%`) onto `active-disk-episode.json` with zero duplicate backlog cards, and `check_dispatch_allowed` returns `DISK_EMERGENCY_RUNNERS_PAUSED` until post-reclaim usage drops below `90%`.
