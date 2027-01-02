"""Red-first TDD unit & Temporal journey tests for PLT-93:
[TEST-P1-11] EV PnC fleet (9 repos): add >= 85% JaCoCo / go-cover CI coverage gate.

Trace: PLT-93 / UC-PLT-52 / PLT-FS-07 / PLT-F65 / UC-PLT-BACKLOG / PLT-FS-BACKLOG / PLT-F-93
Gherkin: features/backlog/plt_93.feature & tests/acceptance/features/plt/65_evpnc_fleet_coverage_gate.feature
"""

from __future__ import annotations

import asyncio
import json
import pathlib
import pytest

ROOT = pathlib.Path(__file__).resolve().parents[2]
BACKLOG_FEATURE = ROOT / "features" / "backlog" / "plt_93.feature"
PLT_FEATURE = ROOT / "tests" / "acceptance" / "features" / "plt" / "65_evpnc_fleet_coverage_gate.feature"
DOC_PATH = ROOT / "docs" / "adoption" / "plt-93-evpnc-fleet-coverage-gate.md"

EXPECTED_9_REPOS = (
    "COPUR/EV_PnC_Consent_registry",
    "COPUR/EV_PnC_Consent_decision",
    "COPUR/EV_PNC_ocpi-emsp",
    "COPUR/EV_PNC_hub-gateway",
    "COPUR/EV_PNC_loyalty",
    "COPUR/EV_PNC_planner",
    "COPUR/EV_PNC_telemetry",
    "COPUR/EV_PNC_pilot-analytics",
    "COPUR/EV_PNC_infra-modules",
)


def _sample_jacoco_xml(covered: int, missed: int, pkg_covered: int | None = None, pkg_missed: int = 0) -> str:
    pc = covered if pkg_covered is None else pkg_covered
    return (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<report name="service">\n'
        f'  <package name="com/copur/core"><counter type="LINE" missed="{pkg_missed}" covered="{pc}"/></package>\n'
        f'  <counter type="LINE" missed="{missed}" covered="{covered}"/>\n'
        "</report>\n"
    )


def _sample_go_cover_func(total_pct: float, pkg_pct: float | None = None) -> str:
    pp = total_pct if pkg_pct is None else pkg_pct
    return (
        f"github.com/COPUR/svc/internal/core/handler.go:12:\tHandle\t\t{pp:.1f}%\n"
        f"total:\t\t\t\t\t\t\t(statements)\t{total_pct:.1f}%\n"
    )


def test_plt_93_gherkin_features_parse_without_boilerplate():
    from gherkin.parser import Parser

    for feat_path in (BACKLOG_FEATURE, PLT_FEATURE):
        assert feat_path.is_file(), f"missing Gherkin spec: {feat_path}"
        raw = feat_path.read_text(encoding="utf-8")
        doc = Parser().parse(raw)
        feat = doc["feature"]
        tags = {t["name"] for t in feat["tags"]}
        assert {"@UC-PLT-52", "@PLT-FS-07", "@PLT-F65", "@mvp-1", "@regression"} <= tags
        scenarios = [c["scenario"]["name"] for c in feat["children"] if "scenario" in c]
        assert len(scenarios) == 4
        assert "is implemented as described" not in raw
        assert "handles that input" not in raw


