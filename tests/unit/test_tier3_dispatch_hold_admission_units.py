"""Red-first TDD unit & Temporal time-skipping journey tests for PLT-806:
Agent-host disk emergency: tier 3 cleanup ran (98.2% before -> 98.0% after; runners paused until < 90%).

Trace: PLT-806 / UC-PLT-BACKLOG / PLT-FS-BACKLOG / PLT-F-806
Gherkin: features/backlog/plt_806.feature & tests/acceptance/features/plt/806_tier3_dispatch_hold_admission_and_temp_gc.feature
"""

from __future__ import annotations

import asyncio
import json
import os
import pathlib
import subprocess
import time
from unittest.mock import MagicMock
import pytest

ROOT = pathlib.Path(__file__).resolve().parents[2]
BACKLOG_FEATURE = ROOT / "features" / "backlog" / "plt_806.feature"
PLT_FEATURE = ROOT / "tests" / "acceptance" / "features" / "plt" / "806_tier3_dispatch_hold_admission_and_temp_gc.feature"
DOC_PATH = ROOT / "docs" / "adoption" / "plt-806-tier3-dispatch-hold-circuit-breaker.md"


def _age_tree(root: pathlib.Path, age_seconds: float) -> None:
    past = time.time() - age_seconds
    if root.is_dir() and not root.is_symlink():
        for dp, dns, fns in os.walk(root, topdown=False):
            for fn in fns:
                p = pathlib.Path(dp) / fn
                if not p.is_symlink():
                    os.utime(p, (past, past))
            for dn in dns:
                p = pathlib.Path(dp) / dn
                if not p.is_symlink():
                    os.utime(p, (past, past))
    if not root.is_symlink():
        os.utime(root, (past, past))


def test_plt_806_gherkin_features_parse_without_boilerplate():
    from gherkin.parser import Parser

    for feat_path in (BACKLOG_FEATURE, PLT_FEATURE):
        assert feat_path.is_file(), f"missing Gherkin spec: {feat_path}"
        raw = feat_path.read_text(encoding="utf-8")
        doc = Parser().parse(raw)
        feat = doc["feature"]
        tags = {t["name"] for t in feat["tags"]}
        assert {"@PLT-806", "@UC-PLT-BACKLOG", "@PLT-FS-BACKLOG", "@PLT-F-806", "@mvp-1", "@regression"} <= tags
        scenarios = [c["scenario"]["name"] for c in feat["children"] if "scenario" in c]
        assert len(scenarios) == 4
        assert "is implemented as described" not in raw
        assert "handles that input" not in raw


def test_single_loader_disk_emergency_admission_env_defaults_overrides_and_fail_closed():
    from orchestrator import config

    defaults = config.disk_emergency_admission_env({})
    assert defaults["enabled"] is True
    assert defaults["card_id"] == "PLT-806"
    assert defaults["block_at_used_pct"] == 95.0
    assert defaults["resume_below_pct"] == 90.0
    assert "/var/lib/agent-host-gc/dispatch-hold" in defaults["hold_marker_paths"]
    assert "/var/lib/agent-host-gc/tier3-pause" in defaults["hold_marker_paths"]

    over = config.disk_emergency_admission_env(
        {
            "CHIEF_DISK_ADMISSION_ENABLED": "false",
            "CHIEF_DISK_ADMISSION_BLOCK_PCT": "94.5",
            "CHIEF_DISK_ADMISSION_RESUME_BELOW_PCT": "89.5",
            "CHIEF_DISK_ADMISSION_HOLD_PATHS": "/tmp/custom-hold,/tmp/custom-pause",
        }
    )
    assert over["enabled"] is False
    assert over["block_at_used_pct"] == 94.5
    assert over["resume_below_pct"] == 89.5
    assert over["hold_marker_paths"] == ("/tmp/custom-hold", "/tmp/custom-pause")

    for bad_env in (
        {"CHIEF_DISK_ADMISSION_ENABLED": "maybe"},
        {"CHIEF_DISK_ADMISSION_BLOCK_PCT": "not-a-float"},
        {"CHIEF_DISK_ADMISSION_BLOCK_PCT": "105.0"},
        {"CHIEF_DISK_ADMISSION_RESUME_BELOW_PCT": "95.0", "CHIEF_DISK_ADMISSION_BLOCK_PCT": "95.0"},
        {"CHIEF_DISK_ADMISSION_RESUME_BELOW_PCT": "96.0", "CHIEF_DISK_ADMISSION_BLOCK_PCT": "95.0"},
    ):
        with pytest.raises(config.ConfigError):
            config.disk_emergency_admission_env(bad_env)


