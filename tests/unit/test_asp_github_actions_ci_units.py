"""Red-first TDD unit & Temporal journey tests for PLT-95:
[TEST-P1-22] Api-Souq-Plus: add GitHub Actions CI running tests & registry contract gate.

Trace: PLT-95 / UC-PLT-45 / PLT-FS-10 / PLT-F67 / UC-PLT-BACKLOG / PLT-FS-BACKLOG / PLT-F-95
Gherkin: features/backlog/plt_95.feature & tests/acceptance/features/plt/67_asp_github_actions_ci.feature
"""

from __future__ import annotations

import asyncio
import json
import pathlib
import pytest

ROOT = pathlib.Path(__file__).resolve().parents[2]
BACKLOG_FEATURE = ROOT / "features" / "backlog" / "plt_95.feature"
PLT_FEATURE = ROOT / "tests" / "acceptance" / "features" / "plt" / "67_asp_github_actions_ci.feature"
DOC_PATH = ROOT / "docs" / "adoption" / "plt-95-asp-github-actions-ci.md"


def _valid_manifest(version: str = "1.1.0", exposure: str = "internal") -> dict:
    return {
        "schemaVersion": "2020-12",
        "serviceId": "evpnc-consent-registry",
        "ownerRole": "application-architect",
        "exposure": exposure,
        "version": version,
        "contracts": ["openapi/consent.yaml"],
    }


def _sample_openapi(version: str = "1.1.0", include_list: bool = True, include_detail: bool = False) -> dict:
    paths: dict[str, dict] = {}
    if include_list:
        paths["/v1/catalog/apis"] = {"get": {"operationId": "listApis"}}
    if include_detail:
        paths["/v1/catalog/apis/{id}"] = {"get": {"operationId": "getApi"}}
    return {
        "openapi": "3.1.0",
        "info": {"title": "Catalog API", "version": version},
        "paths": paths,
    }


def test_plt_95_gherkin_features_parse_without_boilerplate():
    from gherkin.parser import Parser

    for feat_path in (BACKLOG_FEATURE, PLT_FEATURE):
        assert feat_path.is_file(), f"missing Gherkin spec: {feat_path}"
        raw = feat_path.read_text(encoding="utf-8")
        doc = Parser().parse(raw)
        feat = doc["feature"]
        tags = {t["name"] for t in feat["tags"]}
        assert {"@UC-PLT-45", "@PLT-FS-10", "@PLT-F67", "@mvp-1", "@regression"} <= tags
        scenarios = [c["scenario"]["name"] for c in feat["children"] if "scenario" in c]
        assert len(scenarios) == 4
        assert "is implemented as described" not in raw
        assert "handles that input" not in raw


def test_single_loader_asp_github_actions_ci_env_defaults_overrides_and_fail_closed():
    from orchestrator import config

    defaults = config.asp_github_actions_ci_env({})
    assert defaults["enabled"] is True
    assert defaults["card_id"] == "PLT-95"
    assert defaults["owner_push_approved"] is False
    assert defaults["required_check_name"] == "registry / validate-and-build"
    assert defaults["min_coverage_pct"] == 85.0
    assert (
        defaults["workflow_id_pattern"]
        == "/plt/asp-contract-ci-gate/api-souq-plus-registry/mvp-1/asp-github-actions-ci/v01/enforce-asp-pr-ci"
    )

    over = config.asp_github_actions_ci_env(
        {
            "CHIEF_ASP_CI_ENABLED": "false",
            "CHIEF_ASP_REPO_PUSH_APPROVED": "true",
            "CHIEF_ASP_CI_REQUIRED_CHECK_NAME": "registry / contract-gate",
            "CHIEF_ASP_CI_MIN_COVERAGE_PCT": "90.0",
        }
    )
    assert over["enabled"] is False
    assert over["owner_push_approved"] is True
    assert over["required_check_name"] == "registry / contract-gate"
    assert over["min_coverage_pct"] == 90.0

    for bad_env in (
        {"CHIEF_ASP_CI_ENABLED": "maybe"},
        {"CHIEF_ASP_REPO_PUSH_APPROVED": "sometimes"},
        {"CHIEF_ASP_CI_REQUIRED_CHECK_NAME": "   "},
        {"CHIEF_ASP_CI_MIN_COVERAGE_PCT": "80.0"},
        {"CHIEF_ASP_CI_MIN_COVERAGE_PCT": "abc"},
        {"CHIEF_ASP_CI_WORKFLOW_ID": "/too/short"},
    ):
        with pytest.raises(config.ConfigError):
            config.asp_github_actions_ci_env(bad_env)


