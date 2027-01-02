"""Red-first TDD unit & Temporal time-skipping journey tests for PLT-290:
Agent-host disk emergency: tier 3 cleanup ran (95.0% before -> 93.7% after; runners paused until < 90%).

Trace: PLT-290 / UC-PLT-BACKLOG / PLT-FS-BACKLOG / PLT-F-290
Gherkin: features/backlog/plt_290.feature & tests/acceptance/features/plt/290_agent_host_tier3_disk_emergency.feature
"""

from __future__ import annotations

import asyncio
import json
import os
import pathlib
import time
import pytest

ROOT = pathlib.Path(__file__).resolve().parents[2]
BACKLOG_FEATURE = ROOT / "features" / "backlog" / "plt_290.feature"
PLT_FEATURE = ROOT / "tests" / "acceptance" / "features" / "plt" / "290_agent_host_tier3_disk_emergency.feature"
DOC_PATH = ROOT / "docs" / "adoption" / "plt-290-agent-host-tier3-disk-emergency.md"


def _age_tree(root: pathlib.Path, age_seconds: float) -> None:
    past = time.time() - age_seconds
    for dp, dns, fns in os.walk(root, topdown=False):
        for fn in fns:
            p = pathlib.Path(dp) / fn
            if not p.is_symlink():
                os.utime(p, (past, past))
        for dn in dns:
            p = pathlib.Path(dp) / dn
            if not p.is_symlink():
                os.utime(p, (past, past))
    os.utime(root, (past, past))


def test_plt_290_gherkin_features_parse_without_boilerplate():
    from gherkin.parser import Parser

    for feat_path in (BACKLOG_FEATURE, PLT_FEATURE):
        assert feat_path.is_file(), f"missing Gherkin spec: {feat_path}"
        raw = feat_path.read_text(encoding="utf-8")
        doc = Parser().parse(raw)
        feat = doc["feature"]
        tags = {t["name"] for t in feat["tags"]}
        assert {"@PLT-290", "@UC-PLT-BACKLOG", "@PLT-FS-BACKLOG", "@PLT-F-290", "@mvp-1", "@regression"} <= tags
        scenarios = [c["scenario"]["name"] for c in feat["children"] if "scenario" in c]
        assert len(scenarios) == 4
        assert "is implemented as described" not in raw
        assert "handles that input" not in raw


def test_single_loader_agent_host_disk_emergency_env_defaults_overrides_and_fail_closed():
    from orchestrator import config

    defaults = config.agent_host_disk_emergency_env({})
    assert defaults["enabled"] is True
    assert defaults["card_id"] == "PLT-290"
    assert defaults["tier2_used_pct"] == 88.0
    assert defaults["tier3_used_pct"] == 95.0
    assert defaults["resume_below_pct"] == 90.0
    assert defaults["stale_workspace_hours"] == 2
    assert defaults["stale_steplog_hours"] == 6

    over = config.agent_host_disk_emergency_env(
        {
            "CHIEF_DISK_GC_ENABLED": "false",
            "CHIEF_DISK_GC_TIER2_PCT": "85.0",
            "CHIEF_DISK_GC_TIER3_PCT": "94.0",
            "CHIEF_DISK_GC_RESUME_BELOW_PCT": "89.0",
            "CHIEF_DISK_GC_STALE_WORKSPACE_HOURS": "4",
            "CHIEF_DISK_GC_STALE_STEPLOG_HOURS": "12",
        }
    )
    assert over["enabled"] is False
    assert over["tier2_used_pct"] == 85.0
    assert over["tier3_used_pct"] == 94.0
    assert over["resume_below_pct"] == 89.0
    assert over["stale_workspace_hours"] == 4
    assert over["stale_steplog_hours"] == 12

    for bad_env in (
        {"CHIEF_DISK_GC_ENABLED": "maybe"},
        {"CHIEF_DISK_GC_TIER2_PCT": "abc"},
        {"CHIEF_DISK_GC_TIER2_PCT": "96.0", "CHIEF_DISK_GC_TIER3_PCT": "95.0"},
        {"CHIEF_DISK_GC_RESUME_BELOW_PCT": "95.0", "CHIEF_DISK_GC_TIER3_PCT": "95.0"},
        {"CHIEF_DISK_GC_STALE_WORKSPACE_HOURS": "0"},
        {"CHIEF_DISK_GC_STALE_STEPLOG_HOURS": "-3"},
    ):
        with pytest.raises(config.ConfigError):
            config.agent_host_disk_emergency_env(bad_env)


