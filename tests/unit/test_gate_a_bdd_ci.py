"""Runs all 34 PLT-169 / UC-PLT-65 executable BDD scenarios in the CI unit+BDD gate."""

from __future__ import annotations

import importlib.util
from pathlib import Path

_BDD_PATH = Path(__file__).resolve().parents[1] / "acceptance" / "test_gate_a_bdd.py"
_SPEC = importlib.util.spec_from_file_location("test_gate_a_bdd", _BDD_PATH)
assert _SPEC is not None and _SPEC.loader is not None
_MOD = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(_MOD)

test_total_37_scenarios_discovered = _MOD.test_total_37_scenarios_discovered
test_gate_a_bdd_scenario = _MOD.test_gate_a_bdd_scenario
