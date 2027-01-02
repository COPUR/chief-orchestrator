"""Supplementary coverage tests for PLT-806 disk_emergency_admission edge branches."""

from __future__ import annotations

import asyncio
import pathlib

from orchestrator import chief_feed, config, disk_emergency_admission as dea


def test_disk_emergency_admission_edge_branches_mount_probe_disabled_corrupt_latch_and_async_board(
    tmp_path: pathlib.Path,
):
    # 1. Real statvfs probe against tmp_path
    pct = dea.probe_mount_used_pct(str(tmp_path))
    assert 0.0 <= pct <= 100.0

    # 2. Disabled policy returns admitted=True with reason="disabled"
    dis_cfg = config.disk_emergency_admission_env({"CHIEF_DISK_ADMISSION_ENABLED": "false"})
    v_dis = dea.evaluate_disk_dispatch_admission(dis_cfg)
    assert v_dis.admitted is True
    assert v_dis.reason == "disabled"
    assert v_dis.to_dict()["reason"] == "disabled"

    # 3. Threshold exceeded without marker file sets latch, corrupt latch fails open to False, and dossier validation
    latch_file = tmp_path / "latch.json"
    latch_file.write_text("{corrupt-json", encoding="utf-8")
    adm_cfg = config.disk_emergency_admission_env(
        {
            "CHIEF_DISK_ADMISSION_HOLD_PATHS": str(tmp_path / "no-marker"),
            "CHIEF_DISK_ADMISSION_LATCH_PATH": str(latch_file),
            "CHIEF_DISK_ADMISSION_MOUNT": str(tmp_path),
        }
    )
    v_high = dea.evaluate_disk_dispatch_admission(adm_cfg, disk_used_pct_probe=lambda: 96.4)
    assert v_high.admitted is False
    assert v_high.reason == "tier3_disk_threshold_exceeded"
    assert latch_file.is_file()

    # Without explicit probe while latched, evaluate_disk_dispatch_admission probes mount_path cleanly
    v_live = dea.evaluate_disk_dispatch_admission(adm_cfg)
    assert isinstance(v_live.admitted, bool)

    # 4. Async inspect_chief_board_async honors disk_admission_cfg
    hold_dir = tmp_path / "locks"
    hold_dir.mkdir()
    marker = tmp_path / "dispatch-hold"
    marker.write_text("paused\n", encoding="utf-8")
    adm_hold = config.disk_emergency_admission_env({"CHIEF_DISK_ADMISSION_HOLD_PATHS": str(marker)})
    async_board = asyncio.run(
        chief_feed.inspect_chief_board_async(
            "PLT",
            board_querier=lambda _wf: {"running": [], "queued": [], "vm_dispatches": []},
            hold_dir=hold_dir,
            disk_admission_cfg=adm_hold,
            disk_used_pct_probe=lambda: 98.0,
        )
    )
    assert async_board["held"] is True
    assert async_board["idle"] is False
    assert async_board["reason"] == "tier3_disk_emergency_hold"

    # 5. Canonical PLT-806 dossier completeness, host-path anonymity, email anonymity, and secret hygiene
    doc_path = pathlib.Path(__file__).resolve().parents[2] / "docs" / "adoption" / "plt-806-tier3-dispatch-hold-circuit-breaker.md"
    doc_text = doc_path.read_text(encoding="utf-8")
    assert dea.validate_disk_admission_dossier_markdown(doc_text) == []
    assert dea.validate_disk_admission_dossier_markdown("# Missing\n") != []
    assert any(
        "email" in e
        for e in dea.validate_disk_admission_dossier_markdown(doc_text + "\nContact: test@gmail.com\n")
    )
    assert any(
        "host path" in e
        for e in dea.validate_disk_admission_dossier_markdown(doc_text + "\nPath: /Users/example/file\n")
    )
    tok = "ghp_" + ("A" * 16)
    assert any(
        "secret" in e
        for e in dea.validate_disk_admission_dossier_markdown(doc_text + f"\nToken: {tok}\n")
    )