def test_tier3_emergency_95_to_93_7_pauses_runners_deduplicates_notice_and_resumes_below_90_in_temporal(
    tmp_path: pathlib.Path,
):
    from temporalio.testing import WorkflowEnvironment
    from temporalio.worker import Worker
    from orchestrator import config, disk_emergency_gc as deg

    policy = deg.DiskEmergencyPolicy.from_env(config.agent_host_disk_emergency_env({}))
    state_dir = tmp_path / "gc-state"
    ws_root = tmp_path / "agy-workspaces"
    brain_root = tmp_path / "cli-brain"
    temp_root = tmp_path / "tmp-root"
    for d in (state_dir, ws_root, brain_root, temp_root):
        d.mkdir(parents=True, exist_ok=True)

    # Readings sequence across 3 sweeps:
    # Sweep 1: 95.0% before -> 93.7% after (exact PLT-290 emergency! Stays paused, 1 notice)
    # Sweep 2: 93.7% before -> 92.4% after (still >= 90%, stays paused, 0 duplicate notices!)
    # Sweep 3: 88.5% before -> 87.5% after (< 90%, releases pause & dispatch-hold, resets episode!)
    readings = iter([95.0, 93.7, 93.7, 92.4, 88.5, 87.5])
    notices: list[str] = []

    engine = deg.DiskEmergencyGcEngine(
        policy=policy,
        state_dir=state_dir,
        workspaces_root=ws_root,
        cli_brain_root=brain_root,
        temp_root=temp_root,
        audit_log_path=state_dir / "audit.jsonl",
        disk_pct_probe=lambda: next(readings),
        open_paths_probe=lambda: set(),
        workspace_saved_probe=lambda _p: True,
        notice_sink=notices.append,
    )

    async def _run_three_sweeps():
        activities = deg.DiskEmergencyActivities(engine)
        async with await WorkflowEnvironment.start_time_skipping() as env:
            async with Worker(
                env.client,
                task_queue="chief-plt",
                workflows=[deg.AgentHostDiskEmergencyWorkflow],
                activities=[activities.run_disk_emergency_sweep],
            ):
                r1 = await asyncio.wait_for(
                    env.client.execute_workflow(
                        deg.AgentHostDiskEmergencyWorkflow.run,
                        {"dry_run": False},
                        id="plt-290-sweep-1",
                        task_queue="chief-plt",
                    ),
                    timeout=30.0,
                )
                assert (state_dir / "runner-paused").is_file()
                assert (state_dir / "dispatch-hold").is_file()
                r2 = await asyncio.wait_for(
                    env.client.execute_workflow(
                        deg.AgentHostDiskEmergencyWorkflow.run,
                        {"dry_run": False},
                        id="plt-290-sweep-2",
                        task_queue="chief-plt",
                    ),
                    timeout=30.0,
                )
                assert (state_dir / "runner-paused").is_file()
                r3 = await asyncio.wait_for(
                    env.client.execute_workflow(
                        deg.AgentHostDiskEmergencyWorkflow.run,
                        {"dry_run": False},
                        id="plt-290-sweep-3",
                        task_queue="chief-plt",
                    ),
                    timeout=30.0,
                )
                return r1, r2, r3

    r1, r2, r3 = asyncio.run(_run_three_sweeps())
    assert r1["tier"] == 3
    assert r1["disk_used_pct_before"] == 95.0
    assert r1["disk_used_pct_after"] == 93.7
    assert r1["paused"] is True
    assert r1["resumed"] is False
    assert r1["notice_sent"] is True
    assert notices == [
        "Tier 3 emergency cleanup ran on the agent-host. Disk used 95.0% before, 93.7% after. Runners paused until below 90%."
    ]

    # Repeat high-disk sweep in the same episode sends ZERO duplicate Kaneo cards
    assert r2["paused"] is True
    assert r2["notice_sent"] is False
    assert len(notices) == 1

    # Recovery sweep below 90.0% releases pause & dispatch-hold and resets latch
    assert r3["paused"] is False
    assert r3["resumed"] is True
    assert not (state_dir / "runner-paused").exists()
    assert not (state_dir / "dispatch-hold").exists()
    assert engine.verify_audit_chain() == []


