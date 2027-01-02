"""Red-first TDD unit & Temporal journey tests for PLT-210:
Red verification opens a draft PR and a visible failure comment.

Trace: PLT-210 / UC-PLT-94 / PLT-FS-45 / PLT-F139 / UC-PLT-BACKLOG / PLT-FS-BACKLOG / PLT-F-210
Gherkin: features/backlog/plt_210.feature & tests/acceptance/features/plt/145_red_verification_draft_pr.feature
"""

from __future__ import annotations

import asyncio
import json
import pathlib
import pytest

ROOT = pathlib.Path(__file__).resolve().parents[2]
BACKLOG_FEATURE = ROOT / "features" / "backlog" / "plt_210.feature"
PLT_FEATURE = ROOT / "tests" / "acceptance" / "features" / "plt" / "145_red_verification_draft_pr.feature"
DOC_PATH = ROOT / "docs" / "adoption" / "plt-210-red-verification-draft-pr.md"


def test_plt_210_gherkin_features_parse_without_boilerplate():
    from gherkin.parser import Parser

    for feat_path in (BACKLOG_FEATURE, PLT_FEATURE):
        assert feat_path.is_file(), f"missing Gherkin spec: {feat_path}"
        raw = feat_path.read_text(encoding="utf-8")
        doc = Parser().parse(raw)
        feat = doc["feature"]
        tags = {t["name"] for t in feat["tags"]}
        assert {"@UC-PLT-94", "@PLT-FS-45", "@PLT-F139", "@mvp-1"} <= tags
        scenarios = [c["scenario"]["name"] for c in feat["children"] if "scenario" in c]
        assert len(scenarios) == 4
        assert "is implemented as described" not in raw
        assert "handles that input" not in raw


def test_single_loader_red_verification_draft_pr_env_defaults_overrides_and_fail_closed():
    from orchestrator import config

    defaults = config.red_verification_draft_pr_env({})
    assert defaults["enabled"] is True
    assert defaults["card_id"] == "PLT-210"
    assert defaults["base_branch"] == "main"
    assert defaults["required_checks"] == ("unit-tests", "coverage-gate", "golden-principles")
    assert defaults["comment_marker_prefix"] == "chief-red-verification"
    assert (
        defaults["workflow_id_pattern"]
        == "/plt/verification-failure-visibility/draft-pull-request-failure-report/mvp-1/report-red-verification/v01/publish-failure-status"
    )

    over = config.red_verification_draft_pr_env(
        {
            "CHIEF_RED_VERIFY_ENABLED": "false",
            "CHIEF_RED_VERIFY_BASE_BRANCH": "develop",
            "CHIEF_RED_VERIFY_REQUIRED_CHECKS": "unit-tests,integration-check",
            "CHIEF_RED_VERIFY_MARKER_PREFIX": "custom-red-marker",
        }
    )
    assert over["enabled"] is False
    assert over["base_branch"] == "develop"
    assert over["required_checks"] == ("unit-tests", "integration-check")
    assert over["comment_marker_prefix"] == "custom-red-marker"

    for bad_env in (
        {"CHIEF_RED_VERIFY_ENABLED": "sometimes"},
        {"CHIEF_RED_VERIFY_BASE_BRANCH": "bad branch with spaces"},
        {"CHIEF_RED_VERIFY_REQUIRED_CHECKS": " , "},
        {"CHIEF_RED_VERIFY_MARKER_PREFIX": "bad marker!"},
        {"CHIEF_RED_VERIFY_WORKFLOW_ID": "/too/short"},
    ):
        with pytest.raises(config.ConfigError):
            config.red_verification_draft_pr_env(bad_env)


