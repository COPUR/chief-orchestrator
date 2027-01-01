"""Red-first TDD unit & acceptance tests for PLT-77:
[EL-2.8] Api-Souq-Plus static API-first Scalar portal (OpenAPI 3.1; Backstage later only if needed).

Trace: PLT-77 / UC-PLT-BACKLOG / PLT-FS-BACKLOG / PLT-F-77 / UC-PLT-48 / PLT-FS-10 / PLT-F59
Gherkin: features/backlog/plt_77.feature
"""

from __future__ import annotations

import json
import pathlib
import pytest
import yaml

ROOT = pathlib.Path(__file__).resolve().parents[2]
FEATURE_PATH = ROOT / "features" / "backlog" / "plt_77.feature"
DOC_PATH = ROOT / "docs" / "adoption" / "plt-77-asp-static-scalar-portal.md"


def _pilot_catalog_and_blobs():
    catalog = {
        "schemaVersion": "1.0.0",
        "services": [
            {
                "serviceId": "consent-service",
                "product": "Consent",
                "repository": "COPUR/EV_PnC_Consent_contracts",
                "ownerSquad": "con-squad",
                "contracts": [
                    {
                        "id": "consent-public-api",
                        "kind": "openapi",
                        "specVersion": "3.1.0",
                        "exposure": "public",
                        "latestVersion": "2.0.0",
                        "versions": [
                            {
                                "version": "1.0.0",
                                "branch": "main",
                                "lifecycle": "deprecated",
                                "isPrerelease": False,
                                "blobPath": "sources/COPUR/EV_PnC_Consent_contracts/blobs/consent-v1.0.0.json",
                                "breakingChangelog": [],
                            },
                            {
                                "version": "2.0.0",
                                "branch": "main",
                                "lifecycle": "active",
                                "isPrerelease": False,
                                "blobPath": "sources/COPUR/EV_PnC_Consent_contracts/blobs/consent-v2.0.0.json",
                                "breakingChangelog": [
                                    {
                                        "tool": "oasdiff",
                                        "ruleId": "response-property-removed",
                                        "severity": "ERR",
                                        "summary": "removed subjectLegacyCode from GET /consents/{id}",
                                    }
                                ],
                            },
                            {
                                "version": "2.1.0-rc.1",
                                "branch": "main",
                                "lifecycle": "active",
                                "isPrerelease": True,
                                "blobPath": "sources/COPUR/EV_PnC_Consent_contracts/blobs/consent-v2.1.0-rc.1.json",
                                "breakingChangelog": [],
                            },
                        ],
                    },
                    {
                        "id": "consent-partner-events",
                        "kind": "asyncapi",
                        "specVersion": "3.0.0",
                        "exposure": "partner",
                        "latestVersion": "1.0.0",
                        "versions": [
                            {
                                "version": "1.0.0",
                                "branch": "main",
                                "lifecycle": "active",
                                "isPrerelease": False,
                                "blobPath": "sources/COPUR/EV_PnC_Consent_contracts/blobs/consent-events-v1.0.0.json",
                                "breakingChangelog": [],
                            }
                        ],
                    },
                ],
            },
            {
                "serviceId": "payments-service",
                "product": "Payments",
                "repository": "COPUR/EV_PNC_payments",
                "ownerSquad": "pay-squad",
                "contracts": [
                    {
                        "id": "payments-internal-mcp",
                        "kind": "mcp",
                        "specVersion": "2025-03-26",
                        "exposure": "internal",
                        "latestVersion": "1.1.0",
                        "versions": [
                            {
                                "version": "1.1.0",
                                "branch": "main",
                                "lifecycle": "active",
                                "isPrerelease": False,
                                "blobPath": "sources/COPUR/EV_PNC_payments/blobs/payments-mcp-v1.1.0.json",
                                "breakingChangelog": [
                                    {
                                        "tool": "mcp-struct-diff",
                                        "ruleId": "tool-added",
                                        "severity": "INFO",
                                        "summary": "added get_payment_status read-only tool",
                                    }
                                ],
                            }
                        ],
                    }
                ],
            },
        ],
    }
    lineage = {
        "schemaVersion": "1.0.0",
        "edges": [
            {
                "consumerServiceId": "payments-service",
                "targetServiceId": "consent-service",
                "targetContractId": "consent-public-api",
                "transport": "https",
                "versionRange": "^2.0.0",
            },
            {
                "consumerServiceId": "payments-service",
                "targetServiceId": "consent-service",
                "targetContractId": "consent-partner-events",
                "transport": "kafka",
                "versionRange": "^1.0.0",
            },
        ],
    }
    blobs = {
        "sources/COPUR/EV_PnC_Consent_contracts/blobs/consent-v1.0.0.json": b'{"openapi":"3.1.0","info":{"title":"Consent API","version":"1.0.0"}}',
        "sources/COPUR/EV_PnC_Consent_contracts/blobs/consent-v2.0.0.json": b'{"openapi":"3.1.0","info":{"title":"Consent API","version":"2.0.0"}}',
        "sources/COPUR/EV_PnC_Consent_contracts/blobs/consent-v2.1.0-rc.1.json": b'{"openapi":"3.1.0","info":{"title":"Consent API","version":"2.1.0-rc.1"}}',
        "sources/COPUR/EV_PnC_Consent_contracts/blobs/consent-events-v1.0.0.json": b'{"asyncapi":"3.0.0","info":{"title":"Consent Events","version":"1.0.0"},"channels":{"consent.granted":{}}}',
        "sources/COPUR/EV_PNC_payments/blobs/payments-mcp-v1.1.0.json": b'{"mcpVersion":"2025-03-26","server":{"name":"payments-mcp"},"tools":[{"name":"get_payment_status"}],"resources":[{"uri":"asp://payments/ledger"}]}',
    }
    return catalog, lineage, blobs


