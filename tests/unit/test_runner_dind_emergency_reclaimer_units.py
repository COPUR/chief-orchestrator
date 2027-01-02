"""Red-first TDD unit & Temporal time-skipping journey tests for PLT-292:
Agent-host disk emergency: tier 3 cleanup ran (95.6% before -> 94.3% after; runners paused until < 90%).

Trace: PLT-292 / UC-PLT-BACKLOG / PLT-FS-BACKLOG / PLT-F-292
Gherkin: features/backlog/plt_292.feature &
         tests/acceptance/features/plt/292_runner_dind_emergency_and_incident_coalescing.feature
"""

from __future__ import annotations

import asyncio
import json
import pathlib
import pytest

ROOT = pathlib.Path(__file__).resolve().parents[2]
BACKLOG_FEATURE = ROOT / "features" / "backlog" / "plt_292.feature"
PLT_FEATURE = (
    ROOT / "tests" / "acceptance" / "features" / "plt" / "292_runner_dind_emergency_and_incident_coalescing.feature"
)
DOC_PATH = ROOT / "docs" / "adoption" / "plt-292-runner-dind-and-emergency-coalescing.md"


def test_plt_292_gherkin_features_parse_without_boilerplate():
    from gherkin.parser import Parser

    for feat_path in (BACKLOG_FEATURE, PLT_FEATURE):
        assert feat_path.is_file(), f"missing Gherkin spec: {feat_path}"
        raw = feat_path.read_text(encoding="utf-8")
        doc = Parser().parse(raw)
        feat = doc["feature"]
        tags = {t["name"] for t in feat["tags"]}
        assert {"@PLT-292", "@UC-PLT-BACKLOG", "@PLT-FS-BACKLOG", "@PLT-F-292", "@mvp-1", "@regression"} <= tags
        scenarios = [c["scenario"]["name"] for c in feat["children"] if "scenario" in c]
        assert len(scenarios) == 4
        assert "is implemented as described" not in raw
        assert "handles that input" not in raw


def test_single_loader_runner_dind_emergency_env_defaults_overrides_and_fail_closed():
    from orchestrator import config

    defaults = config.runner_dind_emergency_env({})
    assert defaults["enabled"] is True
    assert defaults["card_id"] == "PLT-292"
    assert defaults["runner_prefix"] == "copur-runner-"
    assert defaults["tier3_used_pct"] == 95.0
    assert defaults["resume_below_pct"] == 90.0
    assert defaults["stopped_container_min_age_minutes"] == 30

    over = config.runner_dind_emergency_env(
        {
            "CHIEF_RUNNER_DIND_GC_ENABLED": "false",
            "CHIEF_RUNNER_DIND_PREFIX": "ci-runner-",
            "CHIEF_RUNNER_DIND_TIER3_PCT": "94.5",
            "CHIEF_RUNNER_DIND_RESUME_PCT": "89.5",
            "CHIEF_RUNNER_DIND_STOPPED_AGE_MIN": "60",
        }
    )
    assert over["enabled"] is False
    assert over["runner_prefix"] == "ci-runner-"
    assert over["tier3_used_pct"] == 94.5
    assert over["resume_below_pct"] == 89.5
    assert over["stopped_container_min_age_minutes"] == 60

    for bad_env in (
        {"CHIEF_RUNNER_DIND_GC_ENABLED": "maybe"},
        {"CHIEF_RUNNER_DIND_PREFIX": "BAD PREFIX!"},
        {"CHIEF_RUNNER_DIND_TIER3_PCT": "abc"},
        {"CHIEF_RUNNER_DIND_RESUME_PCT": "95.0", "CHIEF_RUNNER_DIND_TIER3_PCT": "95.0"},
        {"CHIEF_RUNNER_DIND_STOPPED_AGE_MIN": "0"},
    ):
        with pytest.raises(config.ConfigError):
            config.runner_dind_emergency_env(bad_env)


