"""Red-first TDD unit & acceptance tests for PLT-72:
[EL-2.3] Api-Souq-Plus registry repo: create private owner/Api-Souq-Plus, ruleset,
CODEOWNERS and scoped GitHub App (NO push until owner approves).

Trace: PLT-72 / UC-PLT-BACKLOG / PLT-FS-BACKLOG / PLT-F-72 / UC-PLT-44 / PLT-FS-10 / PLT-F54
Gherkin: features/backlog/plt_72.feature
"""

from __future__ import annotations

import pathlib
import pytest

ROOT = pathlib.Path(__file__).resolve().parents[2]
FEATURE_PATH = ROOT / "features" / "backlog" / "plt_72.feature"
DOC_PATH = ROOT / "docs" / "adoption" / "plt-72-asp-registry-repo-governance.md"


def test_plt_72_gherkin_feature_parses_without_boilerplate():
    from gherkin.parser import Parser

    assert FEATURE_PATH.is_file(), "features/backlog/plt_72.feature missing"
    raw = FEATURE_PATH.read_text(encoding="utf-8")
    doc = Parser().parse(raw)
    feat = doc["feature"]
    tags = {t["name"] for t in feat["tags"]}
    assert {
        "@PLT-72",
        "@EL-2.3",
        "@UC-PLT-BACKLOG",
        "@PLT-FS-BACKLOG",
        "@PLT-F-72",
        "@UC-PLT-44",
        "@PLT-FS-10",
        "@PLT-F54",
    } <= tags
    scenarios = [c["scenario"]["name"] for c in feat["children"] if "scenario" in c]
    assert len(scenarios) >= 4
    assert "is implemented as described" not in raw
    assert "handles that input" not in raw


def test_single_loader_asp_registry_repo_gov_env_defaults_overrides_and_fail_closed():
    from orchestrator import config

    defaults = config.asp_registry_repo_gov_env({})
    assert defaults["enabled"] is True
    assert defaults["card_id"] == "PLT-72"
    assert defaults["registry_repo"] == "COPUR/Api-Souq-Plus"
    assert defaults["visibility"] == "private"
    assert defaults["owner_push_approved"] is False
    assert defaults["plt80_collision_signed_off"] is True
    assert defaults["sync_bot_login"] == "asp-registry-sync[bot]"
    assert defaults["merger_login"] == "cicd-agent[bot]"
    assert (
        defaults["workflow_id_pattern"]
        == "/plt/asp-registry-platform/api-souq-plus-registry/mvp-1/registry-repo-ruleset-app/v01/configure-asp-repo"
    )

    approved = config.asp_registry_repo_gov_env(
        {
            "CHIEF_ASP_REPO_GOV_ENABLED": "true",
            "CHIEF_ASP_REPO_PUSH_APPROVED": "true",
            "CHIEF_ASP_REPO_PLT80_SIGNED_OFF": "true",
        }
    )
    assert approved["owner_push_approved"] is True

    disabled = config.asp_registry_repo_gov_env({"CHIEF_ASP_REPO_GOV_ENABLED": "false"})
    assert disabled["enabled"] is False

    for bad_env in (
        {"CHIEF_ASP_REPO_GOV_ENABLED": "maybe"},
        {"CHIEF_ASP_REPO_PUSH_APPROVED": "maybe"},
        {"CHIEF_ASP_REPO_PLT80_SIGNED_OFF": "maybe"},
        {"CHIEF_ASP_REPO_VISIBILITY": "public"},
        {"CHIEF_ASP_SYNC_BOT_LOGIN": "same-actor", "CHIEF_ASP_MERGER_LOGIN": "same-actor"},
        {"CHIEF_ASP_REPO_WORKFLOW_ID": "/short/id"},
    ):
        with pytest.raises(config.ConfigError):
            config.asp_registry_repo_gov_env(bad_env)


