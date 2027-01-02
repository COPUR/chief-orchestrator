"""Red-first TDD unit & acceptance tests for PLT-60:
[FIX-MAIN-PLT] PR'sız main commitleri: 4 repo — DEC kararına göre retro-review/geri dönüş.

Trace: PLT-60 / UC-PLT-BACKLOG / PLT-FS-BACKLOG / PLT-F-60 / UC-PLT-42 / PLT-FS-07 / PLT-F90
Gherkin: features/backlog/plt_60.feature
"""

from __future__ import annotations

import pathlib
import pytest

ROOT = pathlib.Path(__file__).resolve().parents[2]
FEATURE_PATH = ROOT / "features" / "backlog" / "plt_60.feature"
DOC_PATH = ROOT / "docs" / "adoption" / "plt-60-unreviewed-main-commits-audit.md"


def test_plt_60_gherkin_feature_parses_without_boilerplate():
    from gherkin.parser import Parser

    assert FEATURE_PATH.is_file(), "features/backlog/plt_60.feature missing"
    raw = FEATURE_PATH.read_text(encoding="utf-8")
    doc = Parser().parse(raw)
    feat = doc["feature"]
    tags = {t["name"] for t in feat["tags"]}
    assert {
        "@PLT-60",
        "@FIX-MAIN-PLT",
        "@UC-PLT-BACKLOG",
        "@PLT-FS-BACKLOG",
        "@PLT-F-60",
        "@UC-PLT-42",
        "@PLT-FS-07",
        "@PLT-F90",
    } <= tags
    scenarios = [c["scenario"]["name"] for c in feat["children"] if "scenario" in c]
    assert len(scenarios) >= 4
    assert "is implemented as described" not in raw
    assert "handles that input" not in raw


def test_single_loader_plt_main_commit_audit_env_defaults_overrides_and_fail_closed():
    from orchestrator import config

    defaults = config.plt_main_commit_audit_env({})
    assert defaults["enabled"] is True
    assert defaults["card_id"] == "PLT-60"
    assert defaults["dec_card_id"] == "DEC-41"
    assert defaults["dec_status"] == "Proposed"
    assert defaults["selected_option"] == "none"
    assert (
        defaults["workflow_id_pattern"]
        == "/plt/legacy-commit-inventory/repo-ci-guardrails/mvp-1/plt-retro-review-commits/v01/retro-review-main-commits"
    )

    accepted_opt_a = config.plt_main_commit_audit_env(
        {
            "CHIEF_FIX_MAIN_PLT_ENABLED": "true",
            "CHIEF_FIX_MAIN_PLT_DEC_CARD": "DEC-41",
            "CHIEF_FIX_MAIN_PLT_DEC_STATUS": "Accepted",
            "CHIEF_FIX_MAIN_PLT_DEC_OPTION": "retro_review_pr",
        }
    )
    assert accepted_opt_a["dec_status"] == "Accepted"
    assert accepted_opt_a["selected_option"] == "retro_review_pr"

    disabled = config.plt_main_commit_audit_env({"CHIEF_FIX_MAIN_PLT_ENABLED": "false"})
    assert disabled["enabled"] is False

    for bad_env in (
        {"CHIEF_FIX_MAIN_PLT_ENABLED": "maybe"},
        {"CHIEF_FIX_MAIN_PLT_DEC_CARD": "BAD"},
        {"CHIEF_FIX_MAIN_PLT_DEC_STATUS": "Guessed"},
        {"CHIEF_FIX_MAIN_PLT_DEC_OPTION": "direct_push_to_main"},
        {"CHIEF_FIX_MAIN_PLT_DEC_STATUS": "Accepted", "CHIEF_FIX_MAIN_PLT_DEC_OPTION": "none"},
        {"CHIEF_FIX_MAIN_PLT_WORKFLOW_ID": "/invalid/short"},
    ):
        with pytest.raises(config.ConfigError):
            config.plt_main_commit_audit_env(bad_env)


