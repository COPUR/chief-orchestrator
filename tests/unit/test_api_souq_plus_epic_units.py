"""Red-first TDD unit & acceptance tests for PLT-69:
[EL-2 EPIC] Api-Souq-Plus: governed API / event / MCP registry with CI contract gate,
Kong derivation and static Scalar portal.

Trace: PLT-69 / UC-PLT-BACKLOG / PLT-FS-BACKLOG / PLT-F-69 / UC-PLT-44 / PLT-FS-10 / PLT-F52
Gherkin: features/backlog/plt_69.feature
"""

from __future__ import annotations

import pathlib
import pytest

ROOT = pathlib.Path(__file__).resolve().parents[2]
FEATURE_PATH = ROOT / "features" / "backlog" / "plt_69.feature"
DOC_PATH = ROOT / "docs" / "adoption" / "plt-69-api-souq-plus-governed-registry-epic.md"


def test_plt_69_gherkin_feature_parses_without_boilerplate():
    from gherkin.parser import Parser

    assert FEATURE_PATH.is_file(), "features/backlog/plt_69.feature missing"
    raw = FEATURE_PATH.read_text(encoding="utf-8")
    doc = Parser().parse(raw)
    feat = doc["feature"]
    tags = {t["name"] for t in feat["tags"]}
    assert {
        "@PLT-69",
        "@EL-2",
        "@UC-PLT-BACKLOG",
        "@PLT-FS-BACKLOG",
        "@PLT-F-69",
        "@UC-PLT-44",
        "@PLT-FS-10",
        "@PLT-F52",
    } <= tags
    scenarios = [c["scenario"]["name"] for c in feat["children"] if "scenario" in c]
    assert len(scenarios) >= 4
    assert "is implemented as described" not in raw
    assert "handles that input" not in raw


def test_single_loader_api_souq_plus_epic_env_defaults_overrides_and_fail_closed():
    from orchestrator import config

    defaults = config.api_souq_plus_epic_env({})
    assert defaults["enabled"] is True
    assert defaults["card_id"] == "PLT-69"
    assert defaults["registry_repo"] == "COPUR/Api-Souq-Plus"
    assert defaults["registry_visibility"] == "private"
    assert defaults["portal_engine"] == "scalar"
    assert defaults["owner_push_approved"] is False
    assert defaults["max_pilot_repos"] == 2
    assert (
        defaults["workflow_id_pattern"]
        == "/plt/asp-registry-platform/api-souq-plus-registry/mvp-1/governed-registry-epic/v01/orchestrate-asp-registry"
    )

    approved = config.api_souq_plus_epic_env(
        {
            "CHIEF_ASP_EPIC_ENABLED": "true",
            "CHIEF_ASP_OWNER_PUSH_APPROVED": "true",
            "CHIEF_ASP_MAX_PILOT_REPOS": "1",
        }
    )
    assert approved["owner_push_approved"] is True
    assert approved["max_pilot_repos"] == 1

    disabled = config.api_souq_plus_epic_env({"CHIEF_ASP_EPIC_ENABLED": "false"})
    assert disabled["enabled"] is False

    for bad_env in (
        {"CHIEF_ASP_EPIC_ENABLED": "maybe"},
        {"CHIEF_ASP_OWNER_PUSH_APPROVED": "maybe"},
        {"CHIEF_ASP_REGISTRY_VISIBILITY": "public"},
        {"CHIEF_ASP_PORTAL_ENGINE": "backstage"},
        {"CHIEF_ASP_MAX_PILOT_REPOS": "0"},
        {"CHIEF_ASP_MAX_PILOT_REPOS": "81"},
        {"CHIEF_ASP_MAX_PILOT_REPOS": "nan"},
        {"CHIEF_ASP_WORKFLOW_ID": "/too/short"},
    ):
        with pytest.raises(config.ConfigError):
            config.api_souq_plus_epic_env(bad_env)


