"""Red-first TDD unit & acceptance tests for PLT-73:
[EL-2.4] Api-Souq-Plus ingester: deterministic catalog + lineage from per-service shards.

Trace: PLT-73 / UC-PLT-BACKLOG / PLT-FS-BACKLOG / PLT-F-73 / UC-PLT-46 / PLT-FS-10 / PLT-F55
Gherkin: features/backlog/plt_73.feature
"""

from __future__ import annotations

import hashlib
import json
import pathlib
import shutil
import subprocess
import pytest

ROOT = pathlib.Path(__file__).resolve().parents[2]
FEATURE_PATH = ROOT / "features" / "backlog" / "plt_73.feature"
DOC_PATH = ROOT / "docs" / "adoption" / "plt-73-asp-deterministic-catalog-ingester.md"


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _write_pilot_tree(base: pathlib.Path) -> pathlib.Path:
    """Create a multi-shard pilot sources/<owner>/<repo>/ tree exercising versions, latest alias, changelogs, and consumes[]."""
    sources = base / "sources"

    # Producer 1: consent-service (multiple versions: 1.0.0, 1.2.0, 2.0.0 breaking on main, 2.1.0-rc.1 pre-release on main,
    # 3.0.0 experimental lifecycle on main, 2.2.0 active on feature branch -> latest MUST be 2.0.0!)
    consent_dir = sources / "COPUR" / "EV_PnC_Consent_contracts"
    (consent_dir / "blobs").mkdir(parents=True, exist_ok=True)

    blobs_consent = {
        "blobs/consent-v1.0.0.openapi.json": b'{"openapi":"3.1.0","info":{"title":"Consent API","version":"1.0.0"}}',
        "blobs/consent-v1.2.0.openapi.json": b'{"openapi":"3.1.0","info":{"title":"Consent API","version":"1.2.0"}}',
        "blobs/consent-v2.0.0.openapi.json": b'{"openapi":"3.1.0","info":{"title":"Consent API","version":"2.0.0"}}',
        "blobs/consent-v2.1.0-rc.1.openapi.json": b'{"openapi":"3.1.0","info":{"title":"Consent API","version":"2.1.0-rc.1"}}',
        "blobs/consent-v3.0.0-exp.openapi.json": b'{"openapi":"3.1.0","info":{"title":"Consent API","version":"3.0.0"}}',
        "blobs/consent-v2.2.0-branch.openapi.json": b'{"openapi":"3.1.0","info":{"title":"Consent API","version":"2.2.0"}}',
        "blobs/consent-events-v1.0.0.asyncapi.json": b'{"asyncapi":"3.0.0","info":{"title":"Consent Events","version":"1.0.0"}}',
    }
    for rel, raw in blobs_consent.items():
        (consent_dir / rel).write_bytes(raw)

    c1 = "1" * 40
    c2 = "2" * 40
    c3 = "3" * 40
    c4 = "4" * 40
    c5 = "5" * 40
    consent_shard = {
        "schemaVersion": "1.0.0",
        "product": "Consent",
        "repository": "COPUR/EV_PnC_Consent_contracts",
        "ownerSquad": "con-squad",
        "service": {"id": "consent-service"},
        "commitHistory": [
            {"seq": 1, "commitSha": c1, "parentSha": None},
            {"seq": 2, "commitSha": c2, "parentSha": c1},
            {"seq": 3, "commitSha": c3, "parentSha": c2},
            {"seq": 4, "commitSha": c4, "parentSha": c3},
            {"seq": 5, "commitSha": c5, "parentSha": c4},
        ],
        "contracts": [
            {
                "id": "consent-rest-api",
                "kind": "openapi",
                "specVersion": "3.1.0",
                "exposure": "partner",
                "dataClassification": "confidential",
                "gateway": {
                    "basePath": "/api/v1/consents",
                    "authPolicyRef": "oauth2-partner-jwt",
                    "rateLimitProfile": "tier-partner-std",
                },
                "versions": [
                    {
                        "version": "1.0.0",
                        "branch": "main",
                        "lifecycle": "deprecated",
                        "sunsetAt": "2027-06-30T00:00:00Z",
                        "commitSha": c1,
                        "commitSeq": 1,
                        "blobPath": "blobs/consent-v1.0.0.openapi.json",
                        "sha256": _sha256_bytes(blobs_consent["blobs/consent-v1.0.0.openapi.json"]),
                        "breakingChangelog": [],
                    },
                    {
                        "version": "1.2.0",
                        "branch": "main",
                        "lifecycle": "active",
                        "commitSha": c2,
                        "commitSeq": 2,
                        "blobPath": "blobs/consent-v1.2.0.openapi.json",
                        "sha256": _sha256_bytes(blobs_consent["blobs/consent-v1.2.0.openapi.json"]),
                        "breakingChangelog": [],
                    },
                    {
                        "version": "2.0.0",
                        "branch": "main",
                        "lifecycle": "active",
                        "commitSha": c3,
                        "commitSeq": 3,
                        "blobPath": "blobs/consent-v2.0.0.openapi.json",
                        "sha256": _sha256_bytes(blobs_consent["blobs/consent-v2.0.0.openapi.json"]),
                        "breakingChangelog": [
                            {
                                "tool": "oasdiff",
                                "ruleId": "response-property-removed",
                                "severity": "ERR",
                                "summary": "removed legacy field subjectLegacyCode from GET /consents/{id}",
                            }
                        ],
                    },
                    {
                        "version": "2.1.0-rc.1",
                        "branch": "main",
                        "lifecycle": "active",
                        "commitSha": c4,
                        "commitSeq": 4,
                        "blobPath": "blobs/consent-v2.1.0-rc.1.openapi.json",
                        "sha256": _sha256_bytes(blobs_consent["blobs/consent-v2.1.0-rc.1.openapi.json"]),
                        "breakingChangelog": [],
                    },
                    {
                        "version": "3.0.0",
                        "branch": "main",
                        "lifecycle": "experimental",
                        "commitSha": c5,
                        "commitSeq": 5,
                        "blobPath": "blobs/consent-v3.0.0-exp.openapi.json",
                        "sha256": _sha256_bytes(blobs_consent["blobs/consent-v3.0.0-exp.openapi.json"]),
                        "breakingChangelog": [],
                    },
                    {
                        "version": "2.2.0",
                        "branch": "feat/preview",
                        "lifecycle": "active",
                        "commitSha": c5,
                        "commitSeq": 5,
                        "blobPath": "blobs/consent-v2.2.0-branch.openapi.json",
                        "sha256": _sha256_bytes(blobs_consent["blobs/consent-v2.2.0-branch.openapi.json"]),
                        "breakingChangelog": [],
                    },
                ],
            },
            {
                "id": "consent-lifecycle-events",
                "kind": "asyncapi",
                "specVersion": "3.0.0",
                "exposure": "internal",
                "dataClassification": "internal",
                "versions": [
                    {
                        "version": "1.0.0",
                        "branch": "main",
                        "lifecycle": "active",
                        "commitSha": c2,
                        "commitSeq": 2,
                        "blobPath": "blobs/consent-events-v1.0.0.asyncapi.json",
                        "sha256": _sha256_bytes(blobs_consent["blobs/consent-events-v1.0.0.asyncapi.json"]),
                        "breakingChangelog": [],
                    }
                ],
            },
        ],
        "consumes": [],
    }
    (consent_dir / "shard.json").write_text(json.dumps(consent_shard, indent=2), encoding="utf-8")

    # Consumer + MCP Producer 2: payments-service (consumes consent-rest-api and consent-lifecycle-events)
    pay_dir = sources / "COPUR" / "EV_PNC_payments"
    (pay_dir / "blobs").mkdir(parents=True, exist_ok=True)
    pay_mcp_blob = b'{"mcpVersion":"2025-03-26","server":{"name":"payments-query-mcp","version":"1.1.0"},"tools":[{"name":"get_payment_status"}]}'
    (pay_dir / "blobs" / "payments-mcp-v1.1.0.json").write_bytes(pay_mcp_blob)

    p1 = "a" * 40
    pay_shard = {
        "schemaVersion": "1.0.0",
        "product": "Payments",
        "repository": "COPUR/EV_PNC_payments",
        "ownerSquad": "pay-squad",
        "service": {"id": "payments-service"},
        "commitHistory": [{"seq": 1, "commitSha": p1, "parentSha": None}],
        "contracts": [
            {
                "id": "payments-readonly-mcp",
                "kind": "mcp",
                "specVersion": "2025-03-26",
                "exposure": "internal",
                "dataClassification": "confidential",
                "versions": [
                    {
                        "version": "1.1.0",
                        "branch": "main",
                        "lifecycle": "active",
                        "commitSha": p1,
                        "commitSeq": 1,
                        "blobPath": "blobs/payments-mcp-v1.1.0.json",
                        "sha256": _sha256_bytes(pay_mcp_blob),
                        "breakingChangelog": [
                            {
                                "tool": "mcp-struct-diff",
                                "ruleId": "initial-release",
                                "severity": "INFO",
                                "summary": "initial published MCP contract",
                            }
                        ],
                    }
                ],
            }
        ],
        "consumes": [
            {
                "targetServiceId": "consent-service",
                "targetContractId": "consent-rest-api",
                "versionRange": ">=1.2.0 <3.0.0",
                "transport": "https",
            },
            {
                "targetServiceId": "consent-service",
                "targetContractId": "consent-lifecycle-events",
                "versionRange": "^1.0.0",
                "transport": "kafka",
            },
        ],
    }
    (pay_dir / "shard.json").write_text(json.dumps(pay_shard, indent=2), encoding="utf-8")
    return base