def test_ruleset_codeowners_scoped_app_generators_and_bot_pr_auto_vs_human_hold():
    from orchestrator import config, asp_registry_repo_gov as gov

    assert DOC_PATH.is_file(), f"missing canonical PLT-72 dossier: {DOC_PATH}"
    doc_errors = gov.validate_asp_repo_gov_markdown(DOC_PATH.read_text(encoding="utf-8"))
    assert doc_errors == [], f"PLT-72 markdown errors: {doc_errors}"

    policy = gov.AspRepoGovPolicy.from_env(config.asp_registry_repo_gov_env({}))

    # 1. Deterministic ruleset, CODEOWNERS, and scoped GitHub App specs.
    ruleset = gov.render_main_ruleset(policy)
    assert ruleset["target"] == "branch" and ruleset["enforcement"] == "active"
    assert set(gov.REQUIRED_MAIN_CHECKS) <= set(ruleset["required_status_checks"])
    assert ruleset["non_fast_forward_forbidden"] is True
    assert ruleset["deletion_forbidden"] is True
    assert gov.render_main_ruleset(policy) == ruleset

    codeowners = gov.render_codeowners()
    for protected_glob in ("/kong/**", "/.github/**", "/schemas/**"):
        assert protected_glob in codeowners
    assert gov.render_codeowners() == codeowners

    app_spec = gov.render_scoped_github_app_spec(policy)
    assert app_spec["write_repositories"] == ["COPUR/Api-Souq-Plus"]
    assert app_spec["permissions"] == {"contents": "write", "pull_requests": "write", "metadata": "read"}
    assert app_spec["cross_repo_write_pats_allowed"] is False

    # 2. Bot-authored sample PR is NOT stuck on 'hold' for catalog-only shard changes!
    catalog_only_pr = gov.BotRegistryPR(
        opener_login="asp-registry-sync[bot]",
        merger_login="cicd-agent[bot]",
        changed_paths=(
            "sources/COPUR/EV_PnC_Consent_contracts/api-manifest.yaml",
            "sources/COPUR/EV_PnC_Consent_contracts/consent.openapi.json",
            "catalog/catalog-index.json",
        ),
        adds_public_exposure=False,
        has_breaking_transition=False,
        all_required_checks_green=True,
    )
    v_cat = gov.evaluate_bot_registry_pr(catalog_only_pr, policy)
    assert v_cat.verdict == "approve"
    assert v_cat.hold_reasons == ()
    assert v_cat.block_reasons == ()

    # 3. Bot-authored sample PR IS held for kong/**, schemas/**, .github/**, exposure:public, or breaking transitions!
    for hold_case in (
        gov.BotRegistryPR(
            opener_login="asp-registry-sync[bot]",
            merger_login="cicd-agent[bot]",
            changed_paths=("sources/COPUR/EV_PnC_Consent_contracts/api-manifest.yaml", "kong/routes/consent.yml"),
            adds_public_exposure=False,
            has_breaking_transition=False,
            all_required_checks_green=True,
        ),
        gov.BotRegistryPR(
            opener_login="asp-registry-sync[bot]",
            merger_login="cicd-agent[bot]",
            changed_paths=("schemas/api-manifest.schema.json",),
            adds_public_exposure=False,
            has_breaking_transition=False,
            all_required_checks_green=True,
        ),
        gov.BotRegistryPR(
            opener_login="asp-registry-sync[bot]",
            merger_login="cicd-agent[bot]",
            changed_paths=("sources/COPUR/EV_PNC_payments/api-manifest.yaml",),
            adds_public_exposure=True,
            has_breaking_transition=True,
            all_required_checks_green=True,
        ),
    ):
        vh = gov.evaluate_bot_registry_pr(hold_case, policy)
        assert vh.verdict == "hold" and len(vh.hold_reasons) >= 1


