"""Unit tests for orchestrator.redis_health (PLT-180)."""

from __future__ import annotations

from orchestrator.redis_health import check


def test_redis_health_validation_paths(tmp_path):
    assert check(url="redis://127.0.0.1:6379/0", password_file=str(tmp_path / "missing"), timeout_s=0)["ok"] is False
    assert check(url="redis://127.0.0.1:6379/0", password_file=str(tmp_path / "missing"), timeout_s=2.0)["reason"] == "missing_password_file"
    empty = tmp_path / "empty"
    empty.write_text("\n", encoding="utf-8")
    assert check(url="redis://127.0.0.1:6379/0", password_file=str(empty), timeout_s=2.0)["reason"] == "empty_password"
