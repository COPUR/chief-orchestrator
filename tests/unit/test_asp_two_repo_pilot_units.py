"""Red-first TDD unit & acceptance tests for PLT-76:
[EL-2.7] Api-Souq-Plus pilot on 2 repos (EV_PnC_Consent_contracts + 1 runtime API service).

Trace: PLT-76 / UC-PLT-BACKLOG / PLT-FS-BACKLOG / PLT-F-76 / UC-PLT-44 / PLT-FS-10 / PLT-F58
Gherkin: features/backlog/plt_76.feature
"""

from __future__ import annotations

import pathlib
import pytest

ROOT = pathlib.Path(__file__).resolve().parents[2]
FEATURE_PATH = ROOT / "features" / "backlog" / "plt_76.feature"
DOC_PATH = ROOT / "docs" / "adoption" / "plt-76-asp-two-repo-pilot.md"


def _compliant_pilot_evidences():
    from orchestrator import asp_two_repo_pilot as pilot

    gate_sha = "c" * 40
    sha_con = "1" * 40
    sha_pay = "2" * 40
    return (
        pilot.PilotRepoEvidence(
            repository="COPUR/EV_PnC_Consent_contracts",
            role="contracts",
            service_id="consent-service",
            manifest_valid=True,
            shared_gate_uses=f"COPUR/EV_PNC_infra-modules/.github/workflows/ci-api-contract-gate.yml@{gate_sha}",
            breaking_change_blocked=True,
            additive_change_passed=True,
            source_spec_format="swagger-2.0",
            stored_spec_format="openapi-3.1.0",
            commit_sha=sha_con,
            registry_pr_ref="COPUR/Api-Souq-Plus#pilot-1",
            catalog_entry_valid=True,
            kong_route_derived=False,
            kong_route_human_held=True,
            runtime_endpoints=(),
            documented_endpoints=(),
            repush_idempotent_noop=True,
            readme_pov_and_sections_valid=True,
            release_tag_badge_idempotent=True,
            producer_has_pat_secret=False,
            sync_duration_seconds=42.5,
            false_positives=0,
            total_gate_checks=12,
        ),
        pilot.PilotRepoEvidence(
            repository="COPUR/EV_PNC_payments",
            role="runtime-api",
            service_id="payments-service",
            manifest_valid=True,
            shared_gate_uses=f"COPUR/EV_PNC_infra-modules/.github/workflows/ci-api-contract-gate.yml@{gate_sha}",
            breaking_change_blocked=True,
            additive_change_passed=True,
            source_spec_format="openapi-3.0.3",
            stored_spec_format="openapi-3.1.0",
            commit_sha=sha_pay,
            registry_pr_ref="COPUR/Api-Souq-Plus#pilot-2",
            catalog_entry_valid=True,
            kong_route_derived=True,
            kong_route_human_held=True,
            runtime_endpoints=(
                "HTTP POST /partner/v1/payments/authorize",
                "HTTP GET /partner/v1/payments/{id}",
                "MCP tool:get_payment_status",
            ),
            documented_endpoints=(
                "HTTP POST /partner/v1/payments/authorize",
                "HTTP GET /partner/v1/payments/{id}",
                "MCP tool:get_payment_status",
            ),
            repush_idempotent_noop=True,
            readme_pov_and_sections_valid=True,
            release_tag_badge_idempotent=True,
            producer_has_pat_secret=False,
            sync_duration_seconds=58.0,
            false_positives=0,
            total_gate_checks=18,
        ),
    )


def test_plt_76_gherkin_feature_parses_without_boilerplate():
    from gherkin.parser import Parser

    assert FEATURE_PATH.is_file(), "features/backlog/plt_76.feature missing"
    raw = FEATURE_PATH.read_text(encoding="utf-8")
    doc = Parser().parse(raw)
    feat = doc["feature"]
    tags = {t["name"] for t in feat["tags"]}
    assert {
        "@PLT-76",
        "@EL-2.7",
        "@UC-PLT-BACKLOG",
        "@PLT-FS-BACKLOG",
        "@PLT-F-76",
        "@UC-PLT-44",
        "@PLT-FS-10",
        "@PLT-F58",
    } <= tags
    scenarios = [c["scenario"]["name"] for c in feat["children"] if "scenario" in c]
    assert len(scenarios) >= 4
    assert "is implemented as described" not in raw
    assert "handles that input" not in raw


