"""Red-first TDD unit & Temporal time-skipping journey tests for PLT-802:
Agent-host disk emergency: tier 3 cleanup ran (95.4% before -> 90.7% after; runners paused until < 90%).

Trace: PLT-802 / UC-PLT-BACKLOG / PLT-FS-BACKLOG / PLT-F-802
Gherkin: features/backlog/plt_802.feature & tests/acceptance/features/plt/802_tier3_isolated_workspace_dispatch_parity.feature
"""

from __future__ import annotations

import asyncio
import importlib.util
import json
import os
import pathlib
import subprocess
import time
import pytest

ROOT = pathlib.Path(__file__).resolve().parents[2]
BACKLOG_FEATURE = ROOT / "features" / "backlog" / "plt_802.feature"
PLT_FEATURE = ROOT / "tests" / "acceptance" / "features" / "plt" / "802_tier3_isolated_workspace_dispatch_parity.feature"
DOC_PATH = ROOT / "docs" / "adoption" / "plt-802-tier3-workspace-dispatch-parity.md"


def _load_isolated_helper():
    spec = importlib.util.spec_from_file_location(
        "agy_isolated_workspace_plt802", ROOT / "deploy" / "vm" / "agy_isolated_workspace.py"
    )
    mod = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    spec.loader.exec_module(mod)
    return mod


