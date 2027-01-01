"""Red-first TDD unit & acceptance tests for PLT-75:
[EL-2.6] Api-Souq-Plus producer-to-registry sync on merge (dispatch model,
per-service PRs, scoped GitHub App, no cross-repo PAT).

Trace: PLT-75 / UC-PLT-BACKLOG / PLT-FS-BACKLOG / PLT-F-75 / UC-PLT-46 / PLT-FS-10 / PLT-F57
Gherkin: features/backlog/plt_75.feature
"""

from __future__ import annotations

import json
import pathlib
import pytest
import yaml

ROOT = pathlib.Path(__file__).resolve().parents[2]
FEATURE_PATH = ROOT / "features" / "backlog" / "plt_75.feature"
DOC_PATH = ROOT / "docs" / "adoption" / "plt-75-asp-producer-to-registry-sync.md"


def _swagger_20_spec(version: str = "1.0.0") -> dict:
    return {
        "swagger": "2.0",
        "info": {"title": "Consent Contracts API", "version": version},
        "host": "consent.ev-pnc.internal",
        "basePath": "/api/v1",
        "schemes": ["https"],
        "consumes": ["application/json"],
        "produces": ["application/json"],
        "definitions": {
            "ConsentRecord": {
                "type": "object",
                "properties": {"id": {"type": "string"}},
            }
        },
        "paths": {
            "/consents/{id}": {
                "get": {
                    "operationId": "getConsent",
                    "parameters": [{"name": "id", "in": "path", "required": True, "type": "string"}],
                    "responses": {
                        "200": {
                            "description": "ok",
                            "schema": {"$ref": "#/definitions/ConsentRecord"},
                        }
                    },
                },
                "post": {
                    "operationId": "updateConsent",
                    "parameters": [
                        {
                            "name": "body",
                            "in": "body",
                            "required": True,
                            "schema": {"$ref": "#/definitions/ConsentRecord"},
                        }
                    ],
                    "responses": {"200": {"description": "updated"}},
                },
            }
        },
    }


def _openapi_30_spec(version: str = "1.4.0") -> dict:
    return {
        "openapi": "3.0.3",
        "info": {"title": "Payments Service API", "version": version},
        "servers": [{"url": "https://payments.ev-pnc.internal"}],
        "paths": {
            "/payments": {
                "post": {
                    "operationId": "createPayment",
                    "responses": {"201": {"description": "created"}},
                }
            }
        },
        "components": {
            "schemas": {
                "Amount": {"type": "number", "nullable": True},
            }
        },
    }


def test_plt_75_gherkin_feature_parses_without_boilerplate():
    from gherkin.parser import Parser

    assert FEATURE_PATH.is_file(), "features/backlog/plt_75.feature missing"
    raw = FEATURE_PATH.read_text(encoding="utf-8")
    doc = Parser().parse(raw)
    feat = doc["feature"]
    tags = {t["name"] for t in feat["tags"]}
    assert {
        "@PLT-75",
        "@EL-2.6",
        "@UC-PLT-BACKLOG",
        "@PLT-FS-BACKLOG",
        "@PLT-F-75",
        "@UC-PLT-46",
        "@PLT-FS-10",
        "@PLT-F57",
    } <= tags
    scenarios = [c["scenario"]["name"] for c in feat["children"] if "scenario" in c]
    assert len(scenarios) >= 4
    assert "is implemented as described" not in raw
    assert "handles that input" not in raw


def test_single_loader_asp_producer_sync_env_defaults_overrides_and_fail_closed():
    from orchestrator import config

    defaults = config.asp_producer_sync_env({})
    assert defaults["enabled"] is True
    assert defaults["card_id"] == "PLT-75"
    assert defaults["registry_repo"] == "COPUR/Api-Souq-Plus"
    assert defaults["owner_push_approved"] is False
    assert defaults["sync_bot_login"] == "asp-registry-sync[bot]"
    assert defaults["max_sync_sla_seconds"] == 300
    assert (
        defaults["workflow_id_pattern"]
        == "/plt/asp-catalog-ingestion/api-souq-plus-registry/mvp-1/producer-merge-sync-pr/v01/sync-producer-on-merge"
    )

    over = config.asp_producer_sync_env(
        {
            "CHIEF_ASP_SYNC_ENABLED": "false",
            "CHIEF_ASP_REPO_PUSH_APPROVED": "true",
            "CHIEF_ASP_SYNC_SLA_SECONDS": "180",
        }
    )
    assert over["enabled"] is False
    assert over["owner_push_approved"] is True
    assert over["max_sync_sla_seconds"] == 180

    for bad_env in (
        {"CHIEF_ASP_SYNC_ENABLED": "maybe"},
        {"CHIEF_ASP_REPO_PUSH_APPROVED": "maybe"},
        {"CHIEF_ASP_SYNC_SLA_SECONDS": "0"},
        {"CHIEF_ASP_SYNC_SLA_SECONDS": "600"},
        {"CHIEF_ASP_SYNC_SLA_SECONDS": "abc"},
        {"CHIEF_ASP_SYNC_BOT_LOGIN": "   "},
        {"CHIEF_ASP_SYNC_WORKFLOW_ID": "/bad/short"},
    ):
        with pytest.raises(config.ConfigError):
            config.asp_producer_sync_env(bad_env)


