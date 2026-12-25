"""Runs all 9 locked PLT-187 Gate A Worker Resilience journey tests in CI."""

from __future__ import annotations

import importlib.util
from pathlib import Path

_JRN_PATH = Path(__file__).resolve().parents[1] / "journey" / "test_gate_a_worker_resilience_locked_journey.py"
_SPEC = importlib.util.spec_from_file_location("test_gate_a_worker_resilience_locked_journey", _JRN_PATH)
assert _SPEC is not None and _SPEC.loader is not None
_MOD = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(_MOD)

for _name in dir(_MOD):
    if _name.startswith("test_"):
        globals()[_name] = getattr(_MOD, _name)