def test_plt_73_gherkin_feature_parses_without_boilerplate():
    from gherkin.parser import Parser

    assert FEATURE_PATH.is_file(), "features/backlog/plt_73.feature missing"
    raw = FEATURE_PATH.read_text(encoding="utf-8")
    doc = Parser().parse(raw)
    feat = doc["feature"]
    tags = {t["name"] for t in feat["tags"]}
    assert {
        "@PLT-73",
        "@EL-2.4",
        "@UC-PLT-BACKLOG",
        "@PLT-FS-BACKLOG",
        "@PLT-F-73",
        "@UC-PLT-46",
        "@PLT-FS-10",
        "@PLT-F55",
    } <= tags
    scenarios = [c["scenario"]["name"] for c in feat["children"] if "scenario" in c]
    assert len(scenarios) >= 4
    assert "is implemented as described" not in raw
    assert "handles that input" not in raw


def test_single_loader_asp_catalog_ingester_env_defaults_overrides_and_fail_closed():
    from orchestrator import config

    defaults = config.asp_catalog_ingester_env({})
    assert defaults["enabled"] is True
    assert defaults["card_id"] == "PLT-73"
    assert defaults["registry_repo"] == "COPUR/Api-Souq-Plus"
    assert defaults["owner_push_approved"] is False
    assert defaults["schema_version"] == "1.0.0"
    assert defaults["expected_fleet_edges"] == 329
    assert (
        defaults["workflow_id_pattern"]
        == "/plt/asp-catalog-ingestion/api-souq-plus-registry/mvp-1/deterministic-shard-ingester/v01/ingest-service-shards"
    )

    over = config.asp_catalog_ingester_env(
        {
            "CHIEF_ASP_INGESTER_ENABLED": "false",
            "CHIEF_ASP_REPO_PUSH_APPROVED": "true",
            "CHIEF_ASP_INGESTER_EXPECTED_EDGES": "400",
        }
    )
    assert over["enabled"] is False
    assert over["owner_push_approved"] is True
    assert over["expected_fleet_edges"] == 400

    for bad_env in (
        {"CHIEF_ASP_INGESTER_ENABLED": "maybe"},
        {"CHIEF_ASP_REPO_PUSH_APPROVED": "maybe"},
        {"CHIEF_ASP_INGESTER_SCHEMA_VERSION": "v1"},
        {"CHIEF_ASP_INGESTER_EXPECTED_EDGES": "0"},
        {"CHIEF_ASP_INGESTER_EXPECTED_EDGES": "abc"},
        {"CHIEF_ASP_INGESTER_WORKFLOW_ID": "/too/short"},
    ):
        with pytest.raises(config.ConfigError):
            config.asp_catalog_ingester_env(bad_env)


