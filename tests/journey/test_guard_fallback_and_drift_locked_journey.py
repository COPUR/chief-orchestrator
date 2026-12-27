"""Locked journey test for PLT-248 (UC-PLT-131 / PLT-FS-82 / PLT-F181): mac_guard fallback & strict fail-fast."""

from __future__ import annotations

import pathlib

import pytest
from temporalio.exceptions import ApplicationError

from orchestrator import activities as A


def test_journey_mac_guard_missing_script_fallback_and_strict_mode(tmp_path, monkeypatch):
    missing = tmp_path / "absent_guard.sh"
    monkeypatch.setenv("GUARD_SCRIPT_PATH", str(missing))

    # Fallback mode: native Linux sampling, 0 FileNotFoundError
    monkeypatch.setenv("GUARD_POLICY_MODE", "fallback")
    res = A.mac_guard()
    assert res["platform"] == "linux-vm"
    assert res["fallback_used"] is True

    # Strict mode: non-retryable ApplicationError on attempt 1
    monkeypatch.setenv("GUARD_POLICY_MODE", "strict")
    with pytest.raises(ApplicationError) as ei:
        A.mac_guard()
    assert ei.value.non_retryable is True
