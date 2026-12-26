"""Runs all 15 locked PLT-174 Gate B Architect Review journey tests (round 1 + round 2) in CI."""

from __future__ import annotations

import importlib.util
from pathlib import Path

_JOURNEY_DIR = Path(__file__).resolve().parents[1] / "journey"

for _fname in (
    "test_architect_review_locked_journey.py",
    "test_architect_review_wiring_locked_journey.py",
    "test_architect_review_registration_locked_journey.py",
):
    _path = _JOURNEY_DIR / _fname
    _spec = importlib.util.spec_from_file_location(_path.stem, _path)
    assert _spec is not None and _spec.loader is not None
    _mod = importlib.util.module_from_spec(_spec)
    _spec.loader.exec_module(_mod)
    for _name in dir(_mod):
        if _name.startswith("test_"):
            globals()[_name] = getattr(_mod, _name)
