"""Runs the locked PLT-170 mirror setup journey test in CI."""

from __future__ import annotations

import importlib.util
from pathlib import Path

_JRN_PATH = Path(__file__).resolve().parents[1] / "journey" / "test_mirror_setup_locked_journey.py"
_SPEC = importlib.util.spec_from_file_location("test_mirror_setup_locked_journey", _JRN_PATH)
assert _SPEC is not None and _SPEC.loader is not None
_MOD = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(_MOD)

test_locked_setup_mirrors_clones_all_seven_repos = _MOD.test_locked_setup_mirrors_clones_all_seven_repos
