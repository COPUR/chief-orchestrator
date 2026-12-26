"""Locked journey (PLT-203 / PR #76 hygiene fix): remove live Temporal endpoint literal from locked journey without weakening tests or guard.

Behaviour-based contract through the public interface (zero network, zero real
Temporal or Kaneo). Copy byte-for-byte into the journey test suite with mode
0444. Never edit, delete, skip, xfail, or weaken this file.

Contract verified:
1. No Python file in the test tree (excluding the hygiene guard file
   `test_acceptance_temporal_functional.py`) contains the live Temporal
   endpoint literal or live-container stop/restart commands.
2. The hygiene guard `test_acceptance_temporal_functional.py` is not skipped,
   relaxed, or edited to allowlist/exclude `test_gate_a_worker_resilience_locked_journey.py`,
   still flags synthetic live-endpoint literals, and passes its live-endpoint
   guard test.
3. `test_gate_a_worker_resilience_locked_journey.py` has been updated from the
   broken baseline (`1cac4ff159d393561d37a34c3d46a59a962ecbbc67df06083026a891624cce1d`),
   keeps all 9 locked tests without removing, skipping, xfailing, or weakening
   any assertion, and preserves the exact fake config produced by `_write_cfg`.
4. All 9 tests in `test_gate_a_worker_resilience_locked_journey.py` pass under
   pytest.
"""
from __future__ import annotations

import ast
import hashlib
import importlib.util
import os
import re
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
import yaml

_OLD_LOCKED_SHA256 = "1cac4ff159d393561d37a34c3d46a59a962ecbbc67df06083026a891624cce1d"
_GUARD_FILENAME = "test_acceptance_temporal_functional.py"
_JOURNEY_FILENAME = "test_gate_a_worker_resilience_locked_journey.py"

# Assembled from parts so this locked test never embeds the live endpoint literal.
_LIVE_CONTAINER = "chief-orch" + "-temporal"
_LIVE_PORT = "72" + "33"
_LOOPBACK_HOST = "127.0.0." + "1"
_VERBS = r"(restart|stop|kill|rm|pause|down)"
_CMD_RE = re.compile(rf"docker[\"',\s]+{_VERBS}\b[^\n]*?(?<![\w-]){_LIVE_CONTAINER}(?![\w])", re.I)
_ENDPOINT_RE = re.compile(rf"(127\.0\.0\.1|localhost|0\.0\.0\.0|{_LIVE_CONTAINER}):{_LIVE_PORT}\b")
_LIVE_PORT_RE = re.compile(rf"\b{_LIVE_PORT}\b")

# Exact 9 locked test names and minimum (assert_count, pytest_raises_count) from baseline.
_EXPECTED_JOURNEY_TESTS: dict[str, tuple[int, int]] = {
    "test_locked_restart_already_started_workflow_does_not_crash_or_duplicate": (7, 0),
    "test_locked_watcher_non_blocking_and_survives_terminated_workflow": (5, 0),
    "test_locked_non_order_and_unparseable_card_keys_skipped_without_starting_workflows": (2, 0),
    "test_locked_missing_kaneo_card_non_retryable_bounded_and_later_drafts_proceed": (14, 1),
    "test_locked_unreadable_key_file_falls_back_to_systemd_credential_without_leaking": (6, 0),
    "test_locked_sigterm_exits_zero_promptly_and_unit_sets_limits": (9, 0),
    "test_locked_gate_a_modules_are_provider_agnostic": (2, 0),
    "test_locked_inline_order_header_resolves_card_key_and_safe_filename_fallback": (9, 0),
    "test_locked_unparseable_card_id_fails_fast_to_needs_refinement_first_attempt": (18, 0),
}


def _repo_root() -> Path:
    here = Path(__file__).resolve()
    for parent in here.parents:
        if (parent / "src" / "orchestrator").is_dir() and (parent / "tests").is_dir():
            return parent
    return Path.cwd()


def _tests_root() -> Path:
    return _repo_root() / "tests"


def _journey_path() -> Path:
    return _tests_root() / "journey" / _JOURNEY_FILENAME