def test_single_loader_evpnc_fleet_coverage_gate_env_defaults_overrides_and_fail_closed():
    from orchestrator import config

    defaults = config.evpnc_fleet_coverage_gate_env({})
    assert defaults["enabled"] is True
    assert defaults["card_id"] == "PLT-93"
    assert defaults["min_coverage_pct"] == 85.0
    assert defaults["wip_max"] == 2
    assert defaults["target_java_major"] == 25
    assert defaults["target_go_minor"] == "1.27"
    assert (
        defaults["workflow_id_pattern"]
        == "/plt/fleet-coverage-gate/platform-walking-skeletons/mvp-1/evpnc-coverage-gate/v01/enforce-fleet-coverage"
    )

    over = config.evpnc_fleet_coverage_gate_env(
        {
            "CHIEF_EVPNC_COV_ENABLED": "false",
            "CHIEF_EVPNC_COV_MIN_PCT": "90.0",
            "CHIEF_EVPNC_COV_WIP_MAX": "1",
        }
    )
    assert over["enabled"] is False
    assert over["min_coverage_pct"] == 90.0
    assert over["wip_max"] == 1

    for bad_env in (
        {"CHIEF_EVPNC_COV_ENABLED": "maybe"},
        {"CHIEF_EVPNC_COV_MIN_PCT": "84.9"},  # < 85% forbidden!
        {"CHIEF_EVPNC_COV_MIN_PCT": "101.0"},
        {"CHIEF_EVPNC_COV_MIN_PCT": "abc"},
        {"CHIEF_EVPNC_COV_WIP_MAX": "0"},
        {"CHIEF_EVPNC_COV_WIP_MAX": "3"},  # > WIP max 2 forbidden!
        {"CHIEF_EVPNC_COV_JAVA_MAJOR": "21"},
        {"CHIEF_EVPNC_COV_GO_MINOR": "1.24"},
        {"CHIEF_EVPNC_COV_WORKFLOW_ID": "/too/short"},
    ):
        with pytest.raises(config.ConfigError):
            config.evpnc_fleet_coverage_gate_env(bad_env)


def test_all_9_evpnc_repos_pass_when_jacoco_and_gocover_gates_meet_85_pct_with_summaries(
    tmp_path: pathlib.Path,
):
    from orchestrator import config, evpnc_fleet_coverage_gate as efc

    assert set(efc.EVPNC_9_COVERAGE_REPO_STACKS.keys()) == set(EXPECTED_9_REPOS)
    policy = efc.FleetCoveragePolicy.from_env(config.evpnc_fleet_coverage_gate_env({}))

    gradle_snippet = efc.render_gradle_jacoco_gate_snippet(min_pct=policy.min_coverage_pct)
    jacoco_ci = efc.render_ci_coverage_workflow(stack="jacoco", min_pct=policy.min_coverage_pct)
    gocover_ci = efc.render_ci_coverage_workflow(stack="go-cover", min_pct=policy.min_coverage_pct)

    snapshots: list[efc.RepoCoverageSnapshot] = []
    for repo, stack in efc.EVPNC_9_COVERAGE_REPO_STACKS.items():
        if stack == "jacoco":
            snapshots.append(
                efc.RepoCoverageSnapshot(
                    repository=repo,
                    stack="jacoco",
                    ci_workflow_text=jacoco_ci,
                    build_config_text=gradle_snippet,
                    coverage_report_text=_sample_jacoco_xml(covered=92, missed=8),
                )
            )
        else:
            snapshots.append(
                efc.RepoCoverageSnapshot(
                    repository=repo,
                    stack="go-cover",
                    ci_workflow_text=gocover_ci,
                    build_config_text="module github.com/COPUR/x\n\ngo 1.27\n",
                    coverage_report_text=_sample_go_cover_func(88.5),
                )
            )

    fleet_res = efc.evaluate_fleet_coverage(
        policy=policy,
        snapshots=snapshots,
        audit_log_path=tmp_path / "audit.jsonl",
    )
    assert fleet_res.ok is True
    assert fleet_res.evaluated_count == 9
    assert fleet_res.violations == ()
    for repo in EXPECTED_9_REPOS:
        assert fleet_res.measured_pct_by_repo[repo] >= 85.0
        assert "% |" in fleet_res.markdown_summary
    assert efc.verify_coverage_audit_chain(tmp_path / "audit.jsonl") == []


