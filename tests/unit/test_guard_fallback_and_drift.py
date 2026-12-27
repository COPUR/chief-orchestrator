"""TDD unit tests for PLT-248 (UC-PLT-131 / PLT-FS-82 / PLT-F181): guard fallback and runtime-revision drift."""

from __future__ import annotations

import pathlib
import stat

import pytest
from temporalio.exceptions import ApplicationError

from orchestrator.guard_preflight import (
    check_runtime_revision_drift,
    run_resource_guard,
    sanitize_guard_text,
)


def test_missing_unexecutable_and_malformed_guard_scripts_in_fallback_mode(tmp_path):
    telemetry: list[dict] = []

    # 1. Missing script -> native Linux fallback, 0 FileNotFoundError
    r1 = run_resource_guard(
        guard_path=tmp_path / "missing_guard.sh",
        policy_mode="fallback",
        telemetry_sink=telemetry.append,
    )
    assert r1["platform"] == "linux-vm"
    assert r1["fallback_used"] is True
    assert telemetry[-1]["reason_code"] == "guard_script_missing"

    # 2. Unexecutable script -> native Linux fallback
    noexec = tmp_path / "noexec_guard.sh"
    noexec.write_text("#!/bin/sh\necho '{\"ok\": true}'\n", encoding="utf-8")
    noexec.chmod(0o644)
    r2 = run_resource_guard(guard_path=noexec, policy_mode="fallback", telemetry_sink=telemetry.append)
    assert r2["fallback_used"] is True
    assert telemetry[-1]["reason_code"] == "guard_script_not_executable"

    # 3. Malformed output script -> native Linux fallback
    bad_out = tmp_path / "malformed_guard.sh"
    bad_out.write_text("#!/bin/sh\necho 'not-json'\n", encoding="utf-8")
    bad_out.chmod(bad_out.stat().st_mode | stat.S_IXUSR)
    r3 = run_resource_guard(guard_path=bad_out, policy_mode="fallback", telemetry_sink=telemetry.append)
    assert r3["fallback_used"] is True
    assert telemetry[-1]["reason_code"] == "guard_script_malformed"

    # 4. Valid executable script -> returns script JSON without fallback
    good = tmp_path / "good_guard.sh"
    good.write_text("#!/bin/sh\necho '{\"ok\": true, \"source\": \"script\"}'\n", encoding="utf-8")
    good.chmod(good.stat().st_mode | stat.S_IXUSR)
    r4 = run_resource_guard(guard_path=good, policy_mode="fallback", telemetry_sink=telemetry.append)
    assert r4["ok"] is True and r4["source"] == "script"


def test_strict_mode_raises_non_retryable_application_error(tmp_path):
    telemetry: list[dict] = []
    with pytest.raises(ApplicationError) as ei:
        run_resource_guard(
            guard_path=tmp_path / "missing_guard.sh",
            policy_mode="strict",
            telemetry_sink=telemetry.append,
        )
    assert ei.value.non_retryable is True
    assert telemetry[-1]["reason_code"] == "guard_script_missing"
    assert telemetry[-1]["owner_action_required"] is True


def test_runtime_revision_drift_detection_telemetry_and_gate():
    telemetry: list[dict] = []

    # Matching revision -> ok
    ok = check_runtime_revision_drift(
        worker_rev="abc1234",
        runtime_rev="abc1234",
        enforce=True,
        telemetry_sink=telemetry.append,
    )
    assert ok["drift"] is False

    # Stale worker with enforce=True -> raises non-retryable ApplicationError & emits runtime_revision_drift
    with pytest.raises(ApplicationError) as ei:
        check_runtime_revision_drift(
            worker_rev="old0000",
            runtime_rev="new9999",
            enforce=True,
            telemetry_sink=telemetry.append,
        )
    assert ei.value.non_retryable is True
    assert telemetry[-1]["event"] == "runtime_revision_drift"
    assert telemetry[-1]["owner_action_required"] is True

    # Sanitizer redacts paths, IPs, and tokens
    synthetic = "ghp" + "_" + "a" * 20
    clean = sanitize_guard_text(f"error at /home/user/guard.sh on 10.0.0.1:7233 {synthetic}")
    assert "/home/user" not in clean and "10.0.0.1" not in clean and synthetic not in clean