def _guard_path() -> Path:
    return _tests_root() / "functional" / _GUARD_FILENAME


def _load_module(path: Path, module_name: str) -> Any:
    spec = importlib.util.spec_from_file_location(module_name, path)
    assert spec is not None and spec.loader is not None, f"cannot load module {path.name}"
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _scan_offences(path: Path) -> list[str]:
    text = path.read_text(encoding="utf-8")
    out = [f"{path.name}: {m.group(0)!r}" for m in _CMD_RE.finditer(text)]
    out += [f"{path.name}: live endpoint {m.group(0)!r}" for m in _ENDPOINT_RE.finditer(text)]
    if "acceptance" in path.parts:
        out += [f"{path.name}: live port literal" for _ in _LIVE_PORT_RE.finditer(text)]
    return out


def _has_skip_or_xfail(func: ast.FunctionDef) -> bool:
    for dec in func.decorator_list:
        dec_src = ast.unparse(dec).lower()
        if any(tok in dec_src for tok in ("skip", "xfail")):
            return True
    for node in ast.walk(func):
        if isinstance(node, ast.Call):
            call_src = ast.unparse(node.func).lower()
            if call_src.endswith((".skip", ".xfail")) or call_src in {"skip", "xfail"}:
                return True
    return False


# 1. No Python file in the test tree (other than the guard itself) contains the live endpoint literal
def test_locked_no_test_file_contains_live_temporal_endpoint_literal() -> None:
    tests_dir = _tests_root()
    assert tests_dir.is_dir(), "test tree not found"
    journey_file = _journey_path()
    assert journey_file.is_file(), f"missing {_JOURNEY_FILENAME}"

    found: list[str] = []
    for py_file in sorted(tests_dir.rglob("*.py")):
        if py_file.name == _GUARD_FILENAME:
            continue
        found.extend(_scan_offences(py_file))

    assert found == [], "live Temporal endpoint literal or control command found in tests:\n" + "\n".join(found)


# 2. Hygiene guard is intact, has no allowlist/exclusion for the locked journey, catches synthetic offences, and passes
def test_locked_hygiene_guard_unchanged_and_passes_without_exclusions(tmp_path: Path) -> None:
    guard_file = _guard_path()
    assert guard_file.is_file(), f"missing {_GUARD_FILENAME}"
    guard_text = guard_file.read_text(encoding="utf-8")

    for forbidden_ref in (
        "test_gate_a_worker_resilience_locked_journey",
        "gate_a_worker_resilience",
        "test_plt187_hygiene_fix_locked_journey",
        "plt187_hygiene_fix",
    ):
        assert forbidden_ref not in guard_text, f"{_GUARD_FILENAME} must not allowlist or reference {forbidden_ref}"

    guard_tree = ast.parse(guard_text)
    guard_fn = next(
        (
            node
            for node in guard_tree.body
            if isinstance(node, ast.FunctionDef)
            and node.name == "test_no_file_under_tests_restarts_stops_or_targets_the_live_temporal"
        ),
        None,
    )
    assert guard_fn is not None, "guard test function removed"
    assert not _has_skip_or_xfail(guard_fn), "guard test function must not be skipped or xfailed"

    guard_mod = _load_module(guard_file, "_plt187_loaded_temporal_guard")
    synthetic_bad = tmp_path / "synthetic_bad_test.py"
    synthetic_bad.write_text(f'CFG = {{"target": "{_LOOPBACK_HOST}:{_LIVE_PORT}"}}\n', encoding="utf-8")
    assert guard_mod.offences(synthetic_bad), "guard offences() must still detect the live endpoint literal"
    assert guard_mod.offences(_journey_path()) == [], f"guard still flags {_JOURNEY_FILENAME}"
    guard_mod.test_no_file_under_tests_restarts_stops_or_targets_the_live_temporal()


