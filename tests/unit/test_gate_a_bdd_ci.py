"""Runs all 37 PLT-169 BDD scenarios and all 4 locked Gate A journey tests in CI."""

from __future__ import annotations

import importlib.util
from pathlib import Path

_TESTS_DIR = Path(__file__).resolve().parents[1]

_BDD_SPEC = importlib.util.spec_from_file_location("test_gate_a_bdd", _TESTS_DIR / "acceptance" / "test_gate_a_bdd.py")
assert _BDD_SPEC is not None and _BDD_SPEC.loader is not None
_BDD_MOD = importlib.util.module_from_spec(_BDD_SPEC)
_BDD_SPEC.loader.exec_module(_BDD_MOD)

test_total_37_scenarios_discovered = _BDD_MOD.test_total_37_scenarios_discovered
test_gate_a_bdd_scenario = _BDD_MOD.test_gate_a_bdd_scenario

_JRN_SPEC = importlib.util.spec_from_file_location("test_gate_a_locked_journey", _TESTS_DIR / "journey" / "test_gate_a_locked_journey.py")
assert _JRN_SPEC is not None and _JRN_SPEC.loader is not None
_JRN_MOD = importlib.util.module_from_spec(_JRN_SPEC)
_JRN_SPEC.loader.exec_module(_JRN_MOD)

test_locked_gate_a_journey_stub_provider = _JRN_MOD.test_locked_gate_a_journey_stub_provider
test_locked_gate_a_journey_unknown_provider_fails_closed = _JRN_MOD.test_locked_gate_a_journey_unknown_provider_fails_closed
test_locked_gate_a_stub_rejected_outside_tests = _JRN_MOD.test_locked_gate_a_stub_rejected_outside_tests
test_locked_gate_a_unit_and_setup_wired = _JRN_MOD.test_locked_gate_a_unit_and_setup_wired

_DEF_SPEC = importlib.util.spec_from_file_location("test_gate_a_defaults_locked_journey", _TESTS_DIR / "journey" / "test_gate_a_defaults_locked_journey.py")
assert _DEF_SPEC is not None and _DEF_SPEC.loader is not None
_DEF_MOD = importlib.util.module_from_spec(_DEF_SPEC)
_DEF_SPEC.loader.exec_module(_DEF_MOD)

test_locked_gate_a_defaults_entry_point = _DEF_MOD.test_locked_gate_a_defaults_entry_point
test_locked_gate_a_defaults_privileged_writer_wired_in_setup = _DEF_MOD.test_locked_gate_a_defaults_privileged_writer_wired_in_setup

_PROD_SPEC = importlib.util.spec_from_file_location("test_gate_a_production_locked_journey", _TESTS_DIR / "journey" / "test_gate_a_production_locked_journey.py")
assert _PROD_SPEC is not None and _PROD_SPEC.loader is not None
_PROD_MOD = importlib.util.module_from_spec(_PROD_SPEC)
_PROD_SPEC.loader.exec_module(_PROD_MOD)

test_locked_gate_a_production_kaneo_and_writer = _PROD_MOD.test_locked_gate_a_production_kaneo_and_writer
test_locked_gate_a_sudoers_restricted_to_approvals_file = _PROD_MOD.test_locked_gate_a_sudoers_restricted_to_approvals_file
test_locked_gate_a_helper_refuses_other_paths = _PROD_MOD.test_locked_gate_a_helper_refuses_other_paths
test_locked_gate_a_log_redaction = _PROD_MOD.test_locked_gate_a_log_redaction

_PAG_SPEC = importlib.util.spec_from_file_location("test_gate_a_pagination_locked_journey", _TESTS_DIR / "journey" / "test_gate_a_pagination_locked_journey.py")
assert _PAG_SPEC is not None and _PAG_SPEC.loader is not None
_PAG_MOD = importlib.util.module_from_spec(_PAG_SPEC)
_PAG_SPEC.loader.exec_module(_PAG_MOD)

for _k in dir(_PAG_MOD):
    if _k.startswith("test_"):
        globals()[_k] = getattr(_PAG_MOD, _k)

_CRED_SPEC = importlib.util.spec_from_file_location("test_gate_a_credentials_locked_journey", _TESTS_DIR / "journey" / "test_gate_a_credentials_locked_journey.py")
assert _CRED_SPEC is not None and _CRED_SPEC.loader is not None
_CRED_MOD = importlib.util.module_from_spec(_CRED_SPEC)
_CRED_SPEC.loader.exec_module(_CRED_MOD)

for _k in dir(_CRED_MOD):
    if _k.startswith("test_"):
        globals()[_k] = getattr(_CRED_MOD, _k)

_SHUT_SPEC = importlib.util.spec_from_file_location("test_gate_a_shutdown_locked_journey", _TESTS_DIR / "journey" / "test_gate_a_shutdown_locked_journey.py")
assert _SHUT_SPEC is not None and _SHUT_SPEC.loader is not None
_SHUT_MOD = importlib.util.module_from_spec(_SHUT_SPEC)
_SHUT_SPEC.loader.exec_module(_SHUT_MOD)

for _k in dir(_SHUT_MOD):
    if _k.startswith("test_"):
        globals()[_k] = getattr(_SHUT_MOD, _k)