def test_red_verification_opens_draft_pr_posts_comments_and_handles_no_commit_branch(
    tmp_path: pathlib.Path,
):
    from orchestrator import config, red_verification_draft_pr as rv

    policy = rv.RedVerificationPolicy.from_env(config.red_verification_draft_pr_env({}))
    gh = rv.InMemoryGitHubPrAdapter()
    kaneo = rv.InMemoryKaneoCommentAdapter()
    engine = rv.RedVerificationVisibilityEngine(
        policy=policy,
        github=gh,
        kaneo=kaneo,
        audit_log_path=tmp_path / "audit.jsonl",
    )

    # Scenario 1: branch has commits ahead of main, no open PR -> opens draft PR + 1 comment on PR and Kaneo
    outcome1 = rv.VerificationOutcome(
        card_key="PLT-310",
        repository="COPUR/chief-orchestrator",
        branch="feat/plt_310-work",
        base_branch="main",
        run_id="run-1001",
        commit_sha="b2c3d4e",
        commits_ahead=2,
        timestamp="2026-12-26T10:00:00Z",
        trigger="verification_gate",
        checks=(
            rv.CheckResult(name="unit-tests", status="failed", summary="2 unit tests failed"),
            rv.CheckResult(name="coverage-gate", status="failed", summary="coverage 78% < 85%"),
            rv.CheckResult(name="golden-principles", status="passed", summary="ok"),
        ),
    )
    res1 = engine.handle_outcome(outcome1)
    assert res1.ok is True
    assert res1.is_red is True
    assert res1.pr_action == "opened_draft"
    assert res1.pr_number is not None
    assert gh.prs[res1.pr_number]["draft"] is True
    assert len(gh.prs[res1.pr_number]["comments"]) == 1
    assert len(kaneo.comments["PLT-310"]) == 1
    pr_body = gh.prs[res1.pr_number]["comments"][0]["body"]
    card_body = kaneo.comments["PLT-310"][0]["body"]
    for text in (pr_body, card_body):
        assert "PLT-310" in text
        assert "run-1001" in text
        assert "b2c3d4e" in text
        assert "unit-tests" in text
        assert "coverage-gate" in text
        assert "<!-- chief-red-verification:PLT-310 -->" in text

    # Requirement 3: red verification with no branch commits -> no PR opened, Kaneo comment still posted with no-commit notice
    outcome_nocommit = rv.VerificationOutcome(
        card_key="PLT-314",
        repository="COPUR/chief-orchestrator",
        branch="feat/plt_314-empty",
        base_branch="main",
        run_id="run-1002",
        commit_sha=None,
        commits_ahead=0,
        timestamp="2026-12-26T10:05:00Z",
        trigger="verification_gate",
        checks=(
            rv.CheckResult(name="unit-tests", status="timed_out", summary="timed out after 60s"),
        ),
    )
    res_nc = engine.handle_outcome(outcome_nocommit)
    assert res_nc.ok is True
    assert res_nc.is_red is True
    assert res_nc.pr_action == "no_commit_no_pr"
    assert res_nc.pr_number is None
    assert len(kaneo.comments["PLT-314"]) == 1
    assert "no commit was produced" in kaneo.comments["PLT-314"][0]["body"].lower()
    assert "unit-tests" in kaneo.comments["PLT-314"][0]["body"]
    # Missing required checks are also surfaced as red
    assert "coverage-gate" in kaneo.comments["PLT-314"][0]["body"]
    assert engine.verify_audit_chain() == []


def test_ready_pr_turning_red_converts_to_draft_and_updates_existing_comments_in_place(
    tmp_path: pathlib.Path,
):
    from orchestrator import config, red_verification_draft_pr as rv

    policy = rv.RedVerificationPolicy.from_env(config.red_verification_draft_pr_env({}))
    gh = rv.InMemoryGitHubPrAdapter()
    kaneo = rv.InMemoryKaneoCommentAdapter()
    gh.seed_pr(
        pr_number=95,
        repository="COPUR/chief-orchestrator",
        branch="feat/plt_311-work",
        base_branch="main",
        draft=False,
        comments=[{"id": "gh-c1", "body": "<!-- chief-red-verification:PLT-311 -->\nOld failure"}],
    )
    kaneo.seed_comment(
        card_key="PLT-311",
        comment_id="k-c1",
        body="<!-- chief-red-verification:PLT-311 -->\nOld failure",
    )

    engine = rv.RedVerificationVisibilityEngine(
        policy=policy,
        github=gh,
        kaneo=kaneo,
        audit_log_path=tmp_path / "audit.jsonl",
    )
    outcome = rv.VerificationOutcome(
        card_key="PLT-311",
        repository="COPUR/chief-orchestrator",
        branch="feat/plt_311-work",
        base_branch="main",
        run_id="run-2001",
        commit_sha="c4d5e6f",
        commits_ahead=3,
        timestamp="2026-12-26T11:00:00Z",
        trigger="verification_gate",
        checks=(
            rv.CheckResult(name="unit-tests", status="passed", summary="ok"),
            rv.CheckResult(name="coverage-gate", status="passed", summary="92%"),
            rv.CheckResult(name="golden-principles", status="failed", summary="BLOCKER rule violated"),
        ),
    )
    res = engine.handle_outcome(outcome)
    assert res.ok is True
    assert res.is_red is True
    assert res.pr_number == 95
    assert res.pr_action == "converted_to_draft"
    assert gh.prs[95]["draft"] is True
    assert len(gh.prs[95]["comments"]) == 1
    assert gh.prs[95]["comments"][0]["id"] == "gh-c1"
    assert "golden-principles" in gh.prs[95]["comments"][0]["body"]
    assert len(kaneo.comments["PLT-311"]) == 1
    assert kaneo.comments["PLT-311"][0]["id"] == "k-c1"
    assert "golden-principles" in kaneo.comments["PLT-311"][0]["body"]


