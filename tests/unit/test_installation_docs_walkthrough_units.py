"""Red-first TDD unit, clean-room CLI, & Temporal journey tests for PLT-223:
Installation and setup documentation project.

Trace: PLT-223 / UC-PLT-107 / PLT-FS-58 / PLT-F152 / UC-PLT-BACKLOG / PLT-FS-BACKLOG / PLT-F-223
Gherkin: features/backlog/plt_223.feature & tests/acceptance/features/plt/158_installation_setup_walkthrough.feature
"""

from __future__ import annotations

import asyncio
import pathlib
import time
import pytest

ROOT = pathlib.Path(__file__).resolve().parents[2]
BACKLOG_FEATURE = ROOT / "features" / "backlog" / "plt_223.feature"
PLT_FEATURE = ROOT / "tests" / "acceptance" / "features" / "plt" / "158_installation_setup_walkthrough.feature"
GUIDE_PATH = ROOT / "docs" / "installation-and-setup.md"


def test_plt_223_gherkin_features_parse_without_boilerplate():
    from gherkin.parser import Parser

    for feat_path in (BACKLOG_FEATURE, PLT_FEATURE):
        assert feat_path.is_file(), f"missing Gherkin spec: {feat_path}"
        raw = feat_path.read_text(encoding="utf-8")
        doc = Parser().parse(raw)
        feat = doc["feature"]
        tags = {t["name"] for t in feat["tags"]}
        assert {"@PLT-223", "@UC-PLT-107", "@PLT-FS-58", "@PLT-F152", "@mvp-1", "@regression"} <= tags
        scenarios = [c["scenario"]["name"] for c in feat["children"] if "scenario" in c]
        assert len(scenarios) == 4
        assert "Clean-room walkthrough runs documented commands from zero to green health checks" in scenarios
        assert "Documented upgrade and rollback commands succeed in clean-room verification" in scenarios
        assert "Drift between orchestrator CLI and documented command fails CI" in scenarios
        assert "Undocumented secret name or leaked literal fails hygiene validation" in scenarios
        assert "is implemented as described" not in raw
        assert "handles that input" not in raw


def test_single_loader_installation_docs_walkthrough_env_defaults_overrides_and_fail_closed():
    from orchestrator import config

    defaults = config.installation_docs_walkthrough_env({})
    assert defaults["enabled"] is True
    assert defaults["card_id"] == "PLT-223"
    assert defaults["guide_path"] == "docs/installation-and-setup.md"
    assert defaults["command_timeout_seconds"] == 30
    assert defaults["max_total_seconds"] == 90
    assert (
        defaults["workflow_id_pattern"]
        == "/plt/operator-onboarding/installation-setup-docs/mvp-1/verify-clean-room-install/v01/run-doc-walkthrough"
    )

    over = config.installation_docs_walkthrough_env(
        {
            "CHIEF_DOCS_WALKTHROUGH_ENABLED": "false",
            "CHIEF_DOCS_GUIDE_PATH": "docs/custom-install.md",
            "CHIEF_DOCS_CMD_TIMEOUT_S": "45",
            "CHIEF_DOCS_MAX_TOTAL_S": "80",
        }
    )
    assert over["enabled"] is False
    assert over["guide_path"] == "docs/custom-install.md"
    assert over["command_timeout_seconds"] == 45
    assert over["max_total_seconds"] == 80

    for bad_env in (
        {"CHIEF_DOCS_WALKTHROUGH_ENABLED": "maybe"},
        {"CHIEF_DOCS_GUIDE_PATH": "/etc/passwd"},
        {"CHIEF_DOCS_GUIDE_PATH": "../escape.md"},
        {"CHIEF_DOCS_CMD_TIMEOUT_S": "0"},
        {"CHIEF_DOCS_CMD_TIMEOUT_S": "abc"},
        {"CHIEF_DOCS_MAX_TOTAL_S": "5"},
        {"CHIEF_DOCS_WORKFLOW_ID": "/too/short"},
    ):
        with pytest.raises(config.ConfigError):
            config.installation_docs_walkthrough_env(bad_env)