def test_plt_77_gherkin_feature_parses_without_boilerplate():
    from gherkin.parser import Parser

    assert FEATURE_PATH.is_file(), "features/backlog/plt_77.feature missing"
    raw = FEATURE_PATH.read_text(encoding="utf-8")
    doc = Parser().parse(raw)
    feat = doc["feature"]
    tags = {t["name"] for t in feat["tags"]}
    assert {
        "@PLT-77",
        "@EL-2.8",
        "@UC-PLT-BACKLOG",
        "@PLT-FS-BACKLOG",
        "@PLT-F-77",
        "@UC-PLT-48",
        "@PLT-FS-10",
        "@PLT-F59",
    } <= tags
    scenarios = [c["scenario"]["name"] for c in feat["children"] if "scenario" in c]
    assert len(scenarios) >= 4
    assert "is implemented as described" not in raw
    assert "handles that input" not in raw


def test_single_loader_asp_scalar_portal_env_defaults_overrides_and_fail_closed():
    from orchestrator import config

    defaults = config.asp_scalar_portal_env({})
    assert defaults["enabled"] is True
    assert defaults["card_id"] == "PLT-77"
    assert defaults["registry_repo"] == "COPUR/Api-Souq-Plus"
    assert defaults["owner_push_approved"] is False
    assert defaults["scalar_version"] == "1.28.12"
    assert defaults["max_build_sla_seconds"] == 300
    assert defaults["internal_oidc_required"] is True
    assert (
        defaults["workflow_id_pattern"]
        == "/plt/asp-scalar-portal/api-souq-plus-registry/mvp-1/static-openapi31-portal/v01/build-scalar-portal"
    )

    over = config.asp_scalar_portal_env(
        {
            "CHIEF_ASP_PORTAL_ENABLED": "false",
            "CHIEF_ASP_REPO_PUSH_APPROVED": "true",
            "CHIEF_ASP_PORTAL_SCALAR_VERSION": "1.29.0",
            "CHIEF_ASP_PORTAL_MAX_BUILD_S": "240",
        }
    )
    assert over["enabled"] is False
    assert over["owner_push_approved"] is True
    assert over["scalar_version"] == "1.29.0"
    assert over["max_build_sla_seconds"] == 240

    for bad_env in (
        {"CHIEF_ASP_PORTAL_ENABLED": "maybe"},
        {"CHIEF_ASP_REPO_PUSH_APPROVED": "maybe"},
        {"CHIEF_ASP_PORTAL_SCALAR_VERSION": "latest"},
        {"CHIEF_ASP_PORTAL_MAX_BUILD_S": "0"},
        {"CHIEF_ASP_PORTAL_MAX_BUILD_S": "600"},
        {"CHIEF_ASP_PORTAL_MAX_BUILD_S": "abc"},
        {"CHIEF_ASP_PORTAL_INTERNAL_OIDC": "false"},
        {"CHIEF_ASP_PORTAL_WORKFLOW_ID": "/too/short"},
    ):
        with pytest.raises(config.ConfigError):
            config.asp_scalar_portal_env(bad_env)