def test_single_loader_asp_two_repo_pilot_env_defaults_overrides_and_fail_closed():
    from orchestrator import config

    defaults = config.asp_two_repo_pilot_env({})
    assert defaults["enabled"] is True
    assert defaults["card_id"] == "PLT-76"
    assert defaults["registry_repo"] == "COPUR/Api-Souq-Plus"
    assert defaults["owner_push_approved"] is False
    assert defaults["pilot_repos"] == ("COPUR/EV_PnC_Consent_contracts", "COPUR/EV_PNC_payments")
    assert defaults["max_sync_sla_seconds"] == 300
    assert defaults["max_false_positive_rate_pct"] == 5.0
    assert (
        defaults["workflow_id_pattern"]
        == "/plt/asp-registry-platform/api-souq-plus-registry/mvp-1/two-repo-asp-pilot/v01/verify-asp-pilot"
    )

    over = config.asp_two_repo_pilot_env(
        {
            "CHIEF_ASP_PILOT_ENABLED": "false",
            "CHIEF_ASP_REPO_PUSH_APPROVED": "true",
            "CHIEF_ASP_PILOT_REPOS": "COPUR/EV_PnC_Consent_contracts,COPUR/EV_PNC_hub-gateway",
            "CHIEF_ASP_PILOT_MAX_FP_RATE_PCT": "2.5",
            "CHIEF_ASP_PILOT_MAX_SYNC_S": "240",
        }
    )
    assert over["enabled"] is False
    assert over["owner_push_approved"] is True
    assert over["pilot_repos"] == ("COPUR/EV_PnC_Consent_contracts", "COPUR/EV_PNC_hub-gateway")
    assert over["max_false_positive_rate_pct"] == 2.5
    assert over["max_sync_sla_seconds"] == 240

    for bad_env in (
        {"CHIEF_ASP_PILOT_ENABLED": "maybe"},
        {"CHIEF_ASP_REPO_PUSH_APPROVED": "maybe"},
        {"CHIEF_ASP_PILOT_REPOS": "COPUR/EV_PnC_Consent_contracts"},
        {"CHIEF_ASP_PILOT_REPOS": "COPUR/A,COPUR/B,COPUR/C"},
        {"CHIEF_ASP_PILOT_REPOS": "COPUR/EV_PNC_payments,COPUR/EV_PNC_hub-gateway"},
        {"CHIEF_ASP_PILOT_MAX_FP_RATE_PCT": "-1"},
        {"CHIEF_ASP_PILOT_MAX_FP_RATE_PCT": "nan"},
        {"CHIEF_ASP_PILOT_MAX_SYNC_S": "0"},
        {"CHIEF_ASP_PILOT_MAX_SYNC_S": "abc"},
        {"CHIEF_ASP_PILOT_WORKFLOW_ID": "/too/short"},
    ):
        with pytest.raises(config.ConfigError):
            config.asp_two_repo_pilot_env(bad_env)


def test_two_repo_pilot_happy_end_to_end_route_parity_report_and_idempotency():
    from orchestrator import config, asp_two_repo_pilot as pilot

    policy = pilot.AspTwoRepoPilotPolicy.from_env(config.asp_two_repo_pilot_env({}))
    evidences = _compliant_pilot_evidences()

    # Route parity helper directly verifies 0 undocumented endpoints.
    rp = pilot.verify_route_parity(
        evidences[1].runtime_endpoints,
        evidences[1].documented_endpoints,
    )
    assert rp.passed is True and rp.undocumented_endpoints == ()

    rep1 = pilot.verify_two_repo_pilot(evidences, policy)
    rep2 = pilot.verify_two_repo_pilot(tuple(reversed(evidences)), policy)
    assert rep1.passed is True, f"unexpected violations: {rep1.violations}"
    assert rep1.undocumented_endpoint_count == 0
    assert rep1.false_positive_rate_pct == 0.0
    assert rep1.max_sync_duration_seconds == 58.0
    assert rep1.has_swagger_20_conversion is True
    assert rep1.has_openapi_3x_import is True
    assert "EV_PnC_Consent_contracts" in rep1.markdown_report
    assert "EV_PNC_payments" in rep1.markdown_report
    assert "swagger-2.0 -> openapi-3.1.0" in rep1.markdown_report
    assert "openapi-3.0.3 -> openapi-3.1.0" in rep1.markdown_report

    # Idempotency across re-run / reversed input order.
    assert rep1.markdown_report == rep2.markdown_report
    assert rep1.false_positive_rate_pct == rep2.false_positive_rate_pct