def test_clean_room_walkthrough_runs_documented_bootstrap_health_upgrade_rollback_and_is_idempotent(
    tmp_path: pathlib.Path,
):
    from temporalio.testing import WorkflowEnvironment
    from temporalio.worker import Worker
    from orchestrator import config, installation_docs_walkthrough as idw

    assert GUIDE_PATH.is_file(), f"missing operator guide: {GUIDE_PATH}"
    guide_text = GUIDE_PATH.read_text(encoding="utf-8")

    hygiene = idw.validate_installation_guide(guide_text)
    assert hygiene.ok is True, f"guide hygiene failed: {hygiene.violations}"
    assert set(idw.REQUIRED_GUIDE_SECTIONS) <= set(hygiene.sections_found)
    assert hygiene.command_count >= 4

    policy = idw.WalkthroughPolicy.from_env(config.installation_docs_walkthrough_env({}))
    runner = idw.CleanRoomWalkthroughRunner(
        policy=policy,
        repo_root=ROOT,
        audit_log_path=tmp_path / "walkthrough-audit.jsonl",
    )

    start = time.monotonic()

    async def _run_temporal() -> dict[str, object]:
        activities = idw.CleanRoomDocWalkthroughActivities(runner)
        async with await WorkflowEnvironment.start_time_skipping() as env:
            async with Worker(
                env.client,
                task_queue="chief-plt",
                workflows=[idw.CleanRoomDocWalkthroughWorkflow],
                activities=[
                    activities.validate_installation_guide_activity,
                    activities.run_clean_room_walkthrough_activity,
                ],
            ):
                return await asyncio.wait_for(
                    env.client.execute_workflow(
                        idw.CleanRoomDocWalkthroughWorkflow.run,
                        {"guide_path": str(GUIDE_PATH)},
                        id=policy.workflow_id_pattern,
                        task_queue="chief-plt",
                    ),
                    timeout=60.0,
                )

    first = asyncio.run(_run_temporal())
    elapsed = time.monotonic() - start
    assert first["ok"] is True, f"walkthrough failed: {first}"
    assert first["health_ready"] is True
    assert first["phases_executed"] == ["bootstrap", "health", "upgrade", "rollback"]
    assert all(step["exit_code"] == 0 for step in first["steps"])
    assert elapsed < 90.0
    assert runner.verify_audit_chain() == []

    # Idempotent second run produces the same green result with zero leaked state
    second = runner.run_guide_file(GUIDE_PATH)
    assert second.ok is True
    assert second.health_ready is True
    assert second.phases_executed == ("bootstrap", "health", "upgrade", "rollback")


def test_drift_between_orchestrator_cli_and_documented_command_fails_ci_naming_outdated_section(
    tmp_path: pathlib.Path,
):
    from orchestrator import config, installation_docs_walkthrough as idw

    assert GUIDE_PATH.is_file(), f"missing operator guide: {GUIDE_PATH}"
    base_guide = GUIDE_PATH.read_text(encoding="utf-8")

    # Introduce CLI flag drift in the Upgrade section without updating the CLI
    drifted_guide = base_guide.replace(
        "--replay-check",
        "--removed-legacy-flag",
        1,
    )
    assert drifted_guide != base_guide

    drifted_path = tmp_path / "drifted-install-guide.md"
    drifted_path.write_text(drifted_guide, encoding="utf-8")

    policy = idw.WalkthroughPolicy.from_env(config.installation_docs_walkthrough_env({}))
    runner = idw.CleanRoomWalkthroughRunner(
        policy=policy,
        repo_root=ROOT,
        audit_log_path=tmp_path / "drift-audit.jsonl",
    )
    res = runner.run_guide_file(drifted_path)
    assert res.ok is False
    assert res.failed_section == "Upgrade"
    assert any(s.exit_code != 0 and s.section == "Upgrade" for s in res.steps)


def test_undocumented_secret_name_or_leaked_literal_fails_hygiene_validation_without_echoing_secret(
    tmp_path: pathlib.Path,
):
    from orchestrator import config, installation_docs_walkthrough as idw

    assert GUIDE_PATH.is_file(), f"missing operator guide: {GUIDE_PATH}"
    base_guide = GUIDE_PATH.read_text(encoding="utf-8")

    # Case 1: Undocumented secret referenced in First run command
    unlisted_secret_guide = base_guide.replace(
        "bootstrap --state-dir $STATE_DIR --dry-run",
        "bootstrap --state-dir $STATE_DIR --dry-run --extra-key $UNLISTED_SHADOW_SECRET",
        1,
    )
    v_secret = idw.validate_installation_guide(unlisted_secret_guide)
    assert v_secret.ok is False
    assert any("First run" in err and "UNLISTED_SHADOW_SECRET" in err for err in v_secret.violations)

    # Case 2: Literal network address leaked in Services section
    ip_leak_guide = base_guide.replace(
        "## Services\n",
        "## Services\nConnect directly to 10.42.9.18:7233 for queue traffic.\n",
        1,
    )
    v_ip = idw.validate_installation_guide(ip_leak_guide)
    assert v_ip.ok is False
    assert any("Services" in err for err in v_ip.violations)
    assert not any("10.42.9.18" in err for err in v_ip.violations)

    # Case 3: Secret token literal leaked in Troubleshooting section -> rejected WITHOUT echoing secret
    synthetic_secret = "ghp_" + "LeakedOperatorToken999111"
    token_leak_guide = base_guide + f"\nDebug note: token={synthetic_secret}\n"
    v_tok = idw.validate_installation_guide(token_leak_guide)
    assert v_tok.ok is False
    assert any("Troubleshooting" in err for err in v_tok.violations)
    assert all(synthetic_secret not in err for err in v_tok.violations)

    # Case 4: Disabled policy fails closed without executing commands
    disabled = idw.WalkthroughPolicy.from_env(
        config.installation_docs_walkthrough_env({"CHIEF_DOCS_WALKTHROUGH_ENABLED": "false"})
    )
    runner_dis = idw.CleanRoomWalkthroughRunner(
        policy=disabled,
        repo_root=ROOT,
        audit_log_path=tmp_path / "disabled-audit.jsonl",
    )
    res_dis = runner_dis.run_guide_file(GUIDE_PATH)
    assert res_dis.ok is False
    assert res_dis.action == "disabled"
    assert res_dis.steps == ()
