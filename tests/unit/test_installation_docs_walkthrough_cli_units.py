"""In-process CLI, hygiene edge-case, and audit-chain unit tests for PLT-223.

Complements the locked RED journey suite `tests/unit/test_installation_docs_walkthrough_units.py`
without editing it.
"""

from __future__ import annotations

import asyncio
import json
import pathlib
import pytest

ROOT = pathlib.Path(__file__).resolve().parents[2]
GUIDE_PATH = ROOT / "docs" / "installation-and-setup.md"


def test_cli_main_bootstrap_health_upgrade_rollback_and_fail_closed_errors(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
):
    from orchestrator import installation_docs_walkthrough as idw

    state_dir = tmp_path / "cli-state"
    state_dir.mkdir(parents=True, exist_ok=True)

    # Clear required env vars -> bootstrap fails closed (rc=2)
    for var in (
        "CHIEF_TEMPORAL_NAMESPACE",
        "CHIEF_KANEO_API_KEY",
        "CHIEF_GITHUB_APP_KEY",
        "CHIEF_AUDIT_HMAC_KEY",
    ):
        monkeypatch.delenv(var, raising=False)

    assert idw.cli_main(["bootstrap", "--state-dir", str(state_dir), "--dry-run"]) == 2
    assert idw.cli_main(["health", "--state-dir", str(state_dir)]) == 3
    assert idw.cli_main(["upgrade", "--state-dir", str(state_dir), "--replay-check"]) == 4
    assert idw.cli_main(["rollback", "--state-dir", str(state_dir), "--dry-run"]) == 5

    # Provide named placeholder secrets & config -> bootstrap, health, upgrade, rollback all return 0
    monkeypatch.setenv("CHIEF_TEMPORAL_NAMESPACE", "default")
    monkeypatch.setenv("CHIEF_KANEO_API_KEY", "placeholder-kaneo-key")
    monkeypatch.setenv("CHIEF_GITHUB_APP_KEY", "placeholder-gh-app-key")
    monkeypatch.setenv("CHIEF_AUDIT_HMAC_KEY", "placeholder-audit-hmac-key")

    assert idw.cli_main(["bootstrap", "--state-dir", str(state_dir), "--dry-run"]) == 0
    assert idw.cli_main(["health", "--state-dir", str(state_dir)]) == 0
    # Upgrade without --replay-check fails closed (rc=4)
    assert idw.cli_main(["upgrade", "--state-dir", str(state_dir)]) == 4
    assert idw.cli_main(["upgrade", "--state-dir", str(state_dir), "--replay-check"]) == 0
    assert idw.cli_main(["rollback", "--state-dir", str(state_dir), "--dry-run"]) == 0

    # Corrupted bootstrap state -> health and rollback fail closed
    (state_dir / "bootstrap.json").write_text(json.dumps({"bootstrapped": False}), encoding="utf-8")
    assert idw.cli_main(["health", "--state-dir", str(state_dir)]) == 3
    assert idw.cli_main(["rollback", "--state-dir", str(state_dir), "--dry-run"]) == 5


def test_walkthrough_hygiene_edge_cases_temporal_hygiene_abort_and_tampered_audit(
    tmp_path: pathlib.Path,
):
    from temporalio.testing import WorkflowEnvironment
    from temporalio.worker import Worker
    from orchestrator import config, installation_docs_walkthrough as idw

    # Missing sections, missing phases, and hardcoded proprietary model name fail closed
    bad_md = "# Incomplete Guide\n\n## Prerequisites\nUse gpt-4o directly.\n"
    res = idw.validate_installation_guide(bad_md)
    assert res.ok is False
    assert any(v.startswith("MISSING_SECTION:") for v in res.violations)
    assert any(v.startswith("MISSING_WALKTHROUGH_PHASE:") for v in res.violations)
    assert any(v.startswith("PROVIDER_MODEL_LOCKIN:") for v in res.violations)

    bad_path = tmp_path / "bad-guide.md"
    bad_path.write_text(bad_md, encoding="utf-8")

    policy = idw.WalkthroughPolicy.from_env(config.installation_docs_walkthrough_env({}))
    audit_path = tmp_path / "audit.jsonl"
    runner = idw.CleanRoomWalkthroughRunner(
        policy=policy,
        repo_root=ROOT,
        audit_log_path=audit_path,
    )

    # Direct runner fails closed on hygiene
    direct_bad = runner.run_guide_file(bad_path)
    assert direct_bad.ok is False
    assert direct_bad.action == "hygiene_failed"

    # Temporal workflow short-circuits on hygiene failure without executing commands
    async def _run_bad_wf() -> dict[str, object]:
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
                        {"guide_path": str(bad_path)},
                        id=policy.workflow_id_pattern + "-bad",
                        task_queue="chief-plt",
                    ),
                    timeout=30.0,
                )

    wf_bad = asyncio.run(_run_bad_wf())
    assert wf_bad["ok"] is False
    assert wf_bad["action"] == "hygiene_failed"
    assert wf_bad["steps"] == []

    # Tampered audit log is detected by verify_audit_chain
    assert runner.verify_audit_chain() == []
    lines = audit_path.read_text(encoding="utf-8").splitlines()
    tampered = json.loads(lines[0])
    tampered["event"] = "tampered_event"
    audit_path.write_text(json.dumps(tampered) + "\n", encoding="utf-8")
    assert runner.verify_audit_chain() != []
