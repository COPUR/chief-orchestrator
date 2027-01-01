# `[EL-2.9]` Consumer-Impact Check (`329` Integrations) & 12-Product Wave Rollout Plan (`PLT-78`)

- **Card**: `PLT-78` (`l2z800the42ilph51iryco8w`)
- **Slice**: `EL-2.9` (Consumer-Impact CI Check, 12-Product Wave Rollout & 100% Migration Parity Gate)
- **Traceability**: `UC-PLT-BACKLOG` / `PLT-FS-BACKLOG` / `PLT-F-78` · `UC-PLT-45` / `PLT-FS-10` / `PLT-F60`
- **Workflow ID Pattern**: `/plt/asp-contract-ci-gate/api-souq-plus-registry/mvp-1/consumer-impact-rollout/v01/check-consumer-impact`
- **Prerequisites**: `PLT-76` (`EL-2.7` two-repo pilot)
- **Enforcement Module**: `src/orchestrator/asp_consumer_impact.py` (`orchestrator.config.asp_consumer_impact_env`) + pure-Go `1.27` one-time migration tool blueprint (`render_go_migration_tool_source`)

---

## 1. Consumer-Impact Check Across `329` `consumes[]` Integration Edges

1. **Active Target Resolution**: Registry CI resolves every `consumes[]` edge across all `329` service integrations to an **active, non-deprecated** producer interface (`ASP_CONSUMES_TARGET_MISSING`, `ASP_CONSUMES_TARGET_DEPRECATED_OR_RETIRED`).
2. **Breaking-Change PR Impact Comment**: Whenever a producer PR introduces a breaking contract change, `analyze_consumer_impact` computes every impacted downstream consumer (service, repository, owner squad, transport, and version range) and emits a deterministic PR markdown comment.
3. **Owner Push Approval Hold (`NO push until owner approves`)**: While `CHIEF_ASP_REPO_PUSH_APPROVED` (`owner_push_approved`) defaults to `false`, zero live writes or migration PRs are pushed to the private registry repository or fleet repos.

---

## 2. 12-Product Wave Rollout Plan (Never One Bulk Push)

Fleet migration of the remaining `771` APIs / `329` integrations / `23` MCP servers runs via the pure-Go `1.27` (`ADR-0021` zero-Python) one-time migration tool emitting **per-repo manifest PRs** across 4 bounded waves (`<= 4` products per wave — **never one bulk push**):

| Wave | Products (`12` total) | Owners | Exit Criteria |
| --- | --- | --- | --- |
| Wave 1 | `Consent`, `Payments`, `Platform` | `consent-agent`, `payments-agent`, `platform-agent` | 2-repo pilot green, 0 undocumented endpoints, Kong auth gate green, clean ingester diff |
| Wave 2 | `Invoicing`, `Roaming`, `Hub` | `invoicing-agent`, `roaming-agent`, `hub-agent` | Per-repo manifest PRs merged, partner mTLS Kong routes human-approved, 0 dangling `consumes[]` |
| Wave 3 | `Telemetry`, `Navigation`, `Loyalty` | `telemetry-agent`, `navigation-agent`, `loyalty-agent` | Internal specs absent from public Scalar bundle, SHA-pinned gate active, idempotent tag sync |
| Wave 4 | `Security`, `Products`, `Orchestrator` | `security-agent`, `products-agent`, `orchestrator-agent` | 0 unauthenticated public routes, `23` MCP servers indexed, `100%` parity signed off |

---

## 3. `100%` Migration Parity Gate Before Legacy Retirement

`evaluate_migration_parity` compares the legacy local snapshot (`771` APIs / `329` integrations / `23` MCP servers) against the new governed registry and authorizes legacy LaunchAgent retirement (`retirement_ready=true`) **only when parity reaches `100%`** across all three dimensions (`ASP_PARITY_BELOW_100_PCT` blocks premature retirement).