def test_repeat_tier3_95_6_to_94_3_coalesces_incident_blocks_dispatch_prunes_idle_dind_and_resumes_below_90(
    tmp_path: pathlib.Path,
):
    from temporalio.testing import WorkflowEnvironment
    from temporalio.worker import Worker
    from orchestrator import config, runner_dind_emergency_reclaimer as rde

    policy = rde.RunnerDindEmergencyPolicy.from_env(config.runner_dind_emergency_env({}))
    state_dir = tmp_path / "dind-state"
    state_dir.mkdir(parents=True, exist_ok=True)

    executed_cmds: list[list[str]] = []

    def fake_docker_runner(cmd: list[str]) -> tuple[int, str, str]:
        executed_cmds.append(list(cmd))
        # List containers (`docker ps -a --format {{json .}}`)
        if cmd[:3] == ["docker", "ps", "-a"]:
            rows = [
                {"Names": "copur-runner-plt-1", "State": "running", "AgeMinutes": 240},
                {"Names": "copur-runner-den-1", "State": "running", "AgeMinutes": 240},
                {"Names": "ephemeral-test-job-old", "State": "exited", "AgeMinutes": 90},
                {"Names": "ephemeral-test-job-recent", "State": "exited", "AgeMinutes": 5},
                {"Names": "kaneo-postgres-1", "State": "exited", "AgeMinutes": 180},
            ]
            return 0, "\n".join(json.dumps(r) for r in rows), ""
        # Inspect runner process table: plt-1 is idle (Listener only), den-1 is busy (Runner.Worker)
        if cmd[:2] == ["docker", "top"]:
            cname = cmd[2]
            if cname == "copur-runner-plt-1":
                return 0, "101 Runner.Listener /actions-runner/bin/Runner.Listener\n", ""
            return 0, "201 Runner.Listener\n202 Runner.Worker\n", ""
        # Inner `docker ps -q`: idle on plt-1
        if cmd[:5] == ["docker", "exec", "copur-runner-plt-1", "docker", "ps"]:
            return 0, "", ""
        # Inner builder/image prune on idle plt-1
        if cmd[:3] == ["docker", "exec", "copur-runner-plt-1"]:
            return 0, "Total reclaimed space: 1.4GB\n", ""
        # Removing old exited non-protected container
        if cmd[:2] == ["docker", "rm"]:
            return 0, cmd[-1] + "\n", ""
        return 0, "", ""

    # Sweep 1: 95.0% -> 93.7% (opens episode #1, 1 card created)
    # Sweep 2: 95.6% -> 94.3% (exact PLT-292 reading! Appends to episode #1, 0 duplicate cards, dispatch blocked)
    # Sweep 3: 89.2% -> 88.4% (< 90.0%, closes episode #1, unblocks dispatch!)
    readings = iter([95.0, 93.7, 95.6, 94.3, 89.2, 88.4])
    created_cards: list[dict[str, str]] = []

    reclaimer = rde.RunnerDindEmergencyReclaimer(
        policy=policy,
        state_dir=state_dir,
        audit_log_path=state_dir / "audit.jsonl",
        disk_pct_probe=lambda: next(readings),
        docker_runner=fake_docker_runner,
        card_creator=lambda title, desc: created_cards.append({"title": title, "description": desc}),
    )

    async def _run_temporal_episode():
        activities = rde.RunnerDindEmergencyActivities(reclaimer)
        async with await WorkflowEnvironment.start_time_skipping() as env:
            async with Worker(
                env.client,
                task_queue="chief-plt",
                workflows=[rde.RunnerDindEmergencyWorkflow],
                activities=[activities.run_runner_dind_emergency_sweep],
            ):
                s1 = await asyncio.wait_for(
                    env.client.execute_workflow(
                        rde.RunnerDindEmergencyWorkflow.run,
                        {"dry_run": False},
                        id="plt-292-sweep-1",
                        task_queue="chief-plt",
                    ),
                    timeout=30.0,
                )
                assert reclaimer.check_dispatch_allowed()["allowed"] is False
                s2 = await asyncio.wait_for(
                    env.client.execute_workflow(
                        rde.RunnerDindEmergencyWorkflow.run,
                        {"dry_run": False},
                        id="plt-292-sweep-2",
                        task_queue="chief-plt",
                    ),
                    timeout=30.0,
                )
                assert reclaimer.check_dispatch_allowed()["allowed"] is False
                s3 = await asyncio.wait_for(
                    env.client.execute_workflow(
                        rde.RunnerDindEmergencyWorkflow.run,
                        {"dry_run": False},
                        id="plt-292-sweep-3",
                        task_queue="chief-plt",
                    ),
                    timeout=30.0,
                )
                assert reclaimer.check_dispatch_allowed()["allowed"] is True
                return s1, s2, s3

    s1, s2, s3 = asyncio.run(_run_temporal_episode())
    assert s1["paused"] is True and s1["card_created"] is True
    assert s2["disk_used_pct_before"] == 95.6
    assert s2["disk_used_pct_after"] == 94.3
    assert s2["paused"] is True
    assert s2["card_created"] is False
    assert s2["coalesced_readings_count"] == 2
    assert len(created_cards) == 1

    # Verify idle runner copur-runner-plt-1 was pruned, busy copur-runner-den-1 was NOT pruned,
    # old non-protected container was removed, protected kaneo-postgres-1 and all volumes were NEVER touched!
    assert any(c[:5] == ["docker", "exec", "copur-runner-plt-1", "docker", "builder"] for c in executed_cmds)
    assert any(c[:5] == ["docker", "exec", "copur-runner-plt-1", "docker", "image"] for c in executed_cmds)
    assert not any("copur-runner-den-1" in c and "prune" in c for c in executed_cmds)
    assert ["docker", "rm", "ephemeral-test-job-old"] in executed_cmds
    assert ["docker", "rm", "ephemeral-test-job-recent"] not in executed_cmds
    assert not any("kaneo-postgres-1" in c for c in executed_cmds)
    assert not any("volume" in c for c in executed_cmds)

    # Recovery sweep below 90.0% unpaused runners and closed episode
    assert s3["paused"] is False and s3["resumed"] is True
    assert reclaimer.verify_audit_chain() == []


