@PLT-73 @EL-2.4 @UC-PLT-BACKLOG @PLT-FS-BACKLOG @PLT-F-73 @UC-PLT-46 @PLT-FS-10 @PLT-F55 @kaneo-backlog
Feature: Deterministic per-service shard catalog and lineage ingester with latest stable alias and breaking-change changelog (EL-2.4)
  As the platform owner
  I want per-service contract shards under sources/<owner>/<repo>/ ingested deterministically into schema-valid catalog/index.json and catalog/lineage.json derived views, coupled with a pure-Go ingester blueprint for the private registry repository (with zero push before owner approval)
  So that regeneration is clean in CI (git diff --exit-code), dangling consumes[], orphan blobs, sha256 mismatches, and non-monotonic commit history fail closed, two runs yield byte-identical output, latest resolves strictly to the highest stable main-branch version (never pre-release or experimental), historical versions stay queryable, and breaking-change changelogs are preserved per published version.

  @happy @deterministic @latest-alias @lineage
  Scenario: Ingesting valid per-service shards produces schema-valid catalog/index.json and catalog/lineage.json with highest stable main version as latest and breaking-change changelogs
    Given the single config loader provides "asp_catalog_ingester_env" for "PLT-73" with schema version "1.0.0", owner push approval defaulting to false, and workflow pattern "/plt/asp-catalog-ingestion/api-souq-plus-registry/mvp-1/deterministic-shard-ingester/v01/ingest-service-shards"
    And pilot per-service shards under "sources/<owner>/<repo>/" publish stable main versions ("1.0.0", "1.2.0", "2.0.0" with oasdiff breaking changelog) alongside pre-release ("2.1.0-rc.1"), experimental lifecycle, and non-main branch versions, plus valid "consumes[]" integration edges
    When "ingest_shards_from_tree" validates monotonic commit order, contract blob sha256 digests, orphan freedom, and "consumes[]" referential integrity
    Then "catalog/index.json" and "catalog/lineage.json" are emitted deterministically and pass "validate_catalog_index_schema"
    And "resolve_service_contract(catalog, service_id, contract_id, 'latest')" resolves strictly to "2.0.0" (highest stable active/deprecated version published from main), while older versions ("1.0.0", "1.2.0") and pre-release ("2.1.0-rc.1") remain queryable by explicit version with their stored breaking-change changelogs
    And "check_regeneration_clean" confirms zero drift against on-disk "catalog/index.json" and "catalog/lineage.json" (equivalent to "git diff --exit-code" == 0)

  @negative @fail-closed
  Scenario: Dangling consumes[], orphan contract blobs, sha256 digest mismatch, non-monotonic commit order, duplicate version, or disabled policy fails closed without writing partial catalog state
    Given a target catalog output directory with no partial artifacts
    When "ingest_shards_from_tree" encounters a dangling "consumes[]" target service or contract, an unreferenced orphan blob under "sources/<owner>/<repo>/", a contract blob sha256 mismatch, a non-monotonic commit sequence or unknown parent commit SHA, an invalid SemVer or unknown product, or a disabled ingester policy
    Then ingestion fails closed with explicit violation codes and writes zero partial files to "catalog/index.json" or "catalog/lineage.json"

  @idempotency @byte-identical @scale-329-edges
  Scenario: Running the ingester twice across shuffled inputs and a 329-edge integration topology yields byte-identical catalog/index.json and catalog/lineage.json
    Given a multi-service shard topology encoding 329 "consumes[]" integration edges across the 12 governed products
    When "ingest_service_shards" executes twice with reversed input shard ordering
    Then both runs produce byte-identical "catalog/index.json" and "catalog/lineage.json" payloads with all 329 lineage edges sorted canonically

  @go-blueprint @documentation @anonymity
  Scenario: Pure-Go registry ingester source blueprint compiles and passes go test while canonical PLT-73 dossier passes completeness and strict anonymity checks
    Given "render_go_registry_ingester_source()" generates the pure-Go (ADR-0021 zero-Python) deterministic ingester package for the private registry repository (held from push until owner approval) and "docs/adoption/plt-73-asp-deterministic-catalog-ingester.md" documents the EL-2.4 specification
    When the generated Go source is compiled and tested in an isolated temporary directory and "validate_asp_ingester_markdown" checks required acceptance sections, workflow ID, and personal-identity hygiene
    Then "go test" passes on the generated Go ingester and markdown validation reports zero missing sections and zero personal identity leaks