def test_push_readiness_and_bot_pr_fail_closed_on_owner_gate_gitleaks_pat_and_sod():
    from orchestrator import config, asp_registry_repo_gov as gov

    default_no_push_policy = gov.AspRepoGovPolicy.from_env(config.asp_registry_repo_gov_env({}))
    approved_policy = gov.AspRepoGovPolicy.from_env(
        config.asp_registry_repo_gov_env({"CHIEF_ASP_REPO_PUSH_APPROVED": "true"})
    )
    disabled_policy = gov.AspRepoGovPolicy.from_env(
        config.asp_registry_repo_gov_env({"CHIEF_ASP_REPO_GOV_ENABLED": "false"})
    )

    clean_req = gov.PushReadinessCheck(
        target_repo="COPUR/Api-Souq-Plus",
        repo_is_private=True,
        gitleaks_findings=0,
        app_write_repos=("COPUR/Api-Souq-Plus",),
        producer_repos_with_pat_secrets=(),
        auditor_strict_pinning_and_forbid_python=True,
    )

    # Disabled policy fails closed.
    v_dis = gov.evaluate_registry_push_readiness(clean_req, disabled_policy)
    assert not v_dis.allowed and v_dis.violations == ("ASP_REPO_GOV_DISABLED_FAIL_CLOSED",)

    # Default policy (owner_push_approved=False) blocks any push to COPUR/Api-Souq-Plus!
    v_hold = gov.evaluate_registry_push_readiness(clean_req, default_no_push_policy)
    assert not v_hold.allowed and "ASP_OWNER_PUSH_APPROVAL_PENDING" in v_hold.violations

    # Once owner approves AND all checks pass (0 gitleaks, private, App scoped only to Api-Souq-Plus, 0 PATs, PLT-80 signed off), readiness passes.
    v_ok = gov.evaluate_registry_push_readiness(clean_req, approved_policy)
    assert v_ok.allowed is True and v_ok.violations == ()

    # Missing PLT-80 collision sign-off blocks push.
    no_plt80_policy = gov.AspRepoGovPolicy.from_env(
        config.asp_registry_repo_gov_env(
            {"CHIEF_ASP_REPO_PUSH_APPROVED": "true", "CHIEF_ASP_REPO_PLT80_SIGNED_OFF": "false"}
        )
    )
    v_no80 = gov.evaluate_registry_push_readiness(clean_req, no_plt80_policy)
    assert not v_no80.allowed and "ASP_PLT80_COLLISION_SIGNOFF_REQUIRED" in v_no80.violations

    # Violations on repo visibility, gitleaks > 0, extra write repo on App, PAT secrets in producer repo, or missing strict-pinning/forbid-python:
    bad_req = gov.PushReadinessCheck(
        target_repo="COPUR/Api-Souq-Plus",
        repo_is_private=False,
        gitleaks_findings=2,
        app_write_repos=("COPUR/Api-Souq-Plus", "COPUR/EV_PNC_payments"),
        producer_repos_with_pat_secrets=("COPUR/EV_PNC_payments",),
        auditor_strict_pinning_and_forbid_python=False,
    )
    v_bad = gov.evaluate_registry_push_readiness(bad_req, approved_policy)
    assert not v_bad.allowed
    for expected in (
        "ASP_REPO_MUST_BE_PRIVATE",
        "ASP_GITLEAKS_CLEAN_HISTORY_REQUIRED",
        "ASP_GITHUB_APP_WRITE_SCOPE_EXCEEDED",
        "ASP_PRODUCER_PAT_SECRETS_FORBIDDEN",
        "ASP_AUDITOR_STRICT_PINNING_FORBID_PYTHON_REQUIRED",
    ):
        assert expected in v_bad.violations, f"missing {expected} in {v_bad.violations}"

    # Bot PR negative cases: disabled policy, untrusted opener, same opener/merger (SoD violation), red checks, foreign non-catalog path.
    assert (
        gov.evaluate_bot_registry_pr(
            gov.BotRegistryPR("asp-registry-sync[bot]", "cicd-agent[bot]", ("catalog/x.json",), False, False, True),
            disabled_policy,
        ).verdict
        == "block"
    )
    sod_pr = gov.BotRegistryPR(
        opener_login="asp-registry-sync[bot]",
        merger_login="asp-registry-sync[bot]",
        changed_paths=("sources/COPUR/EV_PNC_docs/api-manifest.yaml",),
        adds_public_exposure=False,
        has_breaking_transition=False,
        all_required_checks_green=False,
    )
    v_sod = gov.evaluate_bot_registry_pr(sod_pr, approved_policy)
    assert v_sod.verdict == "block"
    assert "ASP_OPENER_AND_MERGER_MUST_DIFFER" in v_sod.block_reasons
    assert "ASP_REQUIRED_CHECKS_NOT_GREEN" in v_sod.block_reasons

    untrusted_pr = gov.BotRegistryPR(
        opener_login="random-external-user",
        merger_login="cicd-agent[bot]",
        changed_paths=("README.md",),
        adds_public_exposure=False,
        has_breaking_transition=False,
        all_required_checks_green=True,
    )
    v_untr = gov.evaluate_bot_registry_pr(untrusted_pr, approved_policy)
    assert v_untr.verdict == "hold" and len(v_untr.hold_reasons) >= 2

    # Markdown validator catches missing sections and PII leaks.
    assert gov.validate_asp_repo_gov_markdown("# Incomplete\n") != []
    good_md = DOC_PATH.read_text(encoding="utf-8")
    assert any(
        "anonymity" in err
        for err in gov.validate_asp_repo_gov_markdown(good_md + "\nMail: leak@gmail.com\n")
    )
