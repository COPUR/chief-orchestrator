"""Locked journey tests for PLT-246 (UC-PLT-129 / PLT-FS-80 / PLT-F179).

Committed first (RED on unmodified main ec3881a), chmod 444, never edited, skipped, or weakened.
"""

from __future__ import annotations

import importlib
import json
from pathlib import Path
from typing import Any

import pytest


def _load_sr() -> Any:
    try:
        return importlib.import_module("orchestrator.status_report")
    except ModuleNotFoundError as exc:
        pytest.fail(f"Expected orchestrator.status_report module: {exc}")


def test_provider_child_of_gate_a_worker_renders_as_gate_a_kontrolu() -> None:
    sr = _load_sr()
    processes = [
        {"pid": 100, "ppid": 1, "cmd": "python3 -m orchestrator.gate_a_worker", "elapsed_min": 45},
        {"pid": 101, "ppid": 100, "cmd": "provider-cli --cwd /var/runtime/work-dir", "elapsed_min": 1},
        {"pid": 200, "ppid": 1, "cmd": "dispatch_wrapper --card PLT-240 --family plt", "elapsed_min": 3},
        {"pid": 300, "ppid": 1, "cmd": "unknown-proc --dir /tmp/secret-dir", "elapsed_min": 2},
    ]
    report = sr.build_turkish_status_report(
        processes=processes,
        provider_executables=("provider-cli",),
        gate_a_records_path=None,
    )
    assert "Şu an çalışan" in report
    assert "PLT-240 (plt), 3 dk" in report
    assert "Gate A kontrolü, 1 dk" in report
    assert "kart okunamadı" not in report
    assert "work-dir" not in report
    assert "secret-dir" not in report


def test_absent_plt245_record_falls_back_to_grouped_turkish_journal_counts() -> None:
    sr = _load_sr()
    journal_lines = [
        "RuntimeError: kaneo task not found for PLT-999 in project proj-12345 at 127.0.0.1:5173",
        "RuntimeError: kaneo task not found for PLT-998 in project proj-12345 at 127.0.0.1:5173",
        "Completing activity as failed: Traceback (most recent call last): /opt/app/worker.py",
    ]
    report = sr.build_turkish_status_report(
        journal_lines=journal_lines,
        unhealthy_containers=["temporal-worker-bad"],
        gate_a_records_path=None,
    )
    assert "Sorunlar" in report
    assert "temporal-worker-bad" in report
    assert "2" in report
    for forbidden in ("RuntimeError", "Traceback", "Completing activity as failed", "127.0.0.1:5173", "proj-12345", "/opt/app"):
        assert forbidden not in report


def test_present_plt245_record_renders_turkish_counts_and_suppresses_duplicate_journal(tmp_path: Path) -> None:
    sr = _load_sr()
    rec_file = tmp_path / "gate_a_records.jsonl"
    rows = [
        {"ts": "2026-12-26T18:55:00Z", "status": "non-retryable data error"},
        {"ts": "2026-12-26T18:56:00Z", "status": "non-retryable data error"},
        {"ts": "2026-12-26T18:57:00Z", "status": "non-retryable data error"},
        {"ts": "2026-12-26T18:58:00Z", "status": "superseded"},
        {"ts": "2026-12-26T18:59:00Z", "status": "superseded"},
        {"ts": "2026-12-26T19:00:00Z", "status": "late_completion"},
        {"ts": "2026-12-26T19:01:00Z", "status": "approved"},
    ]
    rec_file.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")

    journal_lines = [
        "gate_a_worker: RuntimeError: kaneo task not found for PLT-999",
        "gate_a_worker: Completing activity as failed",
    ]
    report = sr.build_turkish_status_report(
        journal_lines=journal_lines,
        gate_a_records_path=rec_file,
        last_report_at="2026-12-26T18:50:00Z",
    )
    assert "kalıcı veri hatası (3)" in report
    assert "eski taslak karantinaya alındı (2)" in report
    assert "zaman aşımı sonrası geç tamamlanma (1)" in report
    assert "RuntimeError" not in report
    assert "Completing activity as failed" not in report


def test_dry_run_merge_lines_unchanged_and_no_state_write(tmp_path: Path) -> None:
    sr = _load_sr()
    state_file = tmp_path / "report_state.json"
    out = sr.run_cli(
        ["--dry-run", "--force"],
        state_path=state_file,
        merge_decisions=["PR #94: deneme modunda onaylandı"],
    )
    assert "Merge kararları: deneme modunda (dry-run)" in out
    assert "PR #94: deneme modunda onaylandı" in out
    assert "Sorunlar: yok." in out
    assert not state_file.exists(), "--dry-run must not update state file"


def test_sanitizer_masks_secrets_paths_hosts_ports_ids_within_1200_chars() -> None:
    sr = _load_sr()
    raw = (
        "Uyarı: token=" + "ghp" + "_" + "1234567890abcdef123456" + " "
        "path=/home/user/secret/file.py "
        "host=10.0.0.5:8080 "
        "project=proj-abcdef12 "
        + ("uzun metin " * 150)
    )
    sanitized = sr.sanitize_report_text(raw)
    assert len(sanitized) <= 1200
    for forbidden in ("ghp" + "_" + "1234567890abcdef123456", "/home/user/secret/file.py", "10.0.0.5:8080", "proj-abcdef12"):
        assert forbidden not in sanitized
