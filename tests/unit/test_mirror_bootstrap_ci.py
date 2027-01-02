"""Runs the locked PLT-170 7-repo mirror setup journey through deploy/vm/setup-chief-workers.sh in CI."""

from __future__ import annotations

import importlib.util
import os
import subprocess
from pathlib import Path

import pytest

_JRN_PATH = Path(__file__).resolve().parents[1] / "journey" / "test_mirror_setup_locked_journey.py"
_SPEC = importlib.util.spec_from_file_location("test_mirror_setup_locked_journey", _JRN_PATH)
assert _SPEC is not None and _SPEC.loader is not None
_MOD = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(_MOD)

_PASS_THROUGH_SUDO = """#!/usr/bin/env bash
while [[ "${1:-}" == -* ]]; do
  if [[ "$1" == "-u" ]]; then shift 2; else shift; fi
done
exec "$@"
"""


def _has_sudo_n() -> bool:
    if os.geteuid() == 0:
        return True
    try:
        return subprocess.run(["sudo", "-n", "true"], capture_output=True, timeout=5).returncode == 0
    except Exception:
        return False


def test_locked_setup_mirrors_clones_all_seven_repos(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    if not _has_sudo_n():
        shim_dir = tmp_path / "sudo-shim"
        shim_dir.mkdir()
        shim = shim_dir / "sudo"
        shim.write_text(_PASS_THROUGH_SUDO, encoding="utf-8")
        shim.chmod(0o755)
        monkeypatch.setenv("PATH", f"{shim_dir}:{os.environ.get('PATH', '')}")
    _MOD.test_locked_setup_mirrors_clones_all_seven_repos(tmp_path)
