# PLT-213 — Replay Tests Against Recorded Histories in CI

- **Card:** `PLT-213`
- **Family:** `PLT`
- **Traceability:** `UC-PLT-97` / `PLT-FS-48` / `PLT-F142` (`UC-PLT-BACKLOG` / `PLT-FS-BACKLOG` / `PLT-F-213`)
- **Workflow ID Pattern:** `/plt/workflow-determinism-assurance/recorded-history-replay/mvp-1/replay-recorded-histories/v01/run-history-replayer`
- **Gherkin Specs:** `features/backlog/plt_213.feature`, `tests/acceptance/features/plt/148_workflow_history_replay.feature`

## 1. Ephemeral Capture, Payload Masking, and Secret Hygiene

1. **Isolated Capture (`capture_workflow_history_fixture`):** Executes representative workflow runs against Temporal's in-process time-skipping test server (`WorkflowEnvironment.start_time_skipping()`), never connecting to a live server, and tags every JSON fixture with `workflow_name`, `version_tag`, `namespace`, and `active_patches`.
2. **Recursive Payload & Host Masking (`scrub_history_dict`):** Masks sensitive keys (`api_key`, `token`, `secret`, `password`, `credential`, `authorization`) and secret patterns inside base64-encoded `Payload.data` blobs with `[REDACTED]`, and replaces worker host identities with `0@anonymized-worker`.
3. **Fail-Closed Hygiene Gate (`validate_history_fixture_hygiene`):** Runs before writing fixtures and before CI replay; any unmasked credential, email, host path, or worker hostname fails closed with `SECRET_HYGIENE_VIOLATION`.

## 2. Offline In-Memory CI Replay and Open-Run Retention

- **In-Memory `Replayer` (`replay_history_corpus`):** Replays committed JSON fixtures under `regression/workflow_histories` purely in-memory via the Temporal Python SDK `Replayer` (zero server spin-up during CI assertions). Any `NondeterminismError` or command mismatch fails CI and reports `workflow_name`, `version_tag`, and mismatched `event_id`.
- **Retention Rule (`refresh_history_corpus`):** New `workflow.patched` versions append alongside prior fixtures. Attempting to delete or overwrite a fixture whose version still has open runs in the family namespace fails closed with `RETENTION_OPEN_RUNS_PROTECTED`.
- **Assurance Workflow:** `HistoryReplayAssuranceWorkflow` wraps corpus replay verification with hash-chained audit logging.

## 3. Twelve-Factor Configuration (`orchestrator.config.workflow_history_replay_env`)

| Variable | Default | Validation |
|---|---|---|
| `CHIEF_HISTORY_REPLAY_ENABLED` | `true` | Boolean; `false` fails closed |
| `CHIEF_HISTORY_REPLAY_CORPUS_DIR` | `regression/workflow_histories` | Safe relative path |
| `CHIEF_HISTORY_REPLAY_TIMEOUT_S` | `25` | Integer `1..120` |
| `CHIEF_HISTORY_REPLAY_REQUIRE_FULL_INVENTORY` | `true` | Boolean |
| `CHIEF_HISTORY_REPLAY_WORKFLOW_ID` | `/plt/workflow-determinism-assurance/recorded-history-replay/mvp-1/replay-recorded-histories/v01/run-history-replayer` | 7-segment slash path |