def test_pilot_shard_ingestion_latest_alias_changelog_schema_and_clean_regeneration(tmp_path):
    from orchestrator import config, asp_catalog_ingester as ing

    policy = ing.AspIngesterPolicy.from_env(config.asp_catalog_ingester_env({}))
    root = _write_pilot_tree(tmp_path / "registry")
    out_dir = root / "catalog"

    res = ing.ingest_shards_from_tree(root / "sources", policy, write_catalog_dir=out_dir)
    assert res.ok is True, f"unexpected violations: {res.violations}"
    assert (out_dir / "index.json").is_file()
    assert (out_dir / "lineage.json").is_file()

    # 1. Clean regeneration check (CI `git diff --exit-code` equivalent).
    clean = ing.check_regeneration_clean(root / "sources", out_dir, policy)
    assert clean.clean is True and clean.drift_files == ()

    # Mutating catalog/index.json on disk is caught by check_regeneration_clean.
    idx_path = out_dir / "index.json"
    orig_bytes = idx_path.read_bytes()
    idx_path.write_bytes(orig_bytes + b"\n")
    dirty = ing.check_regeneration_clean(root / "sources", out_dir, policy)
    assert dirty.clean is False and "catalog/index.json" in dirty.drift_files
    idx_path.write_bytes(orig_bytes)

    # 2. Schema-valid catalog/index.json for pilot shards.
    catalog_obj = json.loads(orig_bytes.decode("utf-8"))
    assert ing.validate_catalog_index_schema(catalog_obj) == []

    # 3. AC(5): Latest alias resolves to highest stable version published from main (2.0.0),
    # ignoring 2.1.0-rc.1 (pre-release), 3.0.0 (experimental lifecycle), and 2.2.0 (non-main branch),
    # while keeping older versions (1.0.0, 1.2.0) and pre-releases queryable + preserving breakingChangelog!
    latest = ing.resolve_service_contract(catalog_obj, "consent-service", "consent-rest-api", "latest")
    assert latest is not None
    assert latest["version"] == "2.0.0"
    assert latest["aliasUrl"] == "/catalog/services/consent-service/contracts/consent-rest-api/versions/latest"
    assert latest["breakingChangelog"][0]["tool"] == "oasdiff"
    assert latest["breakingChangelog"][0]["ruleId"] == "response-property-removed"

    v100 = ing.resolve_service_contract(catalog_obj, "consent-service", "consent-rest-api", "1.0.0")
    v120 = ing.resolve_service_contract(catalog_obj, "consent-service", "consent-rest-api", "1.2.0")
    v_rc = ing.resolve_service_contract(catalog_obj, "consent-service", "consent-rest-api", "2.1.0-rc.1")
    assert v100 is not None and v100["version"] == "1.0.0" and v100["lifecycle"] == "deprecated"
    assert v120 is not None and v120["version"] == "1.2.0"
    assert v_rc is not None and v_rc["version"] == "2.1.0-rc.1" and v_rc["isPrerelease"] is True
    assert ing.resolve_service_contract(catalog_obj, "consent-service", "consent-rest-api", "9.9.9") is None

    # Lineage verified.
    lineage_obj = json.loads((out_dir / "lineage.json").read_text(encoding="utf-8"))
    assert lineage_obj["edgeCount"] == 2
    assert lineage_obj["edges"][0]["consumerServiceId"] == "payments-service"
    assert lineage_obj["edges"][0]["targetServiceId"] == "consent-service"


