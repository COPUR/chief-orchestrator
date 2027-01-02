# PLT-94 — `[TEST-P1-12]` `EV_PNC_loyalty` & `EV_PNC_invoicing` Testcontainers Kafka + PostgreSQL Integration Gate

- **Card:** `PLT-94`
- **Programme:** `[TEST-P1-12]` (pairs with `ROA-2` and `ROA-44`)
- **Family:** `PLT`
- **Owner (Role):** `application-architect`
- **Traceability:** `UC-PLT-52` / `PLT-FS-07` / `PLT-F66` (`UC-PLT-BACKLOG` / `PLT-FS-BACKLOG` / `PLT-F-94`)
- **Workflow ID Pattern:** `/plt/testcontainers-integration-gate/platform-walking-skeletons/mvp-1/loyalty-invoicing-testcontainers/v01/enforce-container-integration`
- **Gherkin Specs:** `features/backlog/plt_94.feature`, `tests/acceptance/features/plt/66_evpnc_loyalty_invoicing_testcontainers.feature`

## 1. Real Container Integration Contracts (`ROA-2` & `ROA-44`)

1. **`COPUR/EV_PNC_loyalty` (Earn / Burn Idempotency — `ROA-2`):**
   - Runs Java 25 LTS JUnit 5 `@Testcontainers` with real `PostgreSQLContainer` and `KafkaContainer`.
   - Deduplicates repeated `EARN` and `BURN` deliveries by `event_id` and stages out-of-order `BURN` arrivals ahead of their paired `EARN` session events without negative-balance drift.
2. **`COPUR/EV_PNC_invoicing` (Transactional Outbox Persistence & Relay — `ROA-44`):**
   - Runs Java 25 LTS JUnit 5 `@Testcontainers` with real `PostgreSQLContainer` and `KafkaContainer`.
   - Persists invoice state and `outbox_event` atomically, relays pending outbox rows once to Kafka with downstream consumer deduplication, and enforces monotonic version watermarks so stale out-of-order events never overwrite newer invoice versions.

## 2. Fail-Closed CI Guardrails (`EvPncLoyaltyInvoicingTcWorkflow`)

- **No Fakes or Flaky Sleeps:** Blocks H2 or in-memory Kafka substitutes (`IN_MEMORY_SUBSTITUTE_FORBIDDEN`) and `Thread.sleep(` (`FLAKY_THREAD_SLEEP_FORBIDDEN`), requiring Awaitility polling with bounded timeouts.
- **Free Self-Hosted CI & Zero Skips:** Enforces `["self-hosted", "copur-free", "linux", "arm64"]` runners, pinned non-`:latest` container images, and zero failed or skipped JUnit integration test cases (`INTEGRATION_TEST_FAILED_OR_SKIPPED`).

## 3. Twelve-Factor Configuration (`orchestrator.config.evpnc_loyalty_invoicing_tc_env`)

| Variable | Default | Validation |
|---|---|---|
| `CHIEF_EVPNC_TC_ENABLED` | `true` | Boolean; `false` fails closed |
| `CHIEF_EVPNC_TC_JAVA_MAJOR` | `25` | Java 25 LTS |
| `CHIEF_EVPNC_TC_POSTGRES_IMAGE` | `postgres:17-alpine` | Explicit pinned tag (no `:latest`) |
| `CHIEF_EVPNC_TC_KAFKA_IMAGE` | `apache/kafka-native:3.9.0` | Explicit pinned tag (no `:latest`) |
| `CHIEF_EVPNC_TC_AWAIT_TIMEOUT_S` | `15` | Integer `1..120` |
| `CHIEF_EVPNC_TC_WORKFLOW_ID` | `/plt/testcontainers-integration-gate/platform-walking-skeletons/mvp-1/loyalty-invoicing-testcontainers/v01/enforce-container-integration` | 7-segment slash path |
