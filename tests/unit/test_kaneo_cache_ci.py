"""Runs all 9 locked PLT-182 Kaneo Cache & Rate-Limit journey tests in CI."""

from __future__ import annotations

import importlib.util
from pathlib import Path

_JRN_PATH = Path(__file__).resolve().parents[1] / "journey" / "test_kaneo_cache_locked_journey.py"
_SPEC = importlib.util.spec_from_file_location("test_kaneo_cache_locked_journey", _JRN_PATH)
assert _SPEC is not None and _SPEC.loader is not None
_MOD = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(_MOD)

for _name in dir(_MOD):
    if _name.startswith("test_") or _name == "redis_server":
        globals()[_name] = getattr(_MOD, _name)
