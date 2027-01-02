# Masked Read-Only `AgentEvents` Projection View (`PLT-240`)

- **Card**: `PLT-240` (`gwgz266f9nqfsgfns0fo15u9`, part of epic `PLT-224`)
- **Repository**: `COPUR/chief-orchestrator`
- **Traceability**: `UC-PLT-123` -> `PLT-FS-74` -> `PLT-F173` -> `tests/acceptance/features/plt/183_agentevents_projection_view.feature` & `features/backlog/plt_240.feature`
- **Temporal Namespace**: `orch`
- **Workflow ID Pattern**: `shadow-harness-events-{family}-{cardKey}` (`shadow-harness-events-`)
- **Implementation**: `src/orchestrator/agentevents_projection_view.py` (`AgentEventsProjectionWorkflow`, `AgentEventsProjectionService`, `LoopbackAgentEventsView`, `orchestrator.config.agentevents_projection_view_env`)

---

## 1. Coarse Lifecycle Projection, SoD Invariants, and Deterministic Redaction

- **Causal Lifecycle Projection**: Orchestrator `dispatch`, `gate_a`, `gate_b`, and `merge` milestones project into coarse `AgentEvents` in causal order with zero model calls and zero provider API keys.
- **Deterministic Masking Before Signal & View**: Secrets, file paths, personal identifiers, and locations are scrubbed into `[REDACTED_SECRET]`, `[REDACTED_PATH]`, `[REDACTED_PERSON]`, and `[REDACTED_LOCATION]` both before writing Temporal Signals and before returning view payloads.
- **Independent Gate Integrity**: Author self-approval (`sod_self_approval_forbidden`) or open Golden Principles `v4.0` `BLOCKER` counts keep projected gate verdicts `red`, and merge milestones without independent audit evidence project as `blocked_missing_independent_audit`.

---

## 2. Loopback Authentication, Control Denial, and History/Disk Telemetry

- **Loopback-Only & Authenticated**: `LoopbackAgentEventsView` verifies loopback IP binding (`NonLoopbackBindError` fails closed on non-loopback interfaces) and requires an authenticated orchestrator session (`auth.Sessions` with `read` permission).
- **Zero Control Actions**: Interactive controls are disabled (`controls_enabled=False`, `control_actions=[]`) and all mutating actions (`approve`, `message`, `remember`, `close`, `dispatch`, `gate_action`) raise `ViewControlForbiddenError` with zero state mutation.
- **History & Disk Telemetry**: Each projected card records `added_history_events`, `signal_bytes`, and `disk_growth_bytes` atomically alongside a hash-chained audit trail; unchanged cards and view reads start zero new Temporal executions.