def test_rendered_asp_ci_workflow_and_non_breaking_contract_pr_pass_green_idempotently(
    tmp_path: pathlib.Path,
):
    from orchestrator import config, asp_github_actions_ci as agc

    policy = agc.AspCiGatePolicy.from_env(config.asp_github_actions_ci_env({}))
    wf_yaml_1 = agc.render_asp_registry_ci_workflow(policy=policy)
    wf_yaml_2 = agc.render_asp_registry_ci_workflow(policy=policy)
    assert wf_yaml_1 == wf_yaml_2  # deterministic idempotent rendering

    snap = agc.AspPrCiSnapshot(
        ci_workflow_text=wf_yaml_1,
        ruleset_required_checks=(
            "audit / gitleaks",
            "audit / repository audit",
            "review / verdict",
            "ci-approver",
            "registry / validate-and-build",
        ),
        tests_passed=True,
        measured_coverage_pct=91.5,
        manifest=_valid_manifest(version="1.2.0"),
        base_openapi=_sample_openapi(version="1.1.0", include_list=True, include_detail=False),
        head_openapi=_sample_openapi(version="1.2.0", include_list=True, include_detail=True),
        live_push_requested=False,
    )
    res = agc.evaluate_asp_pr_ci_gate(
        policy=policy,
        snapshot=snap,
        audit_log_path=tmp_path / "audit.jsonl",
    )
    assert res.ok is True
    assert res.violations == ()
    assert res.required_check_verified is True
    assert agc.verify_asp_ci_audit_chain(tmp_path / "audit.jsonl") == []


def test_breaking_openapi_removal_invalid_manifest_or_sub_85_coverage_fails_closed(
    tmp_path: pathlib.Path,
):
    from orchestrator import config, asp_github_actions_ci as agc

    policy = agc.AspCiGatePolicy.from_env(config.asp_github_actions_ci_env({}))
    wf_yaml = agc.render_asp_registry_ci_workflow(policy=policy)

    # Scenario 2: Removes GET /v1/catalog/apis without major version bump + missing manifest ownerRole + coverage 82%
    bad_manifest = {"schemaVersion": "2020-12", "serviceId": "svc-1", "exposure": "public"}
    snap = agc.AspPrCiSnapshot(
        ci_workflow_text=wf_yaml,
        ruleset_required_checks=("registry / validate-and-build",),
        tests_passed=False,
        measured_coverage_pct=82.0,
        manifest=bad_manifest,
        base_openapi=_sample_openapi(version="1.1.0", include_list=True),
        head_openapi=_sample_openapi(version="1.1.1", include_list=False),
        live_push_requested=False,
    )
    res = agc.evaluate_asp_pr_ci_gate(
        policy=policy,
        snapshot=snap,
        audit_log_path=tmp_path / "audit.jsonl",
    )
    assert res.ok is False
    assert any("BREAKING_OPENAPI_OPERATION_REMOVED:GET /v1/catalog/apis" in v for v in res.violations)
    assert any("MANIFEST_MISSING_FIELD:ownerRole" in v for v in res.violations)
    assert any("PUBLIC_EXPOSURE_REQUIRES_HOLD" in v for v in res.violations)
    assert any("ASP_UNIT_TESTS_FAILED" in v for v in res.violations)
    assert any("ASP_COVERAGE_BELOW_THRESHOLD" in v for v in res.violations)

    # Major version bump (2.0.0) with migration note permits intentional breaking path retirement
    major_manifest = _valid_manifest(version="2.0.0")
    major_manifest["migrationNote"] = "v1/catalog/apis replaced by v2/catalog/items"
    major_snap = agc.AspPrCiSnapshot(
        ci_workflow_text=wf_yaml,
        ruleset_required_checks=("registry / validate-and-build",),
        tests_passed=True,
        measured_coverage_pct=90.0,
        manifest=major_manifest,
        base_openapi=_sample_openapi(version="1.1.0", include_list=True),
        head_openapi={"openapi": "3.1.0", "info": {"title": "Catalog API", "version": "2.0.0"}, "paths": {}},
        live_push_requested=False,
    )
    res_major = agc.evaluate_asp_pr_ci_gate(
        policy=policy,
        snapshot=major_snap,
        audit_log_path=tmp_path / "audit_major.jsonl",
    )
    assert res_major.ok is True