def test_scalar_portal_internal_and_public_bundles_latest_alias_changelogs_smoke_and_determinism(tmp_path):
    from orchestrator import config, asp_scalar_portal as sp

    policy = sp.AspScalarPortalPolicy.from_env(config.asp_scalar_portal_env({}))
    catalog, lineage, blobs = _pilot_catalog_and_blobs()

    # 1. Build INTERNAL bundle (renders OpenAPI 3.1 Scalar, AsyncAPI, MCP index, lineage, /catalog.json, /specs/...).
    int_dir = tmp_path / "dist-internal"
    res_int = sp.build_scalar_portal_bundle(
        catalog,
        lineage,
        blobs,
        policy,
        audience="internal",
        oidc_host_configured=True,
        write_dir=int_dir,
    )
    assert res_int.ok is True, f"unexpected internal build violations: {res_int.violations}"
    assert "index.html" in res_int.files
    assert "catalog.json" in res_int.files
    assert "asyncapi/index.html" in res_int.files
    assert "mcp/index.html" in res_int.files
    assert "lineage/index.html" in res_int.files

    # AC(5): Default portal entry point & /specs/.../latest.json resolve to 2.0.0 with oasdiff changelog,
    # while historical 1.0.0 and pre-release 2.1.0-rc.1 remain queryable!
    latest_spec = json.loads(res_int.files["specs/Consent/consent-service/consent-public-api/latest.json"].decode("utf-8"))
    assert latest_spec["info"]["version"] == "2.0.0"
    assert "specs/Consent/consent-service/consent-public-api/1.0.0.json" in res_int.files
    assert "specs/Consent/consent-service/consent-public-api/2.1.0-rc.1.json" in res_int.files
    latest_html = res_int.files["services/Consent/consent-service/consent-public-api/latest/index.html"].decode("utf-8")
    assert "@scalar/api-reference@1.28.12" in latest_html
    assert "response-property-removed" in latest_html
    assert "oasdiff" in latest_html
    assert "1.0.0" in latest_html and "2.1.0-rc.1" in latest_html

    mcp_html = res_int.files["mcp/index.html"].decode("utf-8")
    assert "get_payment_status" in mcp_html and "asp://payments/ledger" in mcp_html

    # AC(2): Smoke check passes cleanly on internal bundle!
    smoke_int = sp.verify_portal_smoke_and_isolation(int_dir, audience="internal")
    assert smoke_int.ok is True, f"internal smoke errors: {smoke_int.violations}"

    # 2. Build PUBLIC bundle: ONLY exposure:public sanitized artifacts — internal & partner specs MUST be absent!
    pub_dir = tmp_path / "dist-public"
    res_pub = sp.build_scalar_portal_bundle(
        catalog,
        lineage,
        blobs,
        policy,
        audience="public",
        oidc_host_configured=False,
        write_dir=pub_dir,
    )
    assert res_pub.ok is True, f"unexpected public build violations: {res_pub.violations}"
    pub_cat = json.loads(res_pub.files["catalog.json"].decode("utf-8"))
    assert len(pub_cat["services"]) == 1
    assert pub_cat["services"][0]["serviceId"] == "consent-service"
    assert [c["id"] for c in pub_cat["services"][0]["contracts"]] == ["consent-public-api"]
    assert all("payments-internal-mcp" not in k for k in res_pub.files)
    assert all("consent-partner-events" not in k for k in res_pub.files)

    smoke_pub = sp.verify_portal_smoke_and_isolation(pub_dir, audience="public")
    assert smoke_pub.ok is True, f"public smoke errors: {smoke_pub.violations}"

    # 3. AC(4): Byte-identical deterministic build across reversed service input order!
    rev_catalog = {**catalog, "services": list(reversed(catalog["services"]))}
    res_int_2 = sp.build_scalar_portal_bundle(
        rev_catalog, lineage, blobs, policy, audience="internal", oidc_host_configured=True
    )
    res_pub_2 = sp.build_scalar_portal_bundle(
        rev_catalog, lineage, blobs, policy, audience="public", oidc_host_configured=False
    )
    assert res_int_2.files == res_int.files
    assert res_pub_2.files == res_pub.files