def test_el2_dependency_dag_per_service_shards_kong_human_hold_and_baseline():
    from orchestrator import config, api_souq_plus_epic as asp

    assert DOC_PATH.is_file(), f"missing canonical PLT-69 blueprint: {DOC_PATH}"
    doc_errors = asp.validate_asp_epic_markdown(DOC_PATH.read_text(encoding="utf-8"))
    assert doc_errors == [], f"PLT-69 markdown errors: {doc_errors}"

    # Verify baseline inventory totals from card description: 12 products / 771 APIs / 329 integrations / 23 MCP.
    assert asp.LEGACY_BASELINE_COUNTS == {
        "products": 12,
        "apis": 771,
        "integrations": 329,
        "mcp_servers": 23,
    }
    assert len(asp.EL2_CHILD_CARDS_DAG) == 11

    # Dependency order: 1 (PLT-70) + 3a (PLT-80) -> 2 (PLT-71), 3 (PLT-72) -> 4,5,6 (PLT-73..75) -> 7 (PLT-76) -> 8,9 (PLT-77,78) -> 10 (PLT-79)
    r0 = asp.evaluate_child_card_readiness("PLT-70", completed_cards=set())
    r0a = asp.evaluate_child_card_readiness("PLT-80", completed_cards=set())
    assert r0["ready"] is True and r0a["ready"] is True

    r_72_blocked = asp.evaluate_child_card_readiness("PLT-72", completed_cards={"PLT-70"})
    assert r_72_blocked["ready"] is False and r_72_blocked["missing_prerequisites"] == ["PLT-80"]

    r_72_ready = asp.evaluate_child_card_readiness("PLT-72", completed_cards={"PLT-70", "PLT-80"})
    assert r_72_ready["ready"] is True

    r_76_ready = asp.evaluate_child_card_readiness(
        "PLT-76", completed_cards={"PLT-70", "PLT-80", "PLT-71", "PLT-72", "PLT-73", "PLT-74", "PLT-75"}
    )
    assert r_76_ready["ready"] is True

    r_79_ready = asp.evaluate_child_card_readiness(
        "PLT-79",
        completed_cards={
            "PLT-70",
            "PLT-80",
            "PLT-71",
            "PLT-72",
            "PLT-73",
            "PLT-74",
            "PLT-75",
            "PLT-76",
            "PLT-77",
            "PLT-78",
        },
    )
    assert r_79_ready["ready"] is True

    # Approved push policy + valid per-service shard proposal + kong/** human hold.
    approved_policy = asp.AspEpicPolicy.from_env(
        config.api_souq_plus_epic_env({"CHIEF_ASP_OWNER_PUSH_APPROVED": "true"})
    )
    prop = asp.ShardSyncProposal(
        producer_repo="COPUR/EV_PnC_Consent_contracts",
        changed_paths=(
            "sources/COPUR/EV_PnC_Consent_contracts/manifest.json",
            "sources/COPUR/EV_PnC_Consent_contracts/consent-api.openapi.yaml",
        ),
        interface_kind="REST",
        exposure="public",
        has_contract_spec=True,
        breaking_diff_tool="oasdiff-v1.41.0",
        consumes_lineage_checked=True,
        auth_mechanism="github_app_scoped",
        kong_route_authenticated=True,
        pilot_repo_count=2,
    )
    verdict = asp.evaluate_shard_sync_proposal(prop, approved_policy)
    assert verdict.allowed is True
    assert verdict.requires_human_review is False
    assert verdict.violations == ()

    # Idempotency check
    assert asp.evaluate_shard_sync_proposal(prop, approved_policy) == verdict

    # Touching kong/** is allowed ONLY with mandatory human review hold (never auto-merged).
    kong_prop = asp.ShardSyncProposal(
        **{
            **prop.__dict__,
            "changed_paths": (
                "sources/COPUR/EV_PnC_Consent_contracts/manifest.json",
                "kong/declarative/consent.yml",
            ),
        }
    )
    v_kong = asp.evaluate_shard_sync_proposal(kong_prop, approved_policy)
    assert v_kong.allowed is True and v_kong.requires_human_review is True