def test_inventory_of_4_plt_commits_dec41_hold_and_post_dec_approval():
    from orchestrator import config, plt_main_commit_audit as audit

    assert DOC_PATH.is_file(), f"missing canonical PLT-60 audit dossier: {DOC_PATH}"
    doc_errors = audit.validate_audit_markdown(DOC_PATH.read_text(encoding="utf-8"))
    assert doc_errors == [], f"PLT-60 markdown errors: {doc_errors}"

    inv = audit.BASELINE_PLT_DIRECT_MAIN_COMMITS
    assert set(inv) == {
        "COPUR/EV_PNC_docs",
        "COPUR/EV_PNC_infra",
        "COPUR/EV_PNC_infra-modules",
        "COPUR/EV_PNC_simulator",
    }
    assert inv["COPUR/EV_PNC_docs"].commit_sha == "1529ef3e63291430e318f3dfbf56e9f3656f98d8"
    assert inv["COPUR/EV_PNC_infra"].commit_sha == "8d2b54ec4278f1082a0a7d38c7a8ea77d5674043"
    assert inv["COPUR/EV_PNC_infra-modules"].commit_sha == "f00e29f8dac1ac64220e071509e8bd3d220c6e66"
    assert inv["COPUR/EV_PNC_simulator"].commit_sha == "9c46fb9c0408cb901800b66577b52eab841dc7cb"
    assert inv["COPUR/EV_PNC_simulator"].initial_ci_state == "test_job_failure"

    # 1. Default policy has DEC-41 in Proposed -> any remediation attempt holds fail-closed.
    pending_policy = audit.MainCommitAuditPolicy.from_env(config.plt_main_commit_audit_env({}))
    req_sim = audit.RemediationRequest(
        repository="COPUR/EV_PNC_simulator",
        target_commit_sha="9c46fb9c0408cb901800b66577b52eab841dc7cb",
        action="retro_review_pr",
        branch="feat/plt-60-sim-retro-review",
        pr_url="https://github.com/COPUR/EV_PNC_simulator/pull/22",
        pr_head_sha="0123456789abcdef0123456789abcdef01234567",
        ci_green=True,
    )
    v_hold = audit.evaluate_remediation(req_sim, pending_policy)
    assert not v_hold.allowed and "DEC_DECISION_PENDING_HOLD" in v_hold.violations

    # 2. Once product-owner moves DEC-41 to Accepted with Option A (retro_review_pr), PR-backed retro-review passes.
    opt_a_policy = audit.MainCommitAuditPolicy.from_env(
        config.plt_main_commit_audit_env(
            {
                "CHIEF_FIX_MAIN_PLT_DEC_STATUS": "Accepted",
                "CHIEF_FIX_MAIN_PLT_DEC_OPTION": "retro_review_pr",
            }
        )
    )
    v_opt_a = audit.evaluate_remediation(req_sim, opt_a_policy)
    assert v_opt_a.allowed is True and v_opt_a.violations == ()

    # 3. Option B (revert_and_pr) also passes when DEC-41 selects revert_and_pr.
    opt_b_policy = audit.MainCommitAuditPolicy.from_env(
        config.plt_main_commit_audit_env(
            {
                "CHIEF_FIX_MAIN_PLT_DEC_STATUS": "Accepted",
                "CHIEF_FIX_MAIN_PLT_DEC_OPTION": "revert_and_pr",
            }
        )
    )
    req_revert = audit.RemediationRequest(
        repository="COPUR/EV_PNC_infra",
        target_commit_sha="8d2b54ec4278f1082a0a7d38c7a8ea77d5674043",
        action="revert_and_pr",
        branch="fix/plt-60-infra-revert-pr",
        pr_url="https://github.com/COPUR/EV_PNC_infra/pull/28",
        pr_head_sha="fedcba9876543210fedcba9876543210fedcba98",
        ci_green=True,
    )
    assert audit.evaluate_remediation(req_revert, opt_b_policy).allowed is True