def test_ci_fails_closed_when_bundle_or_module_coverage_falls_below_85_pct(
    tmp_path: pathlib.Path,
):
    from orchestrator import config, evpnc_fleet_coverage_gate as efc

    policy = efc.FleetCoveragePolicy.from_env(config.evpnc_fleet_coverage_gate_env({}))
    gradle_snippet = efc.render_gradle_jacoco_gate_snippet(min_pct=85.0)
    jacoco_ci = efc.render_ci_coverage_workflow(stack="jacoco", min_pct=85.0)
    gocover_ci = efc.render_ci_coverage_workflow(stack="go-cover", min_pct=85.0)

    # 1. Bundle coverage below 85%: JaCoCo at 84.0% (84/100) and go-cover at 79.5%
    sub85_jacoco = efc.evaluate_single_repo_coverage(
        policy=policy,
        snapshot=efc.RepoCoverageSnapshot(
            repository="COPUR/EV_PnC_Consent_registry",
            stack="jacoco",
            ci_workflow_text=jacoco_ci,
            build_config_text=gradle_snippet,
            coverage_report_text=_sample_jacoco_xml(covered=84, missed=16),
        ),
    )
    assert sub85_jacoco.ok is False
    assert any("COVERAGE_BELOW_THRESHOLD:COPUR/EV_PnC_Consent_registry:84.00<85.00" in v for v in sub85_jacoco.violations)

    sub85_go = efc.evaluate_single_repo_coverage(
        policy=policy,
        snapshot=efc.RepoCoverageSnapshot(
            repository="COPUR/EV_PNC_planner",
            stack="go-cover",
            ci_workflow_text=gocover_ci,
            build_config_text="module github.com/COPUR/planner\n\ngo 1.27\n",
            coverage_report_text=_sample_go_cover_func(79.5),
        ),
    )
    assert sub85_go.ok is False
    assert any("COVERAGE_BELOW_THRESHOLD:COPUR/EV_PNC_planner:79.50<85.00" in v for v in sub85_go.violations)

    # 2. Bundle >= 85% (90%), but one package/module drops to 70% -> still fails closed!
    sub85_pkg = efc.evaluate_single_repo_coverage(
        policy=policy,
        snapshot=efc.RepoCoverageSnapshot(
            repository="COPUR/EV_PNC_loyalty",
            stack="jacoco",
            ci_workflow_text=jacoco_ci,
            build_config_text=gradle_snippet,
            coverage_report_text=_sample_jacoco_xml(covered=90, missed=10, pkg_covered=7, pkg_missed=3),
        ),
    )
    assert sub85_pkg.ok is False
    assert any("MODULE_COVERAGE_BELOW_THRESHOLD" in v for v in sub85_pkg.violations)


def test_wip_max_2_one_pr_per_repo_rollout_planner_and_temporal_workflow_execution(
    tmp_path: pathlib.Path,
):
    from temporalio.testing import WorkflowEnvironment
    from temporalio.worker import UnsandboxedWorkflowRunner, Worker
    from orchestrator import config, evpnc_fleet_coverage_gate as efc

    policy = efc.FleetCoveragePolicy.from_env(config.evpnc_fleet_coverage_gate_env({}))

    # 1 open PR in flight -> under WIP max 2, exactly 1 new single-repo PR is scheduled
    plan1 = efc.plan_fleet_coverage_pr_wave(
        policy=policy,
        completed_repos=("COPUR/EV_PnC_Consent_registry",),
        open_pr_repos=("COPUR/EV_PnC_Consent_decision",),
    )
    assert len(plan1.scheduled_prs) == 1
    assert plan1.scheduled_prs[0]["repository"] == "COPUR/EV_PNC_ocpi-emsp"
    assert len(plan1.scheduled_prs[0]["repositories_in_pr"]) == 1
    assert plan1.deferred_count == 6

    # 2 open PRs in flight -> 0 new PRs scheduled (WIP cap respected!)
    plan_full = efc.plan_fleet_coverage_pr_wave(
        policy=policy,
        completed_repos=(),
        open_pr_repos=("COPUR/EV_PnC_Consent_registry", "COPUR/EV_PnC_Consent_decision"),
    )
    assert plan_full.scheduled_prs == ()
    assert plan_full.wip_saturated is True

    # Execute via Temporal time-skipping WorkflowEnvironment
    gradle_snippet = efc.render_gradle_jacoco_gate_snippet(min_pct=85.0)
    jacoco_ci = efc.render_ci_coverage_workflow(stack="jacoco", min_pct=85.0)
    gocover_ci = efc.render_ci_coverage_workflow(stack="go-cover", min_pct=85.0)
    payload_snaps = [
        efc.RepoCoverageSnapshot(
            repository=r,
            stack=st,
            ci_workflow_text=jacoco_ci if st == "jacoco" else gocover_ci,
            build_config_text=gradle_snippet if st == "jacoco" else "go 1.27\n",
            coverage_report_text=_sample_jacoco_xml(90, 10) if st == "jacoco" else _sample_go_cover_func(91.0),
        ).to_dict()
        for r, st in efc.EVPNC_9_COVERAGE_REPO_STACKS.items()
    ]

    async def _run_wf():
        async with await WorkflowEnvironment.start_time_skipping() as env:
            acts = efc.EvPncFleetCoverageActivities(policy=policy, audit_log_path=tmp_path / "wf_audit.jsonl")
            async with Worker(
                env.client,
                task_queue="chief-plt",
                workflows=[efc.EvPncFleetCoverageGateWorkflow],
                activities=[acts.evaluate_evpnc_fleet_coverage],
                workflow_runner=UnsandboxedWorkflowRunner(),
            ):
                return await asyncio.wait_for(
                    env.client.execute_workflow(
                        efc.EvPncFleetCoverageGateWorkflow.run,
                        {
                            "snapshots": payload_snaps,
                            "completed_repos": [],
                            "open_pr_repos": ["COPUR/EV_PnC_Consent_registry"],
                        },
                        id=policy.workflow_id_pattern,
                        task_queue="chief-plt",
                    ),
                    timeout=30.0,
                )

    wf_res = asyncio.run(_run_wf())
    assert wf_res["ok"] is True
    assert wf_res["evaluated_count"] == 9
    assert len(wf_res["next_pr_wave"]) == 1