def test_active_tier3_dispatch_hold_98_2_to_98_0_pauses_chief_feed_and_vm_dispatch_until_below_90(
    tmp_path: pathlib.Path,
):
    from orchestrator import chief_feed, config, disk_emergency_admission as dea, vm_dispatch

    gc_state = tmp_path / "agent-host-gc"
    gc_state.mkdir()
    dispatch_hold = gc_state / "dispatch-hold"
    tier3_pause = gc_state / "tier3-pause"
    latch_path = gc_state / "admission-latch.json"

    adm_cfg = config.disk_emergency_admission_env(
        {
            "CHIEF_DISK_ADMISSION_HOLD_PATHS": f"{dispatch_hold},{tier3_pause}",
            "CHIEF_DISK_ADMISSION_LATCH_PATH": str(latch_path),
        }
    )

    # 1. Agent-host GC ran Tier 3 cleanup: 98.2% before -> 98.0% after, writing dispatch-hold & tier3-pause
    dispatch_hold.write_text("2027-01-02T20:30:00+03:00\n", encoding="utf-8")
    tier3_pause.write_text("2027-01-02T20:30:00+03:00\n", encoding="utf-8")

    verdict_98 = dea.evaluate_disk_dispatch_admission(
        adm_cfg,
        disk_used_pct_probe=lambda: 98.0,
    )
    assert verdict_98.admitted is False
    assert verdict_98.reason == "tier3_disk_emergency_hold"
    assert verdict_98.used_pct == 98.0
    assert verdict_98.resume_below_pct == 90.0

    # 2. ChiefFeed board inspection sees family held & not idle while Tier 3 hold is active
    hold_dir = tmp_path / "locks"
    hold_dir.mkdir()
    board = chief_feed.inspect_chief_board(
        "PLT",
        board_querier=lambda _wf: {"running": [], "queued": [], "vm_dispatches": []},
        hold_dir=hold_dir,
        disk_admission_cfg=adm_cfg,
        disk_used_pct_probe=lambda: 98.0,
    )
    assert board["held"] is True
    assert board["idle"] is False
    assert board["reason"] == "tier3_disk_emergency_hold"

    # 3. VM dispatch returns non-destructive `disk_hold_wait` without spawning agy_dispatch.sh or burning idempotency!
    secret_file = tmp_path / "kaneo.key"
    secret_file.write_text("test-token\n", encoding="utf-8")
    vcfg = {
        "vm_dispatch": {
            "enabled": True,
            "script_path": "/opt/agent-host/bin/agy_dispatch.sh",
            "families": ["PLT", "DEN"],
            "timeout_s": 30,
            "result_dir": str(tmp_path / "results"),
            "state_file": str(tmp_path / "state" / "idem.json"),
            "hold_dir": str(hold_dir),
            "kaneo_secret_file": str(secret_file),
            "disk_admission": adm_cfg,
            "disk_used_pct_probe": lambda: 98.0,
        }
    }
    runner_mock = MagicMock()
    hold_out = vm_dispatch.dispatch_vm_chief_order(
        cfg=vcfg,
        family="PLT",
        order_path=str(tmp_path / "order.md"),
        card_key="PLT-806",
        attempt_key="PLT-806:attempt-1",
        runner=runner_mock,
    )
    runner_mock.assert_not_called()
    assert hold_out["status"] == "disk_hold_wait"
    assert hold_out["reason"] == "tier3_disk_emergency_hold"

    # 4. Hysteresis check: even if marker file is removed early while disk is 92.5% (>= 90%), latch keeps hold active!
    dispatch_hold.unlink()
    tier3_pause.unlink()
    verdict_92 = dea.evaluate_disk_dispatch_admission(
        adm_cfg,
        disk_used_pct_probe=lambda: 92.5,
    )
    assert verdict_92.admitted is False
    assert verdict_92.reason == "tier3_disk_hysteresis_wait_below_90"

    # 5. Once disk drops below 90.0% (e.g., 88.4%), latch clears and VM dispatch admits the SAME attempt_key!
    verdict_88 = dea.evaluate_disk_dispatch_admission(
        adm_cfg,
        disk_used_pct_probe=lambda: 88.4,
    )
    assert verdict_88.admitted is True
    assert not latch_path.exists()

    res_file = tmp_path / "results" / "PLT-ok.json"
    res_file.parent.mkdir(parents=True, exist_ok=True)
    res_file.write_text(
        json.dumps(
            {
                "family": "PLT",
                "order": str(tmp_path / "order.md"),
                "exit_code": 0,
                "conversation_id": "conv-ok",
                "status": "ok",
                "result": {"status": "done"},
            }
        ),
        encoding="utf-8",
    )
    vcfg["vm_dispatch"]["disk_used_pct_probe"] = lambda: 88.4
    ok_out = vm_dispatch.dispatch_vm_chief_order(
        cfg=vcfg,
        family="PLT",
        order_path=str(tmp_path / "order.md"),
        card_key="PLT-806",
        attempt_key="PLT-806:attempt-1",
        runner=lambda cmd, *, timeout: subprocess.CompletedProcess(cmd, 0, stdout=str(res_file) + "\n", stderr=""),
        kaneo_poster=lambda *a, **kw: {"ok": True},
    )
    assert ok_out["status"] == "ok"


