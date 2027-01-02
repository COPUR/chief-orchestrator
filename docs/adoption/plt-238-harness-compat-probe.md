# Temporal Agent Kit Compatibility Probe on Acceptance Server (`PLT-238`)

- **Card**: `PLT-238` (`m1n4u6ggo9igbu4xjsmsabpd`, part of epic `PLT-224`)
- **Repository**: `COPUR/chief-orchestrator`
- **Traceability**: `UC-PLT-121` -> `PLT-FS-72` -> `PLT-F171` -> `tests/acceptance/features/plt/181_harness_compat_probe.feature` & `features/backlog/plt_238.feature`
- **Temporal Namespace**: `fam-den` (acceptance server only)
- **Workflow ID Pattern**: `shadow-harness-probe-{run}` (`shadow-harness-probe-`)
- **Implementation**: `src/orchestrator/harness_compat_probe.py` (`HarnessCompatProbeWorkflow`, `HarnessCompatProbeRunner`, `orchestrator.config.harness_compat_probe_env`)

---

## 1. Pinned Environment & Zero-Model Isolation

- **Pinned Versions**: Temporal Agent Kit `0.17.0` (MIT, pre-1.0 experimental evaluation only), Temporal Python SDK `1.37.0`, target acceptance Temporal server `1.32.2`, Python `3.11+`.
- **Zero Model Extras & Zero Provider API Keys**: Preflight fails closed (`PROVIDER_API_KEY_FORBIDDEN`, `MODEL_EXTRA_FORBIDDEN`, `PINNED_VERSION_MISMATCH`) if any provider credential or model extra package is present, without echoing secret values. Zero model calls are made (`model_calls=0`).

---

## 2. Acceptance-Only Guard & Signal-Backed `AgentEvent` Telemetry

- **Live-Server Protection**: Preflight aborts before connecting (`LIVE_TARGET_FORBIDDEN`) if `CHIEF_HARNESS_PROBE_TARGET_ROLE != "acceptance"` or `target_address == live_address`, starting zero workflows on the live server.
- **No-Model Session & Read-Back**: `HarnessCompatProbeWorkflow` accepts coarse `AgentEvent` batches via Signal (`emit_agent_events`), serves ordered read-back via Query (`read_agent_events`), and completes cleanly on `finish_session`.
- **Recorded Telemetry**: Every completed probe persists an atomic, idempotent report (`shadow-harness-probe-{run}`) recording `worker_rss_mib`, `history_event_count`, `history_bytes`, and `server_supports_kit` alongside a hash-chained audit trail.