def test_reclaimers_clean_finished_workspaces_and_step_logs_auto_resume_and_protect_active_dirty_and_dossier(
    tmp_path: pathlib.Path,
):
    from orchestrator import config, disk_emergency_gc as deg

    policy = deg.DiskEmergencyPolicy.from_env(config.agent_host_disk_emergency_env({}))
    state_dir = tmp_path / "state"
    ws_root = tmp_path / "agy-workspaces"
    brain_root = tmp_path / "cli-brain"
    temp_root = tmp_path / "tmp-root"
    for d in (state_dir, ws_root, brain_root, temp_root):
        d.mkdir(parents=True, exist_ok=True)

    # 1. Finished & saved isolated workspace -> reclaimed completely
    finished_clean = ws_root / "PLT" / "run-clean1"
    (finished_clean / "repo" / ".git").mkdir(parents=True)
    (finished_clean / "repo" / "artifact.bin").write_bytes(b"x" * 4096)
    (finished_clean / ".isolated-dispatch.json").write_text(
        json.dumps({"finished": True, "workspace": str(finished_clean / "repo")}),
        encoding="utf-8",
    )
    _age_tree(ws_root / "PLT" / "run-clean1", 4 * 3600)

    # 2. Finished & UNPUBLISHED isolated workspace -> repo preserved, only regenerable .pytest_cache stripped!
    finished_dirty = ws_root / "PLT" / "run-dirty2"
    (finished_dirty / "repo" / ".git").mkdir(parents=True)
    (finished_dirty / "repo" / "unpublished.py").write_text("x = 1\n", encoding="utf-8")
    (finished_dirty / "repo" / ".pytest_cache").mkdir(parents=True)
    (finished_dirty / "repo" / ".pytest_cache" / "blob").write_bytes(b"y" * 2048)
    (finished_dirty / ".isolated-dispatch.json").write_text(
        json.dumps({"finished": True, "workspace": str(finished_dirty / "repo")}),
        encoding="utf-8",
    )
    _age_tree(ws_root / "PLT" / "run-dirty2", 4 * 3600)

    # 3. Active open-FD workspace -> untouched!
    active_ws = ws_root / "PLT" / "run-active3"
    (active_ws / "repo" / ".git").mkdir(parents=True)
    (active_ws / ".isolated-dispatch.json").write_text(
        json.dumps({"finished": True, "workspace": str(active_ws / "repo")}),
        encoding="utf-8",
    )
    _age_tree(active_ws, 4 * 3600)

    # 4. Protected-name directory -> untouched!
    protected_ws = ws_root / "PLT" / "run-backup-keep"
    (protected_ws / "data").mkdir(parents=True)
    (protected_ws / ".isolated-dispatch.json").write_text(json.dumps({"finished": True}), encoding="utf-8")
    _age_tree(protected_ws, 4 * 3600)

    # 5. Stale CLI .system_generated step output reclaimed, but transcript_full.jsonl preserved!
    conv_dir = brain_root / "conv-1" / ".system_generated"
    (conv_dir / "steps" / "10").mkdir(parents=True)
    (conv_dir / "steps" / "10" / "output.txt").write_bytes(b"z" * 8192)
    (conv_dir / "logs").mkdir(parents=True)
    transcript = conv_dir / "logs" / "transcript_full.jsonl"
    transcript.write_text('{"step_index":1}\n', encoding="utf-8")
    _age_tree(brain_root / "conv-1", 10 * 3600)

    # Disk drops from 95.5% before cleanup to 86.2% after cleanup -> auto-resumes immediately!
    readings = iter([95.5, 86.2])
    notices: list[str] = []
    engine = deg.DiskEmergencyGcEngine(
        policy=policy,
        state_dir=state_dir,
        workspaces_root=ws_root,
        cli_brain_root=brain_root,
        temp_root=temp_root,
        audit_log_path=state_dir / "audit.jsonl",
        disk_pct_probe=lambda: next(readings),
        open_paths_probe=lambda: {str(active_ws.resolve())},
        workspace_saved_probe=lambda p: "run-clean1" in str(p),
        notice_sink=notices.append,
    )

    res = engine.run_sweep(dry_run=False)
    assert res.ok is True
    assert res.tier == 3
    assert res.disk_used_pct_before == 95.5
    assert res.disk_used_pct_after == 86.2
    # Post-cleanup auto-resume!
    assert res.paused is False
    assert res.resumed is True
    assert not (state_dir / "runner-paused").exists()
    assert not (state_dir / "dispatch-hold").exists()

    # Verify exact filesystem safety invariants
    assert not finished_clean.exists(), "clean finished isolated workspace should be reclaimed"
    assert (finished_dirty / "repo" / "unpublished.py").is_file(), "unpublished work MUST be preserved"
    assert not (finished_dirty / "repo" / ".pytest_cache").exists(), "regenerable cache inside dirty ws should be stripped"
    assert active_ws.is_dir(), "open-FD workspace MUST NOT be deleted"
    assert protected_ws.is_dir(), "protected-name directory MUST NOT be deleted"
    assert not (conv_dir / "steps" / "10" / "output.txt").exists(), "stale CLI step output should be reclaimed"
    assert transcript.is_file(), "transcript_full.jsonl MUST be preserved"
    assert res.freed_bytes_by_category["isolated_workspaces_reclaimed"] >= 4096
    assert res.freed_bytes_by_category["isolated_workspace_caches_reclaimed"] >= 2048
    assert res.freed_bytes_by_category["cli_system_logs_reclaimed"] >= 8192

    # Edge cases: unfinished/missing/corrupt metadata, recent workspace, symlink escape, Tier 1, disabled, tampered audit
    recent_ws = ws_root / "PLT" / "run-recent4"
    (recent_ws / "repo").mkdir(parents=True)
    (recent_ws / ".isolated-dispatch.json").write_text(json.dumps({"finished": True}), encoding="utf-8")

    unfinished_ws = ws_root / "PLT" / "run-unfin5"
    (unfinished_ws / "repo").mkdir(parents=True)
    (unfinished_ws / ".isolated-dispatch.json").write_text(json.dumps({"finished": False}), encoding="utf-8")
    _age_tree(unfinished_ws, 4 * 3600)

    nometa_ws = ws_root / "PLT" / "run-nometa6"
    (nometa_ws / "repo").mkdir(parents=True)
    _age_tree(nometa_ws, 4 * 3600)

    corrupt_ws = ws_root / "PLT" / "run-corrupt7"
    (corrupt_ws / "repo").mkdir(parents=True)
    (corrupt_ws / ".isolated-dispatch.json").write_text("{not-json", encoding="utf-8")
    _age_tree(corrupt_ws, 4 * 3600)

    outside_dir = tmp_path / "outside-target"
    outside_dir.mkdir()
    (ws_root / "PLT" / "run-symlink8").symlink_to(outside_dir)

    tier2_readings = iter([90.0, 89.5])
    engine_t2 = deg.DiskEmergencyGcEngine(
        policy=policy,
        state_dir=state_dir,
        workspaces_root=ws_root,
        cli_brain_root=brain_root,
        temp_root=temp_root,
        audit_log_path=state_dir / "audit.jsonl",
        disk_pct_probe=lambda: next(tier2_readings),
        open_paths_probe=lambda: set(),
        workspace_saved_probe=lambda _p: True,
    )
    res_t2 = engine_t2.run_sweep(dry_run=True)
    assert res_t2.tier == 2
    assert res_t2.skipped_by_reason.get("workspace_too_recent", 0) >= 1
    assert res_t2.skipped_by_reason.get("dispatch_unfinished", 0) >= 1
    assert res_t2.skipped_by_reason.get("missing_dispatch_meta", 0) >= 1
    assert res_t2.skipped_by_reason.get("corrupt_dispatch_meta", 0) >= 1
    assert res_t2.skipped_by_reason.get("unsafe_symlink_or_escape", 0) >= 1

    # Tier 1 (< 88%) & disabled policy
    t1_engine = deg.DiskEmergencyGcEngine(
        policy=policy,
        state_dir=state_dir,
        workspaces_root=ws_root,
        cli_brain_root=brain_root,
        temp_root=temp_root,
        audit_log_path=state_dir / "audit.jsonl",
        disk_pct_probe=lambda: 70.0,
        open_paths_probe=lambda: set(),
        workspace_saved_probe=lambda _p: True,
    )
    assert t1_engine.run_sweep().tier == 1

    dis_policy = deg.DiskEmergencyPolicy.from_env(
        config.agent_host_disk_emergency_env({"CHIEF_DISK_GC_ENABLED": "false"})
    )
    dis_engine = deg.DiskEmergencyGcEngine(
        policy=dis_policy,
        state_dir=state_dir,
        workspaces_root=ws_root,
        cli_brain_root=brain_root,
        temp_root=temp_root,
        audit_log_path=state_dir / "audit.jsonl",
        disk_pct_probe=lambda: 96.0,
        open_paths_probe=lambda: set(),
        workspace_saved_probe=lambda _p: True,
    )
    assert dis_engine.run_sweep().ok is False

    # Tampered audit chain detected
    audit_lines = (state_dir / "audit.jsonl").read_text(encoding="utf-8").splitlines()
    bad_entry = json.loads(audit_lines[0])
    bad_entry["event"] = "tampered"
    (state_dir / "audit.jsonl").write_text(json.dumps(bad_entry) + "\n", encoding="utf-8")
    assert engine.verify_audit_chain() != []

    # Canonical dossier completeness & strict anonymity
    assert DOC_PATH.is_file(), f"missing canonical PLT-290 dossier: {DOC_PATH}"
    doc_text = DOC_PATH.read_text(encoding="utf-8")
    assert deg.validate_disk_emergency_dossier_markdown(doc_text) == []
    assert deg.validate_disk_emergency_dossier_markdown("# Incomplete\n") != []
    assert any(
        "anonymity" in err
        for err in deg.validate_disk_emergency_dossier_markdown(doc_text + "\nEmail: leak@gmail.com\n")
    )
