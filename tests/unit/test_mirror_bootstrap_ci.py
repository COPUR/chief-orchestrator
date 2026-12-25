"""Runs the PLT-170 7-repo mirror bootstrap journey in CI (with root/sudo when available, direct Python fallback in non-sudo containers)."""

from __future__ import annotations

import importlib.util
import os
import subprocess
from pathlib import Path

import yaml

from orchestrator.mirror_bootstrap import bootstrap_all_mirrors

_JRN_PATH = Path(__file__).resolve().parents[1] / "journey" / "test_mirror_setup_locked_journey.py"
_SPEC = importlib.util.spec_from_file_location("test_mirror_setup_locked_journey", _JRN_PATH)
assert _SPEC is not None and _SPEC.loader is not None
_MOD = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(_MOD)


def _can_run_privileged_setup() -> bool:
    if os.geteuid() == 0:
        return True
    try:
        return subprocess.run(["sudo", "-n", "true"], capture_output=True, timeout=5).returncode == 0
    except Exception:
        return False


def test_mirror_bootstrap_seven_repos_ci(tmp_path: Path) -> None:
    if _can_run_privileged_setup():
        _MOD.test_locked_setup_mirrors_clones_all_seven_repos(tmp_path)
        return
    base = tmp_path / "gitbase"
    _MOD._source_repos(base)
    runtime = tmp_path / "runtime"
    (runtime / "var" / "mirrors").mkdir(parents=True)
    (runtime / "var" / "mirrors" / "._den").write_bytes(b"\x00\x05\x16\x07")
    cfg = {"repos": [{"slug": s, "chief": s.upper(), "repo": r, "enabled": True} for s, r in _MOD.REPOS]}
    res1 = bootstrap_all_mirrors(cfg, runtime_root=runtime, git_base=base.as_uri())
    assert len(res1) == 7 and all(r["action"] == "cloned" for r in res1)
    res2 = bootstrap_all_mirrors(cfg, runtime_root=runtime, git_base=base.as_uri())
    assert len(res2) == 7 and all(r["action"] == "skipped_existing" for r in res2)
