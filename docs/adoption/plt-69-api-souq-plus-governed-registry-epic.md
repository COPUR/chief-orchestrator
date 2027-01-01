# `[EL-2 EPIC]` Api-Souq-Plus: Governed API, Event & MCP Registry Platform Blueprint (`PLT-69`)

- **Card**: `PLT-69` (`zi9s1zp9fq1jxxqqohc9z5ee`)
- **Epic**: `[EL-2 EPIC]` Api-Souq-Plus Governed Registry, CI Contract Gate, Kong Derivation & Static Scalar Portal
- **Traceability**: `UC-PLT-BACKLOG` / `PLT-FS-BACKLOG` / `PLT-F-69` · `UC-PLT-44` / `PLT-FS-10` / `PLT-F52`
- **Workflow ID Pattern**: `/plt/asp-registry-platform/api-souq-plus-registry/mvp-1/governed-registry-epic/v01/orchestrate-asp-registry`
- **Target Private Registry Repository**: `COPUR/Api-Souq-Plus` (`private`; zero push until explicit `product-owner` approval)
- **Enforcement Module**: `src/orchestrator/api_souq_plus_epic.py` (configured via `orchestrator.config.api_souq_plus_epic_env`)

---

## 1. Legacy Baseline Replaced & Architectural Decisions (`2026-12-04`)

`Api-Souq-Plus` replaces the single-machine manual refresh script (`tools/refresh.sh` + local LaunchAgent SPOF, Kong `127.0.0.1:8800`) covering **`12` products, `771` APIs, `329` consumer integrations, and `23` MCP servers** with a deterministic CI/CD-governed pipeline:

1. **Private Registry & Owner Push Gate**: `COPUR/Api-Souq-Plus` is `private`. Pushes are fail-closed (`ASP_REGISTRY_PUSH_NOT_YET_OWNER_APPROVED`) while `CHIEF_ASP_OWNER_PUSH_APPROVED=false`.
2. **Per-Service Shards (No Monolithic PR Contention)**: Producer merges write exclusively to `sources/<owner>/<repo>/` shards; catalog, lineage, and portal views are deterministically derived without cross-repo merge conflicts.
3. **Static API-First Portal (`Scalar`, OpenAPI 3.1)**: Developer portal uses **Scalar** (`OpenAPI 3.1`, static, API-first). Backstage is deferred and, if ever added later, consumes the identical derived catalog.
4. **Contract & Diff Toolchain Consensus (Zero-Python `ADR-0021`)**:
   - Manifest schema: **JSON Schema Draft 2020-12** (`product` / `service` / `interface`, `REST` | `event` | `MCP`, `version`, `public` | `partner` | `internal`, `consumes[]` lineage).
   - Specs & Breaking-Change Gates: **OpenAPI 3.1** diffed with **`oasdiff` `v1.41.0`** (archived `optic` is rejected), **Avro `BACKWARD_TRANSITIVE`**, **AsyncAPI 3.0** diff, and **Go 1.27** structural diff for **MCP JSON-RPC**.
   - Every `public` or `partner` interface MUST declare a contract specification and authenticated Kong route (`ASP_PUBLIC_OR_PARTNER_CONTRACT_MANDATORY`, `ASP_UNAUTHENTICATED_PUBLIC_KONG_ROUTE_FORBIDDEN`).
5. **`kong/**` Human-Review Hold & Scoped GitHub App Auth**:
   - Any change under `kong/**` is always held for human review (`requires_human_review=True`, never auto-merged).
   - Producer-to-registry sync uses a **GitHub App scoped solely to `COPUR/Api-Souq-Plus`** (`github_app_scoped`); cross-repo write PATs are forbidden (`ASP_CROSS_REPO_WRITE_PAT_FORBIDDEN`).
   - Wave-1 pilot is capped at **`1..2` repositories** (`EV_PnC_Consent_contracts` + 1 runtime API service; no bulk 81-repo rollout).

---

## 2. End-to-End CI/CD Flow

```mermaid
flowchart LR
  Prod["Producer Repo Merge<br/>(Draft 2020-12 Manifest + Spec)"] --> Gate["EV_PNC_infra-modules<br/>Contract & Breaking-Change Gate<br/>(oasdiff v1.41.0 / Avro / AsyncAPI / Go MCP)"]
  Gate --> App["Scoped GitHub App<br/>(Api-Souq-Plus Only, No Write PAT)"]
  App --> Shard["Per-Service Shard PR<br/>sources/&lt;owner&gt;/&lt;repo&gt;/"]
  Shard --> Ingest["Deterministic Ingester<br/>Catalog + 329-Edge Lineage"]
  Ingest --> Portal["Static Scalar Portal<br/>(OpenAPI 3.1)"]
  Ingest --> Kong["Kong Declarative Config<br/>(kong/** Always Human-Reviewed)"]
```

---

## 3. 11-Card `EL-2` Execution DAG (`1 + 3a -> 2,3 -> 4,5,6 -> 7 -> 8,9 -> 10`)

| Card | EL-2 Slice | Prerequisites | Scope Summary |
| :--- | :--- | :--- | :--- |
| `PLT-70` | `EL-2.1` | None (Wave 0) | ADR + JSON Schema Draft 2020-12 manifest (`REST` \| `event` \| `MCP`, exposure, `consumes[]`) & filename settlement |
| `PLT-80` | `EL-2.3a` | None (Wave 0) | Name / domain / package collision check (`Souq` brand check blocking `PLT-72`) |
| `PLT-71` | `EL-2.2` | `PLT-70` | Reusable contract + breaking-change workflow & Go validator in `EV_PNC_infra-modules` |
| `PLT-72` | `EL-2.3` | `PLT-70`, `PLT-80` | Private `COPUR/Api-Souq-Plus` ruleset, `CODEOWNERS`, and scoped GitHub App (owner push gate) |
| `PLT-73` | `EL-2.4` | `PLT-71`, `PLT-72` | Deterministic catalog + `consumes[]` lineage ingester from `sources/<owner>/<repo>/` shards |
| `PLT-74` | `EL-2.5` | `PLT-71`, `PLT-72` | Kong declarative config derivation + fail-closed auth/route policy gate (`kong/**` human-held) |
| `PLT-75` | `EL-2.6` | `PLT-71`, `PLT-72` | Producer-to-registry sync on merge (dispatch model, per-service PRs, scoped GitHub App) |
| `PLT-76` | `EL-2.7` | `PLT-73`, `PLT-74`, `PLT-75` | Pilot on 2 repositories (`EV_PnC_Consent_contracts` + 1 runtime API service) |
| `PLT-77` | `EL-2.8` | `PLT-76` | Static API-first Scalar portal (`OpenAPI 3.1`) |
| `PLT-78` | `EL-2.9` | `PLT-76` | Consumer-impact check (`329` integrations) + wave-by-wave fleet rollout plan |
| `PLT-79` | `EL-2.10` | `PLT-77`, `PLT-78` | Runtime drift check + retire `tools/refresh.sh` and local LaunchAgent SPOF |