def _git(repo: pathlib.Path, *args: str) -> str:
    return subprocess.run(
        [
            "git",
            "--no-optional-locks",
            "-C",
            str(repo),
            "-c",
            "user.name=pilot-bot",
            "-c",
            "user.email=pilot-bot@example.invalid",
            "-c",
            "commit.gpgsign=false",
            *args,
        ],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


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


def test_plt_802_gherkin_features_parse_without_boilerplate():
    from gherkin.parser import Parser

    for feat_path in (BACKLOG_FEATURE, PLT_FEATURE):
        assert feat_path.is_file(), f"missing Gherkin spec: {feat_path}"
        raw = feat_path.read_text(encoding="utf-8")
        doc = Parser().parse(raw)
        feat = doc["feature"]
        tags = {t["name"] for t in feat["tags"]}
        assert {"@PLT-802", "@UC-PLT-BACKLOG", "@PLT-FS-BACKLOG", "@PLT-F-802", "@mvp-1", "@regression"} <= tags
        scenarios = [c["scenario"]["name"] for c in feat["children"] if "scenario" in c]
        assert len(scenarios) == 4
        assert "is implemented as described" not in raw
        assert "handles that input" not in raw


def test_single_loader_tier3_workspace_parity_env_defaults_overrides_and_fail_closed():
    from orchestrator import config

    defaults = config.agent_host_disk_emergency_env({})
    assert defaults["enabled"] is True
    assert defaults["tier3_used_pct"] == 95.0
    assert defaults["resume_below_pct"] == 90.0
    assert defaults["tier3_stale_workspace_minutes"] == 15
    assert defaults["sync_remote_before_reclaim"] is True

    over = config.agent_host_disk_emergency_env(
        {
            "CHIEF_DISK_GC_TIER3_STALE_WORKSPACE_MINUTES": "5",
            "CHIEF_DISK_GC_SYNC_REMOTE_BEFORE_RECLAIM": "false",
        }
    )
    assert over["tier3_stale_workspace_minutes"] == 5
    assert over["sync_remote_before_reclaim"] is False

    for bad_env in (
        {"CHIEF_DISK_GC_TIER3_STALE_WORKSPACE_MINUTES": "0"},
        {"CHIEF_DISK_GC_TIER3_STALE_WORKSPACE_MINUTES": "2000"},
        {"CHIEF_DISK_GC_SYNC_REMOTE_BEFORE_RECLAIM": "maybe"},
    ):
        with pytest.raises(config.ConfigError):
            config.agent_host_disk_emergency_env(bad_env)


def test_tier3_95_4_reclaims_real_dispatch_json_workspaces_with_ephemeral_artifacts_and_upstream_branch_in_temporal(
    tmp_path: pathlib.Path,
):
    from temporalio.testing import WorkflowEnvironment
    from temporalio.worker import Worker
    from orchestrator import config, disk_emergency_gc as deg

    # Build a bare upstream repo where feat/plt_task was pushed (and main moved forward)
    seed = tmp_path / "seed"
    seed.mkdir()
    _git(seed, "init", "-q", "-b", "main")
    (seed / "app.py").write_text("v = 1\n", encoding="utf-8")
    _git(seed, "add", ".")
    _git(seed, "commit", "-qm", "init")
    base_sha = _git(seed, "rev-parse", "HEAD")

    upstream = tmp_path / "upstream.git"
    subprocess.run(["git", "clone", "-q", "--bare", str(seed), str(upstream)], check=True)

    state_dir = tmp_path / "gc-state"
    ws_root = tmp_path / "agy-workspaces"
    brain_root = tmp_path / "cli-brain"
    temp_root = tmp_path / "tmp-root"
    for d in (state_dir, ws_root, brain_root, temp_root):
        d.mkdir(parents=True, exist_ok=True)

    # Create a real isolated run workspace carrying `dispatch.json` (NOT `.isolated-dispatch.json`)!
    run_published = ws_root / "PLT" / "run-pub802"
    clone_repo = run_published / "chief-orchestrator"
    run_published.mkdir(parents=True)
    subprocess.run(["git", "clone", "-q", str(upstream), str(clone_repo)], check=True)
    _git(clone_repo, "checkout", "-qb", "feat/plt_task")
    (clone_repo / "feature.py").write_text("ok = True\n", encoding="utf-8")
    _git(clone_repo, "add", "feature.py")
    _git(clone_repo, "commit", "-qm", "feat commit")
    feat_sha = _git(clone_repo, "rev-parse", "HEAD")

    # Push feat/plt_task to upstream FROM ANOTHER CLONE so clone_repo's own remote-tracking ref is stale!
    pusher = tmp_path / "pusher"
    subprocess.run(["git", "clone", "-q", str(upstream), str(pusher)], check=True)
    _git(pusher, "fetch", "-q", str(clone_repo), "feat/plt_task:feat/plt_task")
    _git(pusher, "push", "-q", "origin", "feat/plt_task")
    assert feat_sha == _git(pusher, "rev-parse", "feat/plt_task")

    # Leave regenerable test artifacts (`.coverage`, `.workdir.json`, `__pycache__`) in clone_repo!
    (clone_repo / ".coverage").write_bytes(b"c" * 4096)
    (clone_repo / ".workdir.json").write_text('{"ok":true}\n', encoding="utf-8")
    (clone_repo / "src" / "__pycache__").mkdir(parents=True)
    (clone_repo / "src" / "__pycache__" / "mod.cpython-312.pyc").write_bytes(b"p" * 2048)

    (run_published / "dispatch.json").write_text(
        json.dumps(
            {
                "family": "PLT",
                "card": "PLT-800",
                "workspace": str(clone_repo),
                "run": str(run_published),
                "branch": "feat/plt_task",
                "initial": {"HEAD": base_sha, "refs/heads/main": base_sha},
                "finished": True,
                "default_branch": "main",
            }
        ),
        encoding="utf-8",
    )
    # Aged 25 minutes (> 15-minute Tier 3 threshold, < old 60-minute threshold!)
    _age_tree(run_published, 25 * 60)

    # Second workspace with genuinely UNPUBLISHED source edits + `.coverage` -> preserved, only regenerable stripped!
    run_unpublished = ws_root / "PLT" / "run-unpub802"
    unpub_repo = run_unpublished / "chief-orchestrator"
    run_unpublished.mkdir(parents=True)
    subprocess.run(["git", "clone", "-q", str(upstream), str(unpub_repo)], check=True)
    _git(unpub_repo, "checkout", "-qb", "feat/unpub")
    (unpub_repo / "app.py").write_text("v = 2  # unpublished edit\n", encoding="utf-8")
    (unpub_repo / ".coverage").write_bytes(b"d" * 4096)
    (run_unpublished / "dispatch.json").write_text(
        json.dumps(
            {
                "family": "PLT",
                "card": "PLT-801",
                "workspace": str(unpub_repo),
                "run": str(run_unpublished),
                "branch": "feat/unpub",
                "initial": {"HEAD": base_sha, "refs/heads/main": base_sha},
                "finished": True,
                "default_branch": "main",
            }
        ),
        encoding="utf-8",
    )
    _age_tree(run_unpublished, 25 * 60)

    policy = deg.DiskEmergencyPolicy.from_env(config.agent_host_disk_emergency_env({}))
    # Sweep 1: 95.4% -> 90.7% (exact PLT-802 card scenario while unpublished heavy work holds disk at 90.7% >= 90%)
    # Sweep 2: repeat 90.7% -> 90.7% (idempotent, zero duplicate notices!)
    # Sweep 3: 90.7% -> 87.9% (< 90%, auto-resumes runners!)
    readings = iter([95.4, 90.7, 90.7, 90.7, 90.7, 87.9])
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
        notice_sink=notices.append,
    )

    async def _execute_sweeps():
        activities = deg.DiskEmergencyActivities(engine)
        async with await WorkflowEnvironment.start_time_skipping() as env:
            async with Worker(
                env.client,
                task_queue="chief-plt",
                workflows=[deg.AgentHostDiskEmergencyWorkflow],
                activities=[activities.run_disk_emergency_sweep],
            ):
                s1 = await asyncio.wait_for(
                    env.client.execute_workflow(
                        deg.AgentHostDiskEmergencyWorkflow.run,
                        {"dry_run": False},
                        id="plt-802-sweep-1",
                        task_queue="chief-plt",
                    ),
                    timeout=30.0,
                )
                assert (state_dir / "runner-paused").is_file()
                s2 = await asyncio.wait_for(
                    env.client.execute_workflow(
                        deg.AgentHostDiskEmergencyWorkflow.run,
                        {"dry_run": False},
                        id="plt-802-sweep-2",
                        task_queue="chief-plt",
                    ),
                    timeout=30.0,
                )
                s3 = await asyncio.wait_for(
                    env.client.execute_workflow(
                        deg.AgentHostDiskEmergencyWorkflow.run,
                        {"dry_run": False},
                        id="plt-802-sweep-3",
                        task_queue="chief-plt",
                    ),
                    timeout=30.0,
                )
                return s1, s2, s3

    s1, s2, s3 = asyncio.run(_execute_sweeps())
    assert not run_published.exists(), "dispatch.json workspace whose branch is upstream & only had .coverage/.workdir.json must be reclaimed"
    assert run_unpublished.is_dir(), "genuinely dirty workspace must be preserved"
    assert (unpub_repo / "app.py").read_text(encoding="utf-8") == "v = 2  # unpublished edit\n"
    assert not (unpub_repo / ".coverage").exists(), "regenerable .coverage file inside retained workspace must be stripped"

    assert s1["disk_used_pct_before"] == 95.4
    assert s1["disk_used_pct_after"] == 90.7
    assert s1["paused"] is True
    assert s1["notice_sent"] is True
    assert notices == [
        "Tier 3 emergency cleanup ran on the agent-host. Disk used 95.4% before, 90.7% after. Runners paused until below 90%."
    ]
    assert s1["freed_bytes_by_category"].get("isolated_workspaces_reclaimed", 0) > 0
    assert s1["freed_bytes_by_category"].get("isolated_workspace_caches_reclaimed", 0) >= 4096

    assert s2["notice_sent"] is False
    assert len(notices) == 1

    assert s3["paused"] is False
    assert s3["resumed"] is True
    assert not (state_dir / "runner-paused").exists()
    assert engine.verify_audit_chain() == []