def test_plt_main_commit_audit_fails_closed_on_rule5_sha_repo_option_and_ci_violations():
    from orchestrator import config, plt_main_commit_audit as audit

    opt_a_policy = audit.MainCommitAuditPolicy.from_env(
        config.plt_main_commit_audit_env(
            {
                "CHIEF_FIX_MAIN_PLT_DEC_STATUS": "Accepted",
                "CHIEF_FIX_MAIN_PLT_DEC_OPTION": "retro_review_pr",
            }
        )
    )
    base = dict(
        repository="COPUR/EV_PNC_docs",
        target_commit_sha="1529ef3e63291430e318f3dfbf56e9f3656f98d8",
        action="retro_review_pr",
        branch="feat/plt-60-docs-retro",
        pr_url="https://github.com/COPUR/EV_PNC_docs/pull/104",
        pr_head_sha="0123456789abcdef0123456789abcdef01234567",
        ci_green=True,
    )

    # Disabled policy fails closed.
    disabled = audit.MainCommitAuditPolicy.from_env(
        config.plt_main_commit_audit_env({"CHIEF_FIX_MAIN_PLT_ENABLED": "false"})
    )
    v_dis = audit.evaluate_remediation(audit.RemediationRequest(**base), disabled)
    assert not v_dis.allowed and v_dis.violations == ("FIX_MAIN_PLT_DISABLED_FAIL_CLOSED",)

    # Unknown repository or mismatched commit SHA fails closed.
    v_repo = audit.evaluate_remediation(
        audit.RemediationRequest(**{**base, "repository": "COPUR/unknown-repo"}), opt_a_policy
    )
    assert not v_repo.allowed and "FIX_MAIN_PLT_UNKNOWN_REPOSITORY" in v_repo.violations

    v_sha = audit.evaluate_remediation(
        audit.RemediationRequest(**{**base, "target_commit_sha": "0000000000000000000000000000000000000000"}),
        opt_a_policy,
    )
    assert not v_sha.allowed and "FIX_MAIN_PLT_COMMIT_SHA_MISMATCH" in v_sha.violations

    # Action mismatch against DEC-41 selected option fails closed.
    v_act = audit.evaluate_remediation(
        audit.RemediationRequest(**{**base, "action": "revert_and_pr"}), opt_a_policy
    )
    assert not v_act.allowed and "FIX_MAIN_PLT_ACTION_MISMATCH_WITH_DEC" in v_act.violations

    # Direct push to main/master or untagged branch fails closed (OPS-RULES Rule 1 & Rule 5).
    v_main = audit.evaluate_remediation(
        audit.RemediationRequest(**{**base, "branch": "main"}), opt_a_policy
    )
    assert not v_main.allowed and "RULE_5_NO_DIRECT_MAIN_PUSH" in v_main.violations

    v_untagged = audit.evaluate_remediation(
        audit.RemediationRequest(**{**base, "branch": "feat/untagged"}), opt_a_policy
    )
    assert not v_untagged.allowed and "RULE_1_CARD_TAG_MISSING" in v_untagged.violations

    # Missing PR URL / non-40-hex SHA or red CI fails closed.
    v_bad_pr = audit.evaluate_remediation(
        audit.RemediationRequest(**{**base, "pr_url": "not-a-url", "pr_head_sha": "short", "ci_green": False}),
        opt_a_policy,
    )
    assert not v_bad_pr.allowed
    assert "RULE_4_PR_AND_40HEX_SHA_MANDATORY" in v_bad_pr.violations
    assert "FIX_MAIN_PLT_CI_GREEN_REQUIRED" in v_bad_pr.violations


def test_retro_review_ledger_idempotency_progress_and_markdown_hygiene(tmp_path):
    from orchestrator import config, plt_main_commit_audit as audit

    opt_a_policy = audit.MainCommitAuditPolicy.from_env(
        config.plt_main_commit_audit_env(
            {
                "CHIEF_FIX_MAIN_PLT_DEC_STATUS": "Accepted",
                "CHIEF_FIX_MAIN_PLT_DEC_OPTION": "retro_review_pr",
            }
        )
    )
    ledger = audit.RetroReviewLedger(tmp_path / "plt-60-ledger.json", policy=opt_a_policy)

    req = audit.RemediationRequest(
        repository="COPUR/EV_PNC_simulator",
        target_commit_sha="9c46fb9c0408cb901800b66577b52eab841dc7cb",
        action="retro_review_pr",
        branch="feat/plt-60-sim-retro",
        pr_url="https://github.com/COPUR/EV_PNC_simulator/pull/22",
        pr_head_sha="0123456789abcdef0123456789abcdef01234567",
        ci_green=True,
    )
    first = ledger.record(req)
    assert first["recorded"] is True and first["duplicate"] is False

    # Re-recording same repo + commit SHA is idempotent.
    second = ledger.record(req)
    assert second["recorded"] is False and second["duplicate"] is True
    assert len(ledger.entries()) == 1

    # Rejected request leaves ledger unchanged.
    bad = ledger.record(audit.RemediationRequest(**{**req.__dict__, "branch": "main"}))
    assert bad["recorded"] is False and bad["violations"]
    assert len(ledger.entries()) == 1

    status = ledger.progress_summary()
    assert status["completed_count"] == 1
    assert "COPUR/EV_PNC_docs" in status["remaining_repositories"]

    # Markdown validator catches missing sections and PII leaks.
    assert audit.validate_audit_markdown("# Incomplete\n") != []
    good_md = DOC_PATH.read_text(encoding="utf-8")
    assert any(
        "anonymity" in err
        for err in audit.validate_audit_markdown(good_md + "\nContact: test@gmail.com\n")
    )