def test_workflow_security_owner_push_hold_temporal_workflow_tampered_audit_and_markdown(
    tmp_path: pathlib.Path,
):
    from temporalio.testing import WorkflowEnvironment
    from temporalio.worker import UnsandboxedWorkflowRunner, Worker
    from orchestrator import config, asp_github_actions_ci as agc

    # Disabled policy fails closed
    dis_policy = agc.AspCiGatePolicy.from_env(
        config.asp_github_actions_ci_env({"CHIEF_ASP_CI_ENABLED": "false"})
    )
    wf_yaml = agc.render_asp_registry_ci_workflow(policy=dis_policy)
    base_snap = agc.AspPrCiSnapshot(
        ci_workflow_text=wf_yaml,
        ruleset_required_checks=("registry / validate-and-build",),
        tests_passed=True,
        measured_coverage_pct=90.0,
        manifest=_valid_manifest(),
        base_openapi=_sample_openapi(),
        head_openapi=_sample_openapi(),
    )
    res_dis = agc.evaluate_asp_pr_ci_gate(policy=dis_policy, snapshot=base_snap, audit_log_path=tmp_path / "d.jsonl")
    assert res_dis.ok is False and "ASP_CI_DISABLED_FAIL_CLOSED" in res_dis.violations

    # Scenario 3: pull_request_target, mutable @v4 Action tag, write permissions, paid runner, missing required check
    policy = agc.AspCiGatePolicy.from_env(config.asp_github_actions_ci_env({}))
    insecure_wf = (
        "name: registry\n"
        "on:\n  pull_request_target:\n"
        "permissions:\n  contents: write\n"
        "jobs:\n  validate-and-build:\n"
        "    runs-on: ubuntu-24.04\n"
        "    continue-on-error: true\n"
        "    steps:\n"
        "      - uses: actions/checkout@v4\n"
    )
    res_sec = agc.evaluate_asp_pr_ci_gate(
        policy=policy,
        snapshot=agc.AspPrCiSnapshot(
            ci_workflow_text=insecure_wf,
            ruleset_required_checks=("audit / gitleaks",),
            tests_passed=True,
            measured_coverage_pct=90.0,
            manifest=_valid_manifest(),
            base_openapi=_sample_openapi(),
            head_openapi=_sample_openapi(),
        ),
        audit_log_path=tmp_path / "sec.jsonl",
    )
    assert res_sec.ok is False
    assert any("PULL_REQUEST_TARGET_FORBIDDEN" in v for v in res_sec.violations)
    assert any("OVERPRIVILEGED_WORKFLOW_PERMISSIONS" in v for v in res_sec.violations)
    assert any("GITHUB_ACTION_NOT_SHA_PINNED" in v for v in res_sec.violations)
    assert any("PAID_HOSTED_RUNNER_FORBIDDEN" in v for v in res_sec.violations)
    assert any("CI_BYPASS_FORBIDDEN" in v for v in res_sec.violations)
    assert any("REQUIRED_STATUS_CHECK_MISSING_FROM_RULESET" in v for v in res_sec.violations)

    # Scenario 4: Live push held fail-closed while CHIEF_ASP_REPO_PUSH_APPROVED=false inside Temporal workflow!
    live_snap = agc.AspPrCiSnapshot(
        ci_workflow_text=wf_yaml,
        ruleset_required_checks=("registry / validate-and-build",),
        tests_passed=True,
        measured_coverage_pct=92.0,
        manifest=_valid_manifest(),
        base_openapi=_sample_openapi(),
        head_openapi=_sample_openapi(),
        live_push_requested=True,
    )

    async def _run_wf():
        async with await WorkflowEnvironment.start_time_skipping() as env:
            acts = agc.AspGitHubActionsCiActivities(policy=policy, audit_log_path=tmp_path / "wf.jsonl")
            async with Worker(
                env.client,
                task_queue="chief-plt",
                workflows=[agc.AspGitHubActionsCiWorkflow],
                activities=[acts.evaluate_asp_ci_gate],
                workflow_runner=UnsandboxedWorkflowRunner(),
            ):
                return await asyncio.wait_for(
                    env.client.execute_workflow(
                        agc.AspGitHubActionsCiWorkflow.run,
                        live_snap.to_dict(),
                        id=policy.workflow_id_pattern,
                        task_queue="chief-plt",
                    ),
                    timeout=30.0,
                )

    wf_out = asyncio.run(_run_wf())
    assert wf_out["ok"] is False
    assert "ASP_OWNER_PUSH_APPROVAL_PENDING" in wf_out["violations"]

    # Tampered audit chain detected
    bad_audit = tmp_path / "bad_audit.jsonl"
    bad_audit.write_text(
        json.dumps({"action": "forged", "prev_hash": "0" * 64, "entry_hash": "bad"}) + "\n",
        encoding="utf-8",
    )
    assert any("AUDIT_ENTRY_HASH_MISMATCH" in e for e in agc.verify_asp_ci_audit_chain(bad_audit))

    # Canonical adoption dossier completeness & strict anonymity
    assert DOC_PATH.is_file(), f"missing canonical PLT-95 dossier: {DOC_PATH}"
    doc_text = DOC_PATH.read_text(encoding="utf-8")
    assert agc.validate_asp_ci_markdown(doc_text) == []
    assert agc.validate_asp_ci_markdown("# Incomplete\n") != []
    assert any("anonymity" in e for e in agc.validate_asp_ci_markdown(doc_text + "\nleak@gmail.com\n"))