def test_negative_dangling_consumes_orphan_blob_sha_mismatch_non_monotonic_and_atomic_no_partial_write(tmp_path):
    from orchestrator import config, asp_catalog_ingester as ing

    policy = ing.AspIngesterPolicy.from_env(config.asp_catalog_ingester_env({}))
    disabled_policy = ing.AspIngesterPolicy.from_env(
        config.asp_catalog_ingester_env({"CHIEF_ASP_INGESTER_ENABLED": "false"})
    )

    # Disabled policy fails closed without writing partial output.
    root0 = _write_pilot_tree(tmp_path / "dis")
    out0 = root0 / "catalog"
    r_dis = ing.ingest_shards_from_tree(root0 / "sources", disabled_policy, write_catalog_dir=out0)
    assert not r_dis.ok and r_dis.violations == ("ASP_INGESTER_DISABLED_FAIL_CLOSED",)
    assert not out0.exists()

    # Case A: Orphan blob under sources/<owner>/<repo>/blobs/ fails closed.
    root_orphan = _write_pilot_tree(tmp_path / "orphan")
    (root_orphan / "sources" / "COPUR" / "EV_PNC_payments" / "blobs" / "unreferenced.json").write_bytes(b"{}")
    out_orphan = root_orphan / "catalog"
    r_orphan = ing.ingest_shards_from_tree(root_orphan / "sources", policy, write_catalog_dir=out_orphan)
    assert not r_orphan.ok
    assert any(v.startswith("ASP_ORPHAN_CONTRACT_BLOB:") for v in r_orphan.violations)
    assert not out_orphan.exists()

    # Case B: SHA-256 mismatch on a contract blob fails closed.
    root_sha = _write_pilot_tree(tmp_path / "sha")
    (root_sha / "sources" / "COPUR" / "EV_PNC_payments" / "blobs" / "payments-mcp-v1.1.0.json").write_bytes(
        b'{"tampered":true}'
    )
    out_sha = root_sha / "catalog"
    r_sha = ing.ingest_shards_from_tree(root_sha / "sources", policy, write_catalog_dir=out_sha)
    assert not r_sha.ok
    assert any(v.startswith("ASP_BLOB_SHA256_MISMATCH:") for v in r_sha.violations)
    assert not out_sha.exists()

    # Case C: Dangling consumes[] reference fails closed.
    root_dang = _write_pilot_tree(tmp_path / "dangling")
    pay_shard_path = root_dang / "sources" / "COPUR" / "EV_PNC_payments" / "shard.json"
    pay_data = json.loads(pay_shard_path.read_text(encoding="utf-8"))
    pay_data["consumes"].append(
        {
            "targetServiceId": "non-existent-service",
            "targetContractId": "ghost-api",
            "versionRange": "^1.0.0",
            "transport": "https",
        }
    )
    pay_shard_path.write_text(json.dumps(pay_data), encoding="utf-8")
    out_dang = root_dang / "catalog"
    r_dang = ing.ingest_shards_from_tree(root_dang / "sources", policy, write_catalog_dir=out_dang)
    assert not r_dang.ok
    assert any(v.startswith("ASP_DANGLING_CONSUMES_EDGE:") for v in r_dang.violations)
    assert not out_dang.exists()

    # Case D: Non-monotonic commit order / broken parentSha chain fails closed.
    root_mono = _write_pilot_tree(tmp_path / "mono")
    con_shard_path = root_mono / "sources" / "COPUR" / "EV_PnC_Consent_contracts" / "shard.json"
    con_data = json.loads(con_shard_path.read_text(encoding="utf-8"))
    con_data["commitHistory"][1]["parentSha"] = "f" * 40  # wrong parent!
    con_data["contracts"][0]["versions"][1]["commitSeq"] = 0  # non-monotonic regression!
    con_shard_path.write_text(json.dumps(con_data), encoding="utf-8")
    out_mono = root_mono / "catalog"
    r_mono = ing.ingest_shards_from_tree(root_mono / "sources", policy, write_catalog_dir=out_mono)
    assert not r_mono.ok
    assert any("MONOTONIC" in v or "COMMIT_CHAIN" in v for v in r_mono.violations)
    assert not out_mono.exists()

    # Case E: Additional structural fail-closed checks (empty shards, missing sources dir, malformed JSON,
    # bad product/identity/duplicate service/empty contracts/bad metadata/duplicate contract/bad semver/
    # duplicate version/bad lifecycle/bad digest/missing blob/bad consumes edge/schema validator errors).
    assert ing.ingest_service_shards([], policy).violations == ("ASP_EMPTY_SHARD_SET",)
    assert ing.ingest_shards_from_tree(tmp_path / "no-such-dir", policy).ok is False
    bad_json_dir = tmp_path / "badjson" / "sources" / "COPUR" / "Broken"
    bad_json_dir.mkdir(parents=True)
    (bad_json_dir / "shard.json").write_text("{not-json", encoding="utf-8")
    assert any("ASP_INVALID_SHARD_JSON" in v for v in ing.ingest_shards_from_tree(tmp_path / "badjson" / "sources", policy).violations)
    assert ing.check_regeneration_clean(tmp_path / "badjson" / "sources", tmp_path / "cat", policy).clean is False

    c1 = "1" * 40
    bad_shards = [
        {"product": "UnknownProd", "repository": "", "service": {"id": ""}},
        {
            "product": "Consent",
            "repository": "COPUR/S1",
            "service": {"id": "dup-svc"},
            "commitHistory": [],
            "contracts": [],
        },
        {
            "product": "Consent",
            "repository": "COPUR/S2",
            "service": {"id": "dup-svc"},
            "commitHistory": [{"seq": 1, "commitSha": c1, "parentSha": c1}],
            "contracts": [],
        },
        {
            "product": "Consent",
            "repository": "COPUR/S3",
            "service": {"id": "edge-svc"},
            "commitHistory": [{"seq": 0, "commitSha": "short", "parentSha": None}, {"seq": 1, "commitSha": c1, "parentSha": c1}],
            "contracts": [
                {"id": "", "kind": "bad", "exposure": "public"},
                {"id": "c-empty", "kind": "openapi", "exposure": "internal", "versions": []},
                {"id": "c-empty", "kind": "openapi", "exposure": "internal", "versions": []},
                {
                    "id": "c-vers",
                    "kind": "openapi",
                    "exposure": "internal",
                    "versions": [
                        {"version": "not-semver", "commitSha": c1, "commitSeq": 1, "blobPath": "b", "sha256": "a" * 64},
                        {"version": "1.0.0", "lifecycle": "bad", "commitSha": c1, "commitSeq": 1, "blobPath": "b", "sha256": "a" * 64},
                        {"version": "1.0.0", "lifecycle": "active", "commitSha": c1, "commitSeq": 1, "blobPath": "", "sha256": "short"},
                        {"version": "1.0.1", "lifecycle": "experimental", "commitSha": c1, "commitSeq": 1, "blobPath": "missing.json", "sha256": "a" * 64},
                    ],
                },
            ],
            "consumes": [{"targetServiceId": "", "targetContractId": "x", "versionRange": "", "transport": "bad"}],
        },
    ]
    r_many = ing.ingest_service_shards(bad_shards, policy)
    assert not r_many.ok and len(r_many.violations) >= 8

    # Schema validator negative cases + resolve_service_contract edge cases.
    bad_cat = {
        "cardId": "PLT-73",
        "derivedViewOnly": False,
        "schemaVersion": "1.0.0",
        "serviceCount": 1,
        "systemOfRecord": "producer-repositories",
        "services": [
            {
                "serviceId": "s",
                "product": "BadProduct",
                "contracts": [
                    {
                        "id": "c",
                        "kind": "bad",
                        "exposure": "bad",
                        "latestVersion": "1.0.0-rc.1",
                        "versions": [{"version": "1.0.0-rc.1", "isPrerelease": True, "lifecycle": "experimental", "branch": "dev"}],
                    }
                ],
            }
        ],
    }
    assert len(ing.validate_catalog_index_schema(bad_cat)) >= 4
    assert ing.validate_catalog_index_schema({"wrong": True}) != []
    no_latest_cat = {
        "services": [{"serviceId": "s", "contracts": [{"id": "c", "latestVersion": None, "versions": []}]}]
    }
    assert ing.resolve_service_contract(no_latest_cat, "other", "c", "latest") is None
    assert ing.resolve_service_contract(no_latest_cat, "s", "other", "latest") is None
    assert ing.resolve_service_contract(no_latest_cat, "s", "c", "latest") is None