# 3. Updated locked journey keeps all 9 tests with no removed, skipped, or weakened assertions
def test_locked_gate_a_journey_preserves_all_nine_tests_and_assertions() -> None:
    journey_file = _journey_path()
    assert journey_file.is_file(), f"missing {_JOURNEY_FILENAME}"

    actual_sha = hashlib.sha256(journey_file.read_bytes()).hexdigest()
    assert actual_sha != _OLD_LOCKED_SHA256, f"{_JOURNEY_FILENAME} still matches the failing baseline sha256"

    tree = ast.parse(journey_file.read_text(encoding="utf-8"))
    found_funcs = {
        node.name: node
        for node in tree.body
        if isinstance(node, ast.FunctionDef) and node.name.startswith("test_")
    }
    assert set(found_funcs.keys()) == set(_EXPECTED_JOURNEY_TESTS.keys()), (
        f"expected the exact 9 locked tests in {_JOURNEY_FILENAME}"
    )

    for name, (min_asserts, min_raises) in _EXPECTED_JOURNEY_TESTS.items():
        fn = found_funcs[name]
        assert not _has_skip_or_xfail(fn), f"{name} must not be skipped or xfailed"
        assert_count = sum(1 for n in ast.walk(fn) if isinstance(n, ast.Assert))
        raises_count = sum(
            1
            for n in ast.walk(fn)
            if isinstance(n, ast.Call)
            and isinstance(n.func, ast.Attribute)
            and n.func.attr == "raises"
        )
        assert assert_count >= min_asserts, f"{name} lost assertions ({assert_count} < {min_asserts})"
        assert raises_count >= min_raises, f"{name} lost pytest.raises checks ({raises_count} < {min_raises})"


# 4. _write_cfg produces the exact same fake Temporal config at runtime without embedding the literal
def test_locked_write_cfg_still_produces_expected_fake_temporal_config(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for var in ("CHIEF_ORCH_TARGET", "TEMPORAL_TARGET", "GATE_A_TEMPORAL_TARGET", "GATE_A_TEST_TEMPORAL_TARGET"):
        monkeypatch.delenv(var, raising=False)

    journey_mod = _load_module(_journey_path(), "_plt187_loaded_gate_a_journey")
    cfg_path = journey_mod._write_cfg(tmp_path)
    cfg = yaml.safe_load(cfg_path.read_text(encoding="utf-8"))

    assert cfg["temporal"] == {"target": f"{_LOOPBACK_HOST}:{_LIVE_PORT}", "namespace": "agentops"}
    assert set(cfg["kaneo"]["expected_owners"].keys()) == {
        "proj-con-synth-01",
        "proj-elms-synth-01",
        "proj-plt-synth-01",
    }
    assert cfg["gate_a"]["allow_stub"] is True
    assert set(cfg["gate_a"]["roles"].keys()) == {"drafter", "gate_a_checker", "subagent_worker"}


# 5. All 9 tests in test_gate_a_worker_resilience_locked_journey.py still pass under pytest
def test_locked_gate_a_journey_all_nine_tests_pass() -> None:
    repo = _repo_root()
    journey_file = _journey_path()
    env = dict(os.environ)
    src_dir = str(repo / "src")
    existing_pp = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = f"{src_dir}{os.pathsep}{existing_pp}" if existing_pp else src_dir

    proc = subprocess.run(
        [sys.executable, "-m", "pytest", "-o", "addopts=", "-v", str(journey_file)],
        cwd=str(repo),
        env=env,
        capture_output=True,
        text=True,
        timeout=90,
    )
    combined = (proc.stdout or "") + "\n" + (proc.stderr or "")
    assert proc.returncode == 0, f"{_JOURNEY_FILENAME} failed:\n{combined}"
    for name in _EXPECTED_JOURNEY_TESTS:
        assert re.search(rf"::{re.escape(name)}\s+PASSED\b", combined), f"{name} did not pass:\n{combined}"
    assert not re.search(r"::test_\w+\s+(FAILED|SKIPPED|XFAIL|XPASS|ERROR)\b", combined), (
        f"unexpected test status:\n{combined}"
    )
    assert re.search(r"\b9 passed\b", combined), f"expected 9 passed in summary:\n{combined}"
    assert not re.search(
        r"\b\d+\s+(failed|skipped|xfailed|xpassed|error|errors|deselected)\b", combined, re.I
    ), f"unexpected non-passing count in summary:\n{combined}"