def test_producer_sync_swagger20_openapi30_to_31_version_history_latest_release_tag_readme_and_concurrency():
    from orchestrator import config, asp_producer_sync as ps

    policy = ps.AspProducerSyncPolicy.from_env(config.asp_producer_sync_env({}))

    sha1 = "1" * 40
    sha2 = "2" * 40
    sha3_rc = "3" * 40
    sha_pay = "a" * 40

    # 1. Detect Swagger/OpenAPI files from conventional repo paths & generated build artifacts.
    repo_tree = [
        "README.md",
        "api-manifest.yaml",
        "contracts/openapi/consent.swagger.json",
        "build/openapi/generated-consent-admin.yaml",
        "src/main/java/App.java",
    ]
    detected = ps.detect_openapi_contract_paths(repo_tree)
    assert detected == (
        "build/openapi/generated-consent-admin.yaml",
        "contracts/openapi/consent.swagger.json",
    )

    # 2. First push to main (Swagger 2.0 v1.0.0 -> normalized to OpenAPI 3.1.0!).
    ev1 = ps.ProducerSyncEvent(
        producer_repo="COPUR/EV_PnC_Consent_contracts",
        service_id="consent-service",
        product="Consent",
        git_ref="refs/heads/main",
        commit_sha=sha1,
        contract_id="consent-rest-api",
        exposure="partner",
        raw_spec=_swagger_20_spec("1.0.0"),
        breaking_changelog=(),
        producer_has_pat_secret=False,
        trigger_live_push=False,
    )
    r1 = ps.apply_producer_sync_event(None, ev1, policy)
    assert r1.ok is True and r1.noop is False
    assert r1.pr_plan["head_branch"] == "asp-sync/COPUR/EV_PnC_Consent_contracts"
    assert r1.pr_plan["touched_prefix"] == "sources/COPUR/EV_PnC_Consent_contracts/"
    assert r1.pr_plan["explicit_downstream_cd_dispatch"] is True
    norm1 = json.loads(next(iter(r1.blob_bytes.values())).decode("utf-8"))
    assert norm1["openapi"] == "3.1.0"
    assert "swagger" not in norm1
    assert norm1["servers"] == [{"url": "https://consent.ev-pnc.internal/api/v1"}]
    assert "#/components/schemas/ConsentRecord" in json.dumps(norm1)

    # 3. Second push to main (v2.0.0 with oasdiff breaking changelog): preserves v1.0.0, retargets latest -> 2.0.0!
    ev2 = ps.ProducerSyncEvent(
        producer_repo="COPUR/EV_PnC_Consent_contracts",
        service_id="consent-service",
        product="Consent",
        git_ref="refs/heads/main",
        commit_sha=sha2,
        contract_id="consent-rest-api",
        exposure="partner",
        raw_spec=_swagger_20_spec("2.0.0"),
        breaking_changelog=(
            {"tool": "oasdiff", "ruleId": "response-property-removed", "severity": "ERR", "summary": "removed legacyCode"},
        ),
        producer_has_pat_secret=False,
        trigger_live_push=False,
    )
    r2 = ps.apply_producer_sync_event(r1.shard_state, ev2, policy)
    assert r2.ok is True and r2.noop is False
    vers_after_2 = [v["version"] for v in r2.shard_state["contracts"][0]["versions"]]
    assert vers_after_2 == ["1.0.0", "2.0.0"]
    assert r2.shard_state["contracts"][0]["latestVersion"] == "2.0.0"

    # 4. AC(4), AC(5), AC(6), AC(7): Re-importing exact same SHA2 via duplicate main event OR release tag `refs/tags/v2.0.0`
    # is idempotent — produces no spurious diff on contract history and does not move `latest`!
    r2_dup = ps.apply_producer_sync_event(r2.shard_state, ev2, policy)
    assert r2_dup.ok is True and r2_dup.noop is True
    assert r2_dup.shard_json_bytes == r2.shard_json_bytes

    ev_tag = ps.ProducerSyncEvent(
        producer_repo="COPUR/EV_PnC_Consent_contracts",
        service_id="consent-service",
        product="Consent",
        git_ref="refs/tags/v2.0.0",
        commit_sha=sha2,
        contract_id="consent-rest-api",
        exposure="partner",
        raw_spec=_swagger_20_spec("2.0.0"),
        breaking_changelog=ev2.breaking_changelog,
        producer_has_pat_secret=False,
        trigger_live_push=False,
    )
    r_tag = ps.apply_producer_sync_event(r2.shard_state, ev_tag, policy)
    assert r_tag.ok is True
    assert r_tag.shard_state["contracts"][0]["latestVersion"] == "2.0.0"
    assert r_tag.shard_state["lastReleaseTag"] == "v2.0.0"
    # Re-running the release tag again is strictly noop!
    r_tag_dup = ps.apply_producer_sync_event(r_tag.shard_state, ev_tag, policy)
    assert r_tag_dup.ok is True and r_tag_dup.noop is True
    assert r_tag_dup.shard_json_bytes == r_tag.shard_json_bytes

    # Pre-release tag v2.1.0-rc.1 is recorded as queryable version but NEVER moves `latest` away from 2.0.0!
    ev_rc = ps.ProducerSyncEvent(
        producer_repo="COPUR/EV_PnC_Consent_contracts",
        service_id="consent-service",
        product="Consent",
        git_ref="refs/tags/v2.1.0-rc.1",
        commit_sha=sha3_rc,
        contract_id="consent-rest-api",
        exposure="partner",
        raw_spec=_swagger_20_spec("2.1.0-rc.1"),
        breaking_changelog=(),
        producer_has_pat_secret=False,
        trigger_live_push=False,
    )
    r_rc = ps.apply_producer_sync_event(r_tag.shard_state, ev_rc, policy)
    assert r_rc.ok is True
    assert r_rc.shard_state["contracts"][0]["latestVersion"] == "2.0.0"

    # 5. Concurrent merge from a second producer (OpenAPI 3.0.3 -> 3.1.0 with nullable converted to type array)
    # touches disjoint shard path & PR branch -> zero conflict!
    ev_pay = ps.ProducerSyncEvent(
        producer_repo="COPUR/EV_PNC_payments",
        service_id="payments-service",
        product="Payments",
        git_ref="refs/heads/main",
        commit_sha=sha_pay,
        contract_id="payments-api",
        exposure="internal",
        raw_spec=_openapi_30_spec("1.4.0"),
        breaking_changelog=(),
        producer_has_pat_secret=False,
        trigger_live_push=False,
    )
    r_pay = ps.apply_producer_sync_event(None, ev_pay, policy)
    assert r_pay.ok is True
    assert r_pay.pr_plan["head_branch"] != r1.pr_plan["head_branch"]
    assert r_pay.pr_plan["touched_prefix"] != r1.pr_plan["touched_prefix"]
    pay_norm = json.loads(next(iter(r_pay.blob_bytes.values())).decode("utf-8"))
    assert pay_norm["openapi"] == "3.1.0"
    assert pay_norm["components"]["schemas"]["Amount"]["type"] == ["number", "null"]
    assert "nullable" not in pay_norm["components"]["schemas"]["Amount"]

    # 6. README PoV + Exposed Swagger/OpenAPI + ASP Badge & last-registered version/SHA sync & drift validation!
    readme_md = ps.render_producer_readme_sections(
        pov_markdown="## 1. Point of View & Product Value\nGoverned EV PnC Consent Contracts.\n",
        shard_state=r_tag.shard_state,
    )
    assert "ASP-2.0.0" in readme_md and sha2[:12] in readme_md
    assert ps.validate_producer_readme_sync(readme_md, r_tag.shard_state) == []
    assert ps.validate_producer_readme_sync("# Missing PoV and tables\n", r_tag.shard_state) != []