def test_isolated_workspace_finish_strips_ephemeral_test_artifacts_and_validates_plt_802_dossier(
    tmp_path: pathlib.Path,
):
    from orchestrator import disk_emergency_gc as deg

    helper = _load_isolated_helper()

    seed = tmp_path / "seed"
    seed.mkdir()
    _git(seed, "init", "-q", "-b", "main")
    (seed / "README.md").write_text("hello\n", encoding="utf-8")
    _git(seed, "add", ".")
    _git(seed, "commit", "-qm", "base")
    init_sha = _git(seed, "rev-parse", "HEAD")

    upstream = tmp_path / "upstream.git"
    subprocess.run(["git", "clone", "-q", "--bare", str(seed), str(upstream)], check=True)

    run_dir = tmp_path / "run-fin802"
    work_dir = run_dir / "repo"
    run_dir.mkdir()
    subprocess.run(["git", "clone", "-q", str(upstream), str(work_dir)], check=True)

    # Plant regenerable untracked files that previously caused `finish()` to retain 400-900 MB clones!
    (work_dir / ".coverage").write_bytes(b"1234")
    (work_dir / ".workdir.json").write_text("{}\n", encoding="utf-8")
    (work_dir / "pkg" / "__pycache__").mkdir(parents=True)
    (work_dir / "pkg" / "__pycache__" / "a.pyc").write_bytes(b"abcd")

    meta_path = run_dir / "dispatch.json"
    meta_path.write_text(
        json.dumps(
            {
                "family": "PLT",
                "card": "PLT-802",
                "workspace": str(work_dir),
                "run": str(run_dir),
                "branch": "main",
                "initial": {"HEAD": init_sha, "refs/heads/main": init_sha},
                "finished": False,
                "default_branch": "main",
            }
        ),
        encoding="utf-8",
    )

    assert helper.finish(meta_path) is True
    assert not run_dir.exists(), "finish() must strip ephemeral test artifacts and remove clean published run_dir"
    # Idempotent repeat on already-removed meta_path
    assert helper.finish(meta_path) is True

    # Verify PLT-802 dossier validator
    assert DOC_PATH.is_file(), f"missing canonical PLT-802 dossier: {DOC_PATH}"
    doc_text = DOC_PATH.read_text(encoding="utf-8")
    assert deg.validate_tier3_workspace_parity_dossier_markdown(doc_text) == []
    assert deg.validate_tier3_workspace_parity_dossier_markdown("# Missing markers\n") != []
    assert any(
        "anonymity" in e
        for e in deg.validate_tier3_workspace_parity_dossier_markdown(doc_text + "\nPath: /home/leak/file\n")
    )
