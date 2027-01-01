# `[EL-2.4]` Deterministic Shard Catalog & Lineage Ingester (`PLT-73`)

- **Card**: `PLT-73` (`8qbrykhg6v7hwj5bwqyagzjh`)
- **Slice**: `EL-2.4` (Deterministic Per-Service Shard Catalog & Lineage Ingester)
- **Traceability**: `UC-PLT-BACKLOG` / `PLT-FS-BACKLOG` / `PLT-F-73` · `UC-PLT-46` / `PLT-FS-10` / `PLT-F55`
- **Workflow ID Pattern**: `/plt/asp-catalog-ingestion/api-souq-plus-registry/mvp-1/deterministic-shard-ingester/v01/ingest-service-shards`
- **Prerequisites**: `PLT-70` (`EL-2.1` Draft 2020-12 manifest & catalog-index schema) and `PLT-72` (`EL-2.3` private registry governance & owner push gate)
- **Enforcement Module**: `src/orchestrator/asp_catalog_ingester.py` (`orchestrator.config.asp_catalog_ingester_env`) + pure-Go `1.27` registry blueprint (`render_go_registry_ingester_source`)

---

## 1. System-of-Record & Owner Push Hold Gate

1. **Producer Repositories Stay System of Record**: Per-service shards under `sources/<owner>/<repo>/` (`shard.json` + content-addressed contract blobs keyed by repository, 40-char commit SHA, and 64-hex `sha256`) are synced via per-service PRs. `catalog/index.json`, `catalog/lineage.json`, the static Scalar OpenAPI 3.1 portal, and Kong declarative configuration are pure derived views — zero out-of-band writes from any workstation daemon.
2. **Owner Push Approval Hold (`NO push until owner approves`)**: While `CHIEF_ASP_REPO_PUSH_APPROVED` (`owner_push_approved`) defaults to `false`, zero commits or pushes are sent to the private registry repository; the deterministic ingester engine and compiled Go `1.27` blueprint (`ADR-0021` zero-Python) are verified in CI here and staged for immediate activation upon `product-owner` push sign-off.

---

## 2. Five Mandatory Acceptance Invariants (`EL-2.4`)

1. **Clean CI Regeneration (`git diff --exit-code`)**: `check_regeneration_clean` regenerates `catalog/index.json` and `catalog/lineage.json` in memory and verifies zero byte drift against committed catalog files, matching `git diff --exit-code` in CI.
2. **Fail-Closed Referential & Content Integrity (`329` `consumes[]` Integration Edges)**:
   - Every `consumes[]` edge across the 12 governed products and `329` service integration edges MUST resolve to a registered `(targetServiceId, targetContractId)` (`ASP_DANGLING_CONSUMES_EDGE`).
   - Every file under `sources/<owner>/<repo>/` outside `shard.json` MUST be referenced by at least one published version (`ASP_ORPHAN_CONTRACT_BLOB`), and its `sha256` digest MUST match the blob bytes (`ASP_BLOB_SHA256_MISMATCH`).
   - Per-shard `commitHistory` (`seq` + `parentSha`) and contract version `commitSeq` MUST advance monotonically (`ASP_NON_MONOTONIC_COMMIT_CHAIN`, `ASP_NON_MONOTONIC_VERSION_COMMIT`).
   - Any failure aborts atomically before writing partial files to `catalog/`.
3. **Byte-Identical Determinism**: Canonical sorting of services, contracts, SemVer versions, and lineage edges combined with deterministic JSON serialization guarantees running the generator twice on any shard ordering yields byte-identical `catalog/index.json` and `catalog/lineage.json`.
4. **Schema-Valid `catalog/index.json`**: `validate_catalog_index_schema` enforces Draft 2020-12 structural compliance for all pilot and fleet shards.
5. **Highest Stable `main` Version as `latest` + Breaking-Change Changelogs**:
   - The catalog retains every published contract version per service so historical and pre-release versions remain queryable by explicit version URL (`/catalog/services/<service>/contracts/<contract>/versions/<semver>`).
   - `latestVersion` and the stable `latest` alias (`/catalog/services/<service>/contracts/<contract>/versions/latest`) always resolve to the **highest stable version published from `main`** (`lifecycle` in `active` or `deprecated`, `branch == "main"`, and no SemVer pre-release suffix — experimental and pre-release versions are never `latest`).
   - Every published version stores its `breakingChangelog` entries produced by `oasdiff` (OpenAPI 3.1), Avro `BACKWARD_TRANSITIVE`, AsyncAPI diff, or MCP structural diff.