def test_secrets_and_internal_connection_strings_are_masked_before_commenting(
    tmp_path: pathlib.Path,
):
    from orchestrator import config, red_verification_draft_pr as rv

    policy = rv.RedVerificationPolicy.from_env(config.red_verification_draft_pr_env({}))
    gh = rv.InMemoryGitHubPrAdapter()
    kaneo = rv.InMemoryKaneoCommentAdapter()
    engine = rv.RedVerificationVisibilityEngine(
        policy=policy,
        github=gh,
        kaneo=kaneo,
        audit_log_path=tmp_path / "audit.jsonl",
    )

    raw_token = "ghp_SecretTokenValue1234567890"
    raw_pg = "postgresql://admin:SuperSecretPass@10.24.0.8:5432/prod_db"
    outcome = rv.VerificationOutcome(
        card_key="PLT-312",
        repository="COPUR/chief-orchestrator",
        branch="feat/plt_312-work",
        base_branch="main",
        run_id="run-3001",
        commit_sha="d5e6f7a",
        commits_ahead=1,
        timestamp="2026-12-26T12:00:00Z",
        trigger="verification_gate",
        checks=(
            rv.CheckResult(name="unit-tests", status="passed", summary="ok"),
            rv.CheckResult(name="coverage-gate", status="passed", summary="90%"),
            rv.CheckResult(name="golden-principles", status="passed", summary="ok"),
            rv.CheckResult(
                name="integration-check",
                status="failed",
                summary=f"auth failed with token={raw_token} connecting to {raw_pg}",
            ),
        ),
    )
    res = engine.handle_outcome(outcome)
    assert res.ok is True
    assert res.is_red is True
    pr_body = gh.prs[res.pr_number]["comments"][0]["body"]
    card_body = kaneo.comments["PLT-312"][0]["body"]
    for text in (pr_body, card_body):
        assert raw_token not in text
        assert "SuperSecretPass" not in text
        assert "10.24.0.8" not in text
        assert "[REDACTED]" in text
        assert "integration-check" in text


def test_draft_pr_stays_draft_on_push_and_converts_to_ready_only_after_green_gate_in_temporal(
    tmp_path: pathlib.Path,
):
    from temporalio.testing import WorkflowEnvironment
    from temporalio.worker import Worker
    from orchestrator import config, red_verification_draft_pr as rv

    policy = rv.RedVerificationPolicy.from_env(config.red_verification_draft_pr_env({}))
    gh = rv.InMemoryGitHubPrAdapter()
    kaneo = rv.InMemoryKaneoCommentAdapter()
    gh.seed_pr(
        pr_number=96,
        repository="COPUR/chief-orchestrator",
        branch="feat/plt_313-work",
        base_branch="main",
        draft=True,
        comments=[{"id": "gh-96", "body": "<!-- chief-red-verification:PLT-313 -->\nRed run"}],
    )
    kaneo.seed_comment(
        card_key="PLT-313",
        comment_id="k-96",
        body="<!-- chief-red-verification:PLT-313 -->\nRed run",
    )
    engine = rv.RedVerificationVisibilityEngine(
        policy=policy,
        github=gh,
        kaneo=kaneo,
        audit_log_path=tmp_path / "audit.jsonl",
    )

    async def _run_temporal_sequence():
        async with await WorkflowEnvironment.start_time_skipping() as env:
            activities = rv.RedVerificationActivities(engine)
            async with Worker(
                env.client,
                task_queue="chief-plt",
                workflows=[rv.RedVerificationDraftPrWorkflow],
                activities=[activities.publish_red_verification_status],
            ):
                # 1. Push-only event must NOT convert draft PR back to ready
                push_out = await asyncio.wait_for(
                    env.client.execute_workflow(
                        rv.RedVerificationDraftPrWorkflow.run,
                        rv.VerificationOutcome(
                            card_key="PLT-313",
                            repository="COPUR/chief-orchestrator",
                            branch="feat/plt_313-work",
                            base_branch="main",
                            run_id="run-4001",
                            commit_sha="e6f7a8b",
                            commits_ahead=4,
                            timestamp="2026-12-26T13:00:00Z",
                            trigger="push",
                            checks=(),
                        ).to_dict(),
                        id=policy.workflow_id_pattern + "-push",
                        task_queue="chief-plt",
                    ),
                    timeout=30.0,
                )
                assert push_out["ok"] is True
                assert push_out["pr_action"] == "kept_draft_on_push"
                assert gh.prs[96]["draft"] is True

                # 2. Full normal verification gate passing green converts PR 96 to ready & resolves comments
                green_out = await asyncio.wait_for(
                    env.client.execute_workflow(
                        rv.RedVerificationDraftPrWorkflow.run,
                        rv.VerificationOutcome(
                            card_key="PLT-313",
                            repository="COPUR/chief-orchestrator",
                            branch="feat/plt_313-work",
                            base_branch="main",
                            run_id="run-4002",
                            commit_sha="e6f7a8b",
                            commits_ahead=4,
                            timestamp="2026-12-26T13:05:00Z",
                            trigger="verification_gate",
                            checks=(
                                rv.CheckResult(name="unit-tests", status="passed", summary="ok"),
                                rv.CheckResult(name="coverage-gate", status="passed", summary="94%"),
                                rv.CheckResult(name="golden-principles", status="passed", summary="ok"),
                            ),
                        ).to_dict(),
                        id=policy.workflow_id_pattern,
                        task_queue="chief-plt",
                    ),
                    timeout=30.0,
                )
                return green_out

    green_res = asyncio.run(_run_temporal_sequence())
    assert green_res["ok"] is True
    assert green_res["is_red"] is False
    assert green_res["pr_action"] == "converted_to_ready"
    assert gh.prs[96]["draft"] is False
    assert len(gh.prs[96]["comments"]) == 1
    assert "RESOLVED" in gh.prs[96]["comments"][0]["body"]
    assert len(kaneo.comments["PLT-313"]) == 1
    assert "RESOLVED" in kaneo.comments["PLT-313"][0]["body"]