def test_byte_identical_idempotency_across_329_integration_edges_and_go_blueprint_and_markdown(tmp_path):
    from orchestrator import config, asp_catalog_ingester as ing

    policy = ing.AspIngesterPolicy.from_env(config.asp_catalog_ingester_env({}))

    # Build a synthetic 24-service topology across the 12 governed products with exact 329 consumes[] integration edges.
    products = list(ing.GOVERNED_PRODUCTS)
    assert len(products) == 12
    shards: list[dict] = []
    num_services = 24
    for idx in range(num_services):
        svc_id = f"svc-{idx:02d}"
        c_sha = f"{idx + 1:040x}"
        blob_raw = json.dumps({"openapi": "3.1.0", "info": {"title": svc_id, "version": "1.0.0"}}).encode("utf-8")
        shards.append(
            {
                "schemaVersion": "1.0.0",
                "product": products[idx % len(products)],
                "repository": f"COPUR/EV_PNC_{svc_id.replace('-', '_')}",
                "ownerSquad": "plt-squad",
                "service": {"id": svc_id},
                "commitHistory": [{"seq": 1, "commitSha": c_sha, "parentSha": None}],
                "contracts": [
                    {
                        "id": f"{svc_id}-api",
                        "kind": "openapi",
                        "specVersion": "3.1.0",
                        "exposure": "internal",
                        "dataClassification": "internal",
                        "versions": [
                            {
                                "version": "1.0.0",
                                "branch": "main",
                                "lifecycle": "active",
                                "commitSha": c_sha,
                                "commitSeq": 1,
                                "blobPath": f"blobs/{svc_id}.openapi.json",
                                "sha256": _sha256_bytes(blob_raw),
                                "breakingChangelog": [],
                            }
                        ],
                    }
                ],
                "consumes": [],
                "_inline_blobs": {f"blobs/{svc_id}.openapi.json": blob_raw},
            }
        )

    added_edges = 0
    for src_i in range(num_services):
        for dst_i in range(num_services):
            if src_i == dst_i:
                continue
            if added_edges >= 329:
                break
            target_svc = f"svc-{dst_i:02d}"
            shards[src_i]["consumes"].append(
                {
                    "targetServiceId": target_svc,
                    "targetContractId": f"{target_svc}-api",
                    "versionRange": "^1.0.0",
                    "transport": "https",
                }
            )
            added_edges += 1
        if added_edges >= 329:
            break
    assert added_edges == 329

    r1 = ing.ingest_service_shards(shards, policy)
    r2 = ing.ingest_service_shards(list(reversed(shards)), policy)
    assert r1.ok is True and r2.ok is True
    assert r1.index_json_bytes == r2.index_json_bytes
    assert r1.lineage_json_bytes == r2.lineage_json_bytes
    lineage = json.loads(r1.lineage_json_bytes.decode("utf-8"))
    assert lineage["edgeCount"] == 329
    assert ing.validate_catalog_index_schema(json.loads(r1.index_json_bytes.decode("utf-8"))) == []

    # Verify canonical PLT-73 dossier completeness & strict anonymity.
    assert DOC_PATH.is_file(), f"missing canonical PLT-73 dossier: {DOC_PATH}"
    doc_text = DOC_PATH.read_text(encoding="utf-8")
    assert ing.validate_asp_ingester_markdown(doc_text) == []
    assert ing.validate_asp_ingester_markdown("# Incomplete\n") != []
    assert any(
        "anonymity" in e
        for e in ing.validate_asp_ingester_markdown(doc_text + "\nContact: personal@gmail.com\n")
    )

    # Verify pure-Go (ADR-0021 zero-Python) registry ingester blueprint compiles and passes `go test`!
    go_files = ing.render_go_registry_ingester_source()
    assert "go.mod" in go_files and "ingester.go" in go_files and "ingester_test.go" in go_files
    go_dir = tmp_path / "go-ingester-verify"
    go_dir.mkdir(parents=True, exist_ok=True)
    for rel_name, content in go_files.items():
        target = go_dir / rel_name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")

    go_bin = shutil.which("go") or str(pathlib.Path.home() / ".local" / "bin" / "go")
    proc = subprocess.run(
        [go_bin, "test", "-v", "./..."],
        cwd=str(go_dir),
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert proc.returncode == 0, f"Go ingester blueprint failed go test:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
