"""Unit tests for orchestrator.locks (PLT-181)."""

from __future__ import annotations

import pytest
from orchestrator import locks


def test_lock_manager_password_validation(tmp_path):
    lm = locks.LockManager({"enabled": True, "password_file": str(tmp_path / "missing")})
    with pytest.raises(locks.LockUnavailable):
        lm.acquire("res", "w")
    empty = tmp_path / "empty"
    empty.write_text("\n", encoding="utf-8")
    lm2 = locks.LockManager({"enabled": True, "password_file": str(empty)})
    with pytest.raises(locks.LockUnavailable):
        lm2.acquire("res", "w")