def test_negative_fail_closed_disabled_policy_bad_inputs_tampered_audit_and_markdown_anonymity(
    tmp_path: pathlib.Path,
):
    from orchestrator import config, red_verification_draft_pr as rv

    disabled = rv.RedVerificationPolicy.from_env(
        config.red_verification_draft_pr_env({"CHIEF_RED_VERIFY_ENABLED": "false"})
    )
    engine_dis = rv.RedVerificationVisibilityEngine(
        policy=disabled,
        github=rv.InMemoryGitHubPrAdapter(),
        kaneo=rv.InMemoryKaneoCommentAdapter(),
        audit_log_path=tmp_path / "audit.jsonl",
    )
    sample = rv.VerificationOutcome(
        card_key="PLT-315",
        repository="COPUR/chief-orchestrator",
        branch="feat/plt_315-work",
        base_branch="main",
        run_id="run-5001",
        commit_sha="a1b2c3d",
        commits_ahead=1,
        timestamp="2026-12-26T14:00:00Z",
        trigger="verification_gate",
        checks=(),
    )
    res_dis = engine_dis.handle_outcome(sample)
    assert res_dis.ok is False and "RED_VERIFY_DISABLED_FAIL_CLOSED" in res_dis.violations

    enabled = rv.RedVerificationPolicy.from_env(config.red_verification_draft_pr_env({}))
    engine_ok = rv.RedVerificationVisibilityEngine(
        policy=enabled,
        github=rv.InMemoryGitHubPrAdapter(),
        kaneo=rv.InMemoryKaneoCommentAdapter(),
        audit_log_path=tmp_path / "audit.jsonl",
    )
    bad_card = rv.VerificationOutcome(
        card_key="",
        repository="invalid-repo",
        branch="",
        base_branch="main",
        run_id="",
        commit_sha=None,
        commits_ahead=0,
        timestamp="",
        trigger="unknown_trigger",
        checks=(),
    )
    res_bad = engine_ok.handle_outcome(bad_card)
    assert res_bad.ok is False
    assert any("RED_VERIFY_INVALID_CARD_KEY" in v for v in res_bad.violations)
    assert any("RED_VERIFY_INVALID_REPO" in v for v in res_bad.violations)
    assert any("RED_VERIFY_INVALID_TRIGGER" in v for v in res_bad.violations)

    # Tampered audit chain detected
    audit_file = tmp_path / "audit.jsonl"
    audit_file.write_text(
        json.dumps({"action": "forged", "prev_hash": "0" * 64, "entry_hash": "bad"}) + "\n",
        encoding="utf-8",
    )
    assert any("AUDIT_ENTRY_HASH_MISMATCH" in e for e in engine_ok.verify_audit_chain())

    # Canonical adoption dossier completeness & strict anonymity
    assert DOC_PATH.is_file(), f"missing canonical PLT-210 dossier: {DOC_PATH}"
    doc_text = DOC_PATH.read_text(encoding="utf-8")
    assert rv.validate_red_verification_markdown(doc_text) == []
    assert rv.validate_red_verification_markdown("# Incomplete\n") != []
    assert any("anonymity" in e for e in rv.validate_red_verification_markdown(doc_text + "\nleak@gmail.com\n"))