def test_tier3_sweep_98_2_to_98_0_reclaims_stale_temp_artifacts_preserves_protected_and_validates_dossier(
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

    # Plant real /tmp bloat categories observed on agent-host (`plt54-venv`, `trivy-*`, `tsx-*`, `npm-*`, `temporal-test-server-*`)
    for name, payload_size in (
        ("plt54-venv", 8192),
        ("trivy-3029940902", 4096),
        ("tsx-501", 4096),
        ("npm-elms203-1407276", 2048),
        ("temporal-test-server-sdk-python-1.37.0", 4096),
        ("pytest-of-runner", 2048),
    ):
        d = temp_root / name
        d.mkdir()
        (d / "blob.bin").write_bytes(b"t" * payload_size)
        _age_tree(d, 4 * 3600)

    # Protected /tmp directories from agent-host-gc.conf (`el206`, `el209d`), active open-FD dir, recent dir, and symlink escape!
    for prot in ("el206", "el209d"):
        pd = temp_root / prot
        pd.mkdir()
        (pd / "keep.dat").write_bytes(b"k" * 4096)
        _age_tree(pd, 10 * 3600)

    open_temp = temp_root / "trivy-999999"
    open_temp.mkdir()
    (open_temp / "active.db").write_bytes(b"a" * 2048)
    _age_tree(open_temp, 10 * 3600)

    recent_temp = temp_root / "plt99-venv"
    recent_temp.mkdir()
    (recent_temp / "fresh.bin").write_bytes(b"f" * 1024)

    outside = tmp_path / "outside-keep"
    outside.mkdir()
    (outside / "secret.txt").write_text("keep\n", encoding="utf-8")
    (temp_root / "trivy-777777").symlink_to(outside)

    # Exact PLT-806 card readings: 98.2% before -> 98.0% after, followed by idempotent repeat sweep
    readings = iter([98.2, 98.0, 98.0, 98.0])
    notices: list[str] = []

    engine = deg.DiskEmergencyGcEngine(
        policy=policy,
        state_dir=state_dir,
        workspaces_root=ws_root,
        cli_brain_root=brain_root,
        temp_root=temp_root,
        audit_log_path=state_dir / "audit.jsonl",
        disk_pct_probe=lambda: next(readings),
        open_paths_probe=lambda: {str(open_temp.resolve())},
        notice_sink=notices.append,
    )

    async def _run_temporal_sweeps():
        activities = deg.DiskEmergencyActivities(engine)
        async with await WorkflowEnvironment.start_time_skipping() as env:
            async with Worker(
                env.client,
                task_queue="chief-plt",
                workflows=[deg.AgentHostDiskEmergencyWorkflow],
                activities=[activities.run_disk_emergency_sweep],
            ):
                first = await asyncio.wait_for(
                    env.client.execute_workflow(
                        deg.AgentHostDiskEmergencyWorkflow.run,
                        {"dry_run": False},
                        id="plt-806-sweep-1",
                        task_queue="chief-plt",
                    ),
                    timeout=30.0,
                )
                second = await asyncio.wait_for(
                    env.client.execute_workflow(
                        deg.AgentHostDiskEmergencyWorkflow.run,
                        {"dry_run": False},
                        id="plt-806-sweep-2",
                        task_queue="chief-plt",
                    ),
                    timeout=30.0,
                )
                return first, second

    r1, r2 = asyncio.run(_run_temporal_sweeps())
    assert r1["disk_used_pct_before"] == 98.2
    assert r1["disk_used_pct_after"] == 98.0
    assert r1["paused"] is True
    assert r1["notice_sent"] is True
    assert notices == [
        "Tier 3 emergency cleanup ran on the agent-host. Disk used 98.2% before, 98.0% after. Runners paused until below 90%."
    ]
    assert r1["freed_bytes_by_category"].get("temp_artifacts_reclaimed", 0) >= 24576
    assert r2["notice_sent"] is False
    assert len(notices) == 1

    # Reclaimed stale regenerable /tmp trees
    for reclaimed_name in (
        "plt54-venv",
        "trivy-3029940902",
        "tsx-501",
        "npm-elms203-1407276",
        "temporal-test-server-sdk-python-1.37.0",
        "pytest-of-runner",
    ):
        assert not (temp_root / reclaimed_name).exists(), f"{reclaimed_name} should have been reclaimed"

    # Protected, open-FD, recent, and symlink-target directories preserved
    assert (temp_root / "el206" / "keep.dat").is_file()
    assert (temp_root / "el209d" / "keep.dat").is_file()
    assert (open_temp / "active.db").is_file()
    assert (recent_temp / "fresh.bin").is_file()
    assert (outside / "secret.txt").is_file()
    assert engine.verify_audit_chain() == []

    # Verify agy_dispatch.sh shell preflight also refuses spawning a clone when AGY_DISK_HOLD_FILE exists!
    hold_marker = tmp_path / "shell-dispatch-hold"
    hold_marker.write_text("paused\n", encoding="utf-8")
    dummy_order = tmp_path / "dummy-order.md"
    dummy_order.write_text("ORDERS v2\nCard: PLT-806\nFamily: PLT\nEffort: low\n", encoding="utf-8")
    proc = subprocess.run(
        ["bash", str(ROOT / "deploy" / "vm" / "agy_dispatch.sh"), "PLT", str(dummy_order)],
        env={**os.environ, "AGY_DISK_HOLD_FILE": str(hold_marker)},
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert proc.returncode == 75
    assert "dispatch-hold" in proc.stderr.lower() or "disk emergency" in proc.stderr.lower()

    # Validate canonical PLT-806 dossier & strict anonymity
    from orchestrator import disk_emergency_admission as dea

    assert DOC_PATH.is_file(), f"missing canonical PLT-806 dossier: {DOC_PATH}"
    doc_text = DOC_PATH.read_text(encoding="utf-8")
    assert dea.validate_disk_admission_dossier_markdown(doc_text) == []
    assert dea.validate_disk_admission_dossier_markdown("# Incomplete\n") != []
    assert any(
        "anonymity" in err
        for err in dea.validate_disk_admission_dossier_markdown(doc_text + "\nEmail: user@gmail.com\n")
    )