def test_negative_fail_closed_public_leak_broken_link_missing_oidc_unapproved_publish_ci_and_markdown(tmp_path):
    from orchestrator import config, asp_scalar_portal as sp

    policy = sp.AspScalarPortalPolicy.from_env(config.asp_scalar_portal_env({}))
    disabled_policy = sp.AspScalarPortalPolicy.from_env(
        config.asp_scalar_portal_env({"CHIEF_ASP_PORTAL_ENABLED": "false"})
    )
    catalog, lineage, blobs = _pilot_catalog_and_blobs()

    # Disabled policy fails closed without writing files.
    no_out = tmp_path / "never"
    r_dis = sp.build_scalar_portal_bundle(
        catalog, lineage, blobs, disabled_policy, audience="public", write_dir=no_out
    )
    assert not r_dis.ok and r_dis.violations == ("ASP_PORTAL_DISABLED_FAIL_CLOSED",)
    assert not no_out.exists()

    # Unknown audience, missing OIDC host for internal bundle, live publish before owner approval, missing blob:
    assert "ASP_PORTAL_INVALID_AUDIENCE:partner" in sp.build_scalar_portal_bundle(
        catalog, lineage, blobs, policy, audience="partner"
    ).violations
    assert "ASP_PORTAL_INTERNAL_OIDC_HOST_REQUIRED" in sp.build_scalar_portal_bundle(
        catalog, lineage, blobs, policy, audience="internal", oidc_host_configured=False
    ).violations
    assert "ASP_OWNER_PUSH_APPROVAL_PENDING" in sp.build_scalar_portal_bundle(
        catalog, lineage, blobs, policy, audience="public", trigger_live_publish=True
    ).violations
    assert any(
        "ASP_PORTAL_MISSING_CONTRACT_BLOB" in v
        for v in sp.build_scalar_portal_bundle(catalog, lineage, {}, policy, audience="public").violations
    )

    # Smoke & isolation detector catches leaked internal spec in public bundle, broken HTML href, and leaked GitHub token!
    pub_dir = tmp_path / "tampered-public"
    sp.build_scalar_portal_bundle(catalog, lineage, blobs, policy, audience="public", write_dir=pub_dir)
    # Tamper catalog.json with an internal exposure contract + inject broken href + inject ghp_ token!
    cat_p = pub_dir / "catalog.json"
    cat_obj = json.loads(cat_p.read_text(encoding="utf-8"))
    cat_obj["services"][0]["contracts"].append({"id": "leaked-internal", "exposure": "internal"})
    cat_p.write_text(json.dumps(cat_obj), encoding="utf-8")
    idx_p = pub_dir / "index.html"
    fake_tok = "ghp_" + "a" * 36
    idx_p.write_text(
        idx_p.read_text(encoding="utf-8")
        + f'<a href="does/not/exist.html">broken</a><!-- {fake_tok} -->',
        encoding="utf-8",
    )
    smoke_bad = sp.verify_portal_smoke_and_isolation(pub_dir, audience="public")
    assert not smoke_bad.ok
    assert any("ASP_PORTAL_PUBLIC_LEAK_NON_PUBLIC_EXPOSURE" in v for v in smoke_bad.violations)
    assert any("ASP_PORTAL_BROKEN_LINK_OR_ASSET" in v for v in smoke_bad.violations)
    assert any("ASP_PORTAL_FORBIDDEN_RUNTIME_SECRET_OR_DB" in v for v in smoke_bad.violations)

    # SHA-pinned CI workflow with SBOM, gitleaks, Trivy, pinned Scalar version, zero runtime DB/token!
    wf_yaml = sp.render_scalar_portal_ci_workflow_yaml(policy)
    wf_doc = yaml.safe_load(wf_yaml)
    assert wf_doc["permissions"] == {"contents": "read"}
    for required_tok in ("gitleaks", "trivy", "cyclonedx", "1.28.12", "OIDC"):
        assert required_tok.lower() in wf_yaml.lower()

    # Canonical PLT-77 dossier completeness & strict anonymity.
    assert DOC_PATH.is_file(), f"missing canonical PLT-77 dossier: {DOC_PATH}"
    doc_text = DOC_PATH.read_text(encoding="utf-8")
    assert sp.validate_asp_portal_markdown(doc_text) == []
    assert sp.validate_asp_portal_markdown("# Incomplete\n") != []
    assert any(
        "anonymity" in err
        for err in sp.validate_asp_portal_markdown(doc_text + "\nEmail: leak@gmail.com\n")
    )