def test_mid_prune_busy_abort_disabled_policy_tampered_audit_and_dossier_anonymity(
    tmp_path: pathlib.Path,
):
    from orchestrator import config, runner_dind_emergency_reclaimer as rde

    policy = rde.RunnerDindEmergencyPolicy.from_env(config.runner_dind_emergency_env({}))
    state_dir = tmp_path / "race-state"
    state_dir.mkdir(parents=True, exist_ok=True)

    top_calls = 0
    prune_calls = 0

    def race_docker_runner(cmd: list[str]) -> tuple[int, str, str]:
        nonlocal top_calls, prune_calls
        if cmd[:3] == ["docker", "ps", "-a"]:
            return 0, json.dumps({"Names": "copur-runner-plt-2", "State": "running", "AgeMinutes": 100}), ""
        if cmd[:2] == ["docker", "top"]:
            top_calls += 1
            # Idle on initial scan, becomes busy on pre-prune recheck!
            if top_calls == 1:
                return 0, "101 Runner.Listener\n", ""
            return 0, "101 Runner.Listener\n102 Runner.Worker\n", ""
        if cmd[:5] == ["docker", "exec", "copur-runner-plt-2", "docker", "ps"]:
            return 0, "", ""
        if "prune" in cmd:
            prune_calls += 1
        return 0, "", ""

    readings = iter([95.6, 94.3])
    reclaimer = rde.RunnerDindEmergencyReclaimer(
        policy=policy,
        state_dir=state_dir,
        audit_log_path=state_dir / "audit.jsonl",
        disk_pct_probe=lambda: next(readings),
        docker_runner=race_docker_runner,
    )
    res = reclaimer.run_sweep(dry_run=False)
    assert res.ok is True
    assert prune_calls == 0
    assert "copur-runner-plt-2" in res.aborted_busy_runners

    # Disabled policy fails closed without running docker commands
    dis_policy = rde.RunnerDindEmergencyPolicy.from_env(
        config.runner_dind_emergency_env({"CHIEF_RUNNER_DIND_GC_ENABLED": "false"})
    )
    dis_reclaimer = rde.RunnerDindEmergencyReclaimer(
        policy=dis_policy,
        state_dir=state_dir,
        audit_log_path=state_dir / "audit.jsonl",
        disk_pct_probe=lambda: 96.0,
        docker_runner=lambda _c: pytest.fail("disabled policy must not invoke docker"),
    )
    assert dis_reclaimer.run_sweep().ok is False

    # Tampered audit chain detected
    lines = (state_dir / "audit.jsonl").read_text(encoding="utf-8").splitlines()
    bad = json.loads(lines[0])
    bad["event"] = "tampered"
    (state_dir / "audit.jsonl").write_text(json.dumps(bad) + "\n", encoding="utf-8")
    assert reclaimer.verify_audit_chain() != []

    # Canonical dossier completeness & strict anonymity
    assert DOC_PATH.is_file(), f"missing canonical PLT-292 dossier: {DOC_PATH}"
    doc_text = DOC_PATH.read_text(encoding="utf-8")
    assert rde.validate_runner_dind_dossier_markdown(doc_text) == []
    assert rde.validate_runner_dind_dossier_markdown("# Incomplete\n") != []
    assert any(
        "anonymity" in err
        for err in rde.validate_runner_dind_dossier_markdown(doc_text + "\nEmail: leak@gmail.com\n")
    )