def test_negative_bulk_rollout_unpinned_gate_undocumented_endpoint_breaking_miss_readme_drift_and_markdown():
    from orchestrator import config, asp_two_repo_pilot as pilot

    policy = pilot.AspTwoRepoPilotPolicy.from_env(config.asp_two_repo_pilot_env({}))
    disabled_policy = pilot.AspTwoRepoPilotPolicy.from_env(
        config.asp_two_repo_pilot_env({"CHIEF_ASP_PILOT_ENABLED": "false"})
    )
    ev1, ev2 = _compliant_pilot_evidences()

    # Disabled policy fails closed.
    assert pilot.verify_two_repo_pilot((ev1, ev2), disabled_policy).violations == (
        "ASP_PILOT_DISABLED_FAIL_CLOSED",
    )

    # Live push before owner approval fails closed.
    r_live = pilot.verify_two_repo_pilot((ev1, ev2), policy, trigger_live_push=True)
    assert not r_live.passed and "ASP_OWNER_PUSH_APPROVAL_PENDING" in r_live.violations

    # Bulk rollout attempt (3rd repo outside 2-repo pilot) fails closed!
    ev3 = pilot.PilotRepoEvidence(**{**ev2.__dict__, "repository": "COPUR/EV_PNC_invoicing"})
    r_bulk = pilot.verify_two_repo_pilot((ev1, ev2, ev3), policy)
    assert not r_bulk.passed and any("ASP_PILOT_BULK_ROLLOUT_FORBIDDEN" in v for v in r_bulk.violations)

    # Violations across all 7 ACs: unpinned gate SHA, breaking not blocked, additive failed, missing Swagger 2.0,
    # undocumented runtime HTTP/MCP endpoint, missing Kong route, non-idempotent re-push, README drift, PAT secret,
    # SLA exceeded, and false-positive rate above threshold!
    bad1 = pilot.PilotRepoEvidence(
        **{
            **ev1.__dict__,
            "manifest_valid": False,
            "shared_gate_uses": "COPUR/EV_PNC_infra-modules/.github/workflows/ci-api-contract-gate.yml@v1",
            "breaking_change_blocked": False,
            "additive_change_passed": False,
            "source_spec_format": "openapi-3.0.3",
            "stored_spec_format": "openapi-3.0.3",
            "repush_idempotent_noop": False,
            "readme_pov_and_sections_valid": False,
            "release_tag_badge_idempotent": False,
            "producer_has_pat_secret": True,
            "sync_duration_seconds": 450.0,
            "false_positives": 4,
            "total_gate_checks": 10,
        }
    )
    bad2 = pilot.PilotRepoEvidence(
        **{
            **ev2.__dict__,
            "catalog_entry_valid": False,
            "kong_route_derived": False,
            "kong_route_human_held": False,
            "runtime_endpoints": (
                "HTTP POST /partner/v1/payments/authorize",
                "HTTP DELETE /partner/v1/payments/shadow-undocumented",
                "MCP tool:undocumented_admin_tool",
            ),
            "documented_endpoints": ("HTTP POST /partner/v1/payments/authorize",),
        }
    )
    r_bad = pilot.verify_two_repo_pilot((bad1, bad2), policy)
    assert not r_bad.passed
    assert r_bad.undocumented_endpoint_count == 2
    for expected in (
        "ASP_PILOT_INVALID_MANIFEST",
        "ASP_PILOT_GATE_NOT_SHA_PINNED",
        "ASP_PILOT_BREAKING_GATE_FAILED",
        "ASP_PILOT_ADDITIVE_GATE_FAILED",
        "ASP_PILOT_SPEC_NOT_OPENAPI_31",
        "ASP_PILOT_MISSING_SWAGGER_20_CONVERSION",
        "ASP_PILOT_UNDOCUMENTED_ENDPOINTS",
        "ASP_PILOT_RUNTIME_KONG_ROUTE_REQUIRED",
        "ASP_PILOT_KONG_HUMAN_HOLD_REQUIRED",
        "ASP_PILOT_REPUSH_NOT_IDEMPOTENT",
        "ASP_PILOT_README_DRIFT_DETECTED",
        "ASP_PILOT_RELEASE_TAG_BADGE_NOT_IDEMPOTENT",
        "ASP_PILOT_PRODUCER_PAT_FORBIDDEN",
        "ASP_PILOT_SYNC_SLA_EXCEEDED",
        "ASP_PILOT_FALSE_POSITIVE_RATE_EXCEEDED",
    ):
        assert any(expected in v for v in r_bad.violations), f"missing {expected} in {r_bad.violations}"

    # Canonical PLT-76 dossier completeness & strict anonymity.
    assert DOC_PATH.is_file(), f"missing canonical PLT-76 dossier: {DOC_PATH}"
    doc_text = DOC_PATH.read_text(encoding="utf-8")
    assert pilot.validate_asp_pilot_markdown(doc_text) == []
    assert pilot.validate_asp_pilot_markdown("# Incomplete\n") != []
    assert any(
        "anonymity" in err
        for err in pilot.validate_asp_pilot_markdown(doc_text + "\nEmail: leak@gmail.com\n")
    )