def test_negative_fail_closed_bypass_flags_sub_85_jacoco_rule_hosted_runner_tampered_audit_and_markdown(
    tmp_path: pathlib.Path,
):
    from orchestrator import config, evpnc_fleet_coverage_gate as efc

    disabled = efc.FleetCoveragePolicy.from_env(
        config.evpnc_fleet_coverage_gate_env({"CHIEF_EVPNC_COV_ENABLED": "false"})
    )
    res_dis = efc.evaluate_fleet_coverage(policy=disabled, snapshots=(), audit_log_path=tmp_path / "dis.jsonl")
    assert res_dis.ok is False and "EVPNC_COV_DISABLED_FAIL_CLOSED" in res_dis.violations

    policy = efc.FleetCoveragePolicy.from_env(config.evpnc_fleet_coverage_gate_env({}))
    bad_snap = efc.RepoCoverageSnapshot(
        repository="COPUR/EV_PNC_hub-gateway",
        stack="jacoco",
        ci_workflow_text="jobs:\n  test:\n    runs-on: ubuntu-24.04\n    continue-on-error: true\n",
        build_config_text="jacocoTestCoverageVerification { violationRules { rule { limit { minimum = 0.70 } } } }\n",
        coverage_report_text=_sample_jacoco_xml(covered=90, missed=10),
    )
    bad_res = efc.evaluate_single_repo_coverage(policy=policy, snapshot=bad_snap)
    assert bad_res.ok is False
    assert any("CI_BYPASS_FORBIDDEN" in v for v in bad_res.violations)
    assert any("PAID_HOSTED_RUNNER_FORBIDDEN" in v for v in bad_res.violations)
    assert any("CI_SUMMARY_STEP_MISSING" in v for v in bad_res.violations)
    assert any("JACOCO_MINIMUM_BELOW_THRESHOLD" in v for v in bad_res.violations)

    # Tampered audit chain fails closed
    bad_audit = tmp_path / "bad_audit.jsonl"
    bad_audit.write_text(
        json.dumps({"action": "forged", "prev_hash": "0" * 64, "entry_hash": "bad"}) + "\n",
        encoding="utf-8",
    )
    assert any("AUDIT_ENTRY_HASH_MISMATCH" in e for e in efc.verify_coverage_audit_chain(bad_audit))

    # Canonical adoption dossier completeness & strict anonymity
    assert DOC_PATH.is_file(), f"missing canonical PLT-93 dossier: {DOC_PATH}"
    doc_text = DOC_PATH.read_text(encoding="utf-8")
    assert efc.validate_evpnc_coverage_markdown(doc_text) == []
    assert efc.validate_evpnc_coverage_markdown("# Incomplete\n") != []
    assert any("anonymity" in e for e in efc.validate_evpnc_coverage_markdown(doc_text + "\nleak@gmail.com\n"))