def test_negative_fail_closed_on_pat_secrets_pull_request_target_unapproved_push_bad_refs_and_workflows():
    from orchestrator import config, asp_producer_sync as ps

    policy = ps.AspProducerSyncPolicy.from_env(config.asp_producer_sync_env({}))
    disabled_policy = ps.AspProducerSyncPolicy.from_env(
        config.asp_producer_sync_env({"CHIEF_ASP_SYNC_ENABLED": "false"})
    )

    good_sha = "b" * 40
    base_ev = ps.ProducerSyncEvent(
        producer_repo="COPUR/EV_PnC_Consent_contracts",
        service_id="consent-service",
        product="Consent",
        git_ref="refs/heads/main",
        commit_sha=good_sha,
        contract_id="consent-rest-api",
        exposure="partner",
        raw_spec=_openapi_30_spec("1.0.0"),
        breaking_changelog=(),
        producer_has_pat_secret=False,
        trigger_live_push=False,
    )

    # Disabled policy fails closed.
    assert ps.apply_producer_sync_event(None, base_ev, disabled_policy).violations == (
        "ASP_PRODUCER_SYNC_DISABLED_FAIL_CLOSED",
    )

    # Live push before owner approval fails closed!
    live_ev = ps.ProducerSyncEvent(**{**base_ev.__dict__, "trigger_live_push": True})
    r_live = ps.apply_producer_sync_event(None, live_ev, policy)
    assert not r_live.ok and "ASP_OWNER_PUSH_APPROVAL_PENDING" in r_live.violations

    # Producer carrying a write PAT secret, non-main/non-tag ref, bad SHA, or non-OpenAPI spec fails closed!
    bad_ev = ps.ProducerSyncEvent(
        producer_repo="COPUR/EV_PnC_Consent_contracts",
        service_id="consent-service",
        product="Consent",
        git_ref="refs/heads/feature/unmerged",
        commit_sha="not-a-40-hex-sha",
        contract_id="consent-rest-api",
        exposure="partner",
        raw_spec={"notOpenapi": True},
        breaking_changelog=(),
        producer_has_pat_secret=True,
        trigger_live_push=False,
    )
    r_bad = ps.apply_producer_sync_event(None, bad_ev, policy)
    assert not r_bad.ok
    for code in (
        "ASP_PRODUCER_PAT_SECRET_FORBIDDEN",
        "ASP_UNSUPPORTED_GIT_REF",
        "ASP_INVALID_COMMIT_SHA",
        "ASP_UNSUPPORTED_OPENAPI_SPEC",
    ):
        assert any(code in v for v in r_bad.violations), f"expected {code} in {r_bad.violations}"

    # Workflow templates: SHA-pinned, zero PATs, zero pull_request_target, explicit downstream CD dispatch!
    prod_wf = ps.render_producer_notify_workflow_yaml()
    reg_wf = ps.render_registry_receiver_workflow_yaml(policy)
    assert ps.validate_sync_workflow_security(prod_wf, role="producer") == []
    assert ps.validate_sync_workflow_security(reg_wf, role="registry") == []

    # Verify pull_request_target, PAT references, write permissions in producer, or unpinned actions fail closed!
    bad_prod_wf = yaml.safe_dump(
        {
            "name": "bad-producer",
            "on": {"pull_request_target": {}},
            "permissions": {"contents": "write"},
            "jobs": {
                "sync": {
                    "runs-on": ["self-hosted"],
                    "steps": [
                        {"uses": "actions/checkout@v4"},
                        {"run": "echo ${{ secrets.CROSS_REPO_PAT }}"},
                    ],
                }
            },
        }
    )
    wf_errs = ps.validate_sync_workflow_security(bad_prod_wf, role="producer")
    assert any("PULL_REQUEST_TARGET_FORBIDDEN" in e for e in wf_errs)
    assert any("PRODUCER_WRITE_PERMISSION_FORBIDDEN" in e for e in wf_errs)
    assert any("UNPINNED_ACTION_FORBIDDEN" in e for e in wf_errs)
    assert any("PAT_SECRET_FORBIDDEN" in e for e in wf_errs)
    assert ps.validate_sync_workflow_security(":::bad-yaml:::[", role="producer") != []

    # Canonical PLT-75 dossier completeness & strict anonymity check.
    assert DOC_PATH.is_file(), f"missing canonical PLT-75 dossier: {DOC_PATH}"
    doc_text = DOC_PATH.read_text(encoding="utf-8")
    assert ps.validate_asp_producer_sync_markdown(doc_text) == []
    assert ps.validate_asp_producer_sync_markdown("# Incomplete\n") != []
    assert any(
        "anonymity" in err
        for err in ps.validate_asp_producer_sync_markdown(doc_text + "\nEmail: leak@gmail.com\n")
    )
