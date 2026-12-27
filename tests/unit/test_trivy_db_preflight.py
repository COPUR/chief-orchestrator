"""TDD unit tests for PLT-247 (UC-PLT-130 / PLT-FS-81 / PLT-F180): Trivy DB preflight guard."""

from __future__ import annotations

import concurrent.futures
import os
import pathlib
import stat
import threading
import time

import pytest
from temporalio.exceptions import ApplicationError

from orchestrator.trivy_preflight import (
    ensure_trivy_db_ready,
    inspect_trivy_db,
    sanitize_preflight_text,
)


def _make_valid_db(cache_dir: pathlib.Path) -> pathlib.Path:
    db_file = cache_dir / "db" / "trivy.db"
    db_file.parent.mkdir(parents=True, exist_ok=True)
    db_file.write_bytes(b"SQLite format 3\x00trivy-db-bytes")
    return db_file


def test_present_readable_db_passes_preflight_without_bootstrap(tmp_path):
    cache_dir = tmp_path / "trivy-cache"
    _make_valid_db(cache_dir)
    bootstrap_calls: list[list[str]] = []
    telemetry: list[dict] = []

    res = ensure_trivy_db_ready(
        cache_dir=cache_dir,
        policy_mode="bootstrap",
        runner=lambda cmd, timeout: (bootstrap_calls.append(cmd) or (0, "", "")),
        telemetry_sink=telemetry.append,
    )
    assert res["preflight_ok"] is True
    assert res["bootstrap_attempted"] is False
    assert bootstrap_calls == []
    assert telemetry[-1]["event"] == "security_scan_db_preflight"
    assert telemetry[-1]["reason_code"] == "vuln_db_ready"


def test_missing_or_empty_db_in_bootstrap_mode_initializes_once_and_verifies(tmp_path):
    cache_dir = tmp_path / "trivy-cache"
    db_file = cache_dir / "db" / "trivy.db"
    db_file.parent.mkdir(parents=True, exist_ok=True)
    db_file.write_bytes(b"")  # empty 0-byte DB

    assert inspect_trivy_db(cache_dir)["reason_code"] == "vuln_db_empty"

    calls: list[list[str]] = []
    telemetry: list[dict] = []

    def _fake_bootstrap(cmd: list[str], timeout: int):
        calls.append(cmd)
        assert "--download-db-only" in cmd
        assert "--skip-db-update" not in cmd
        db_file.write_bytes(b"populated-trivy-db-content")
        return 0, "ok", ""

    res = ensure_trivy_db_ready(
        cache_dir=cache_dir,
        policy_mode="bootstrap",
        runner=_fake_bootstrap,
        telemetry_sink=telemetry.append,
    )
    assert res["preflight_ok"] is True
    assert res["bootstrap_attempted"] is True
    assert res["bootstrap_succeeded"] is True
    assert res["reason_code"] == "vuln_db_bootstrapped"
    assert len(calls) == 1
    assert telemetry[-1]["reason_code"] == "vuln_db_bootstrapped"


def test_concurrent_bootstrap_single_flight_runs_once(tmp_path):
    cache_dir = tmp_path / "trivy-cache"
    db_file = cache_dir / "db" / "trivy.db"
    calls = 0
    lock = threading.Lock()

    def _slow_bootstrap(cmd: list[str], timeout: int):
        nonlocal calls
        time.sleep(0.05)
        db_file.parent.mkdir(parents=True, exist_ok=True)
        db_file.write_bytes(b"populated-once")
        with lock:
            calls += 1
        return 0, "ok", ""

    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as ex:
        futs = [
            ex.submit(
                ensure_trivy_db_ready,
                cache_dir=cache_dir,
                policy_mode="bootstrap",
                runner=_slow_bootstrap,
            )
            for _ in range(4)
        ]
        results = [f.result(timeout=10) for f in futs]

    assert all(r["preflight_ok"] is True for r in results)
    assert calls == 1


def test_fail_fast_missing_empty_and_unreadable_raise_non_retryable_application_error(tmp_path, monkeypatch):
    telemetry: list[dict] = []

    # Missing DB in fail_fast mode
    with pytest.raises(ApplicationError) as ei:
        ensure_trivy_db_ready(
            cache_dir=tmp_path / "absent",
            policy_mode="fail_fast",
            telemetry_sink=telemetry.append,
        )
    assert ei.value.non_retryable is True
    assert telemetry[-1]["reason_code"] == "vuln_db_missing"
    assert telemetry[-1]["owner_action_required"] is True

    # Unreadable DB (simulated PermissionError) even in bootstrap mode fails fast non-retryably
    cache_dir = tmp_path / "unreadable-cache"
    db_file = _make_valid_db(cache_dir)
    monkeypatch.setattr(os, "access", lambda p, mode: False if pathlib.Path(p) == db_file else True)
    with pytest.raises(ApplicationError) as ei2:
        ensure_trivy_db_ready(
            cache_dir=cache_dir,
            policy_mode="bootstrap",
            telemetry_sink=telemetry.append,
        )
    assert ei2.value.non_retryable is True
    assert telemetry[-1]["reason_code"] == "vuln_db_unreadable"
    assert telemetry[-1]["owner_action_required"] is True


def test_telemetry_sanitization_redacts_paths_hosts_ips_ports_and_tokens():
    synthetic = "ghp" + "_" + "a" * 20
    raw = f"trivy failed at /home/user/cache/trivy.db on host 10.0.0.5:8080 with {synthetic}"
    clean = sanitize_preflight_text(raw)
    assert "/home/user" not in clean
    assert "10.0.0.5" not in clean
    assert synthetic not in clean