def test_asp_epic_fails_closed_on_unapproved_push_pat_monolith_public_nocontract_and_bulk_rollout():
    from orchestrator import config, api_souq_plus_epic as asp

    default_no_push_policy = asp.AspEpicPolicy.from_env(config.api_souq_plus_epic_env({}))
    approved_policy = asp.AspEpicPolicy.from_env(
        config.api_souq_plus_epic_env({"CHIEF_ASP_OWNER_PUSH_APPROVED": "true"})
    )
    disabled_policy = asp.AspEpicPolicy.from_env(
        config.api_souq_plus_epic_env({"CHIEF_ASP_EPIC_ENABLED": "false"})
    )

    base = dict(
        producer_repo="COPUR/EV_PnC_Consent_contracts",
        changed_paths=("sources/COPUR/EV_PnC_Consent_contracts/manifest.json",),
        interface_kind="REST",
        exposure="public",
        has_contract_spec=True,
        breaking_diff_tool="oasdiff-v1.41.0",
        consumes_lineage_checked=True,
        auth_mechanism="github_app_scoped",
        kong_route_authenticated=True,
        pilot_repo_count=2,
    )

    # Disabled policy fails closed.
    v_dis = asp.evaluate_shard_sync_proposal(asp.ShardSyncProposal(**base), disabled_policy)
    assert not v_dis.allowed and v_dis.violations == ("ASP_EPIC_DISABLED_FAIL_CLOSED",)

    # 1. Owner push gate: NO push to COPUR/Api-Souq-Plus until owner approves.
    v_unapproved = asp.evaluate_shard_sync_proposal(asp.ShardSyncProposal(**base), default_no_push_policy)
    assert not v_unapproved.allowed and "ASP_REGISTRY_PUSH_NOT_YET_OWNER_APPROVED" in v_unapproved.violations

    # 2. Cross-repo write PAT forbidden.
    v_pat = asp.evaluate_shard_sync_proposal(
        asp.ShardSyncProposal(**{**base, "auth_mechanism": "cross_repo_write_pat"}), approved_policy
    )
    assert not v_pat.allowed and "ASP_CROSS_REPO_WRITE_PAT_FORBIDDEN" in v_pat.violations

    # 3. Monolithic PR / cross-shard path contention forbidden.
    v_mono = asp.evaluate_shard_sync_proposal(
        asp.ShardSyncProposal(**{**base, "changed_paths": ("catalog/monolithic-all-repos.json",)}),
        approved_policy,
    )
    assert not v_mono.allowed and "ASP_MONOLITHIC_OR_FOREIGN_SHARD_PATH_FORBIDDEN" in v_mono.violations

    # 4. Public/partner service without contract spec or with archived optic tool or missing lineage check fails closed.
    v_nocontract = asp.evaluate_shard_sync_proposal(
        asp.ShardSyncProposal(
            **{
                **base,
                "has_contract_spec": False,
                "breaking_diff_tool": "optic-archived",
                "consumes_lineage_checked": False,
                "kong_route_authenticated": False,
                "pilot_repo_count": 81,
            }
        ),
        approved_policy,
    )
    assert not v_nocontract.allowed
    for code in (
        "ASP_PUBLIC_OR_PARTNER_CONTRACT_MANDATORY",
        "ASP_UNSUPPORTED_OR_ARCHIVED_DIFF_TOOL",
        "ASP_CONSUMER_LINEAGE_CHECK_REQUIRED",
        "ASP_UNAUTHENTICATED_PUBLIC_KONG_ROUTE_FORBIDDEN",
        "ASP_PILOT_REPO_CAP_EXCEEDED",
    ):
        assert code in v_nocontract.violations, f"expected {code}, got {v_nocontract.violations}"

    # Invalid interface_kind / exposure / unknown child card fails closed.
    v_bad_enum = asp.evaluate_shard_sync_proposal(
        asp.ShardSyncProposal(**{**base, "interface_kind": "SOAP", "exposure": "world"}),
        approved_policy,
    )
    assert not v_bad_enum.allowed
    assert "ASP_INVALID_INTERFACE_KIND" in v_bad_enum.violations
    assert "ASP_INVALID_EXPOSURE_CLASS" in v_bad_enum.violations

    r_unknown = asp.evaluate_child_card_readiness("PLT-999", completed_cards=set())
    assert r_unknown["ready"] is False and "unknown" in r_unknown["error"]

    # Markdown validator catches missing sections and PII.
    assert asp.validate_asp_epic_markdown("# Incomplete\n") != []
    good_md = DOC_PATH.read_text(encoding="utf-8")
    assert any(
        "anonymity" in err
        for err in asp.validate_asp_epic_markdown(good_md + "\nContact: leak@gmail.com\n")
    )
