"""Locked behaviour-based journey tests for Gate B activation wiring.

Target repository: COPUR/chief-orchestrator (Family: PLT, Card: PLT-TBD)
UseCaseId: UC-PLT-GATE-B-ACTIVATION
FeatureSetId: FS-PLT-GATE-B-AUTOMERGE
FeatureId: F-PLT-GATE-B-SCHEDULE-ACTIVATION
TemporalNamespace: agentops
ScheduleId: gate-b-automerge-sweep

This test file is locked before implementation and MUST fail (red) on unmodified
main where gate_b.py exists (from PR #48) but no Temporal schedule or PR check
event wiring invokes it.

Expected behaviour contract exposed by activation wiring outside gate_b.py
(e.g. orchestrator.gate_b_activation or wired orchestrator modules):
  1. Schedule wiring:
     - build_gate_b_schedule() / get_gate_b_schedule_spec() and/or
       register_gate_b_schedule(client) / ensure_gate_b_schedule(client)
     - Schedule ID "gate-b-automerge-sweep", Temporal namespace "agentops",
       30-minute sweep interval (timedelta(minutes=30) / 1800 seconds).
  2. Sweep execution:
     - run_gate_b_sweep(prs, *, config=None) (sync or async) invoking
       gate_b.evaluate_and_execute_gate_b.
  3. Pull-request check events:
     - handle_pr_check_event(event, *, config=None) (sync or async) invoking
       Gate B evaluation on completed successful PR check events, and never
       performing a live merge on failed or incomplete check events.
  4. Dry-run default & three-PR green baseline:
     - REQUIRED_DRY_RUN_BASELINE_PRS containing OPF #94, CON #24, and CON #26.
     - load_gate_b_config(env=None) / GateBActivationConfig defaulting to
       dry-run (dry_run=True, live_merge_enabled=False), with live mode enabled
       only via configuration (e.g. GATE_B_LIVE_MERGE=true).
     - resolve_gate_b_execution_mode(
           config, baseline_results, *, gates=None, kaneo_recorder=None, source=None
       ) enforcing:
         * dry-run until OPF #94, CON #24, and CON #26 all pass one green sweep
         * live merge only via config after that green dry-run baseline
         * all merge gates remain mandatory (CI green, >=85% bundle-wide and
           per-module line coverage, intact tests, cumulative regression green,
           zero open BLOCKERs)
  5. Kaneo switch record hook:
     - record_live_merge_switch(recorder, *, source, switched_at=None, baseline_prs=None)
       and/or kaneo_recorder callback on resolve_gate_b_execution_mode emitting
       an ISO-8601 timestamp and non-empty source when live merges switch on,
       and emitting nothing while staying in dry-run.

Governance: Draft only; drafter does not approve. Do not skip, delete, or weaken
any assertion in this locked journey test.
"""

from __future__ import annotations

import ast
import asyncio
from datetime import datetime, timedelta
import importlib
import inspect
from pathlib import Path
import re
import sys
from typing import Any

import pytest

SCHEDULE_ID = "gate-b-automerge-sweep"
TEMPORAL_NAMESPACE = "agentops"
SWEEP_INTERVAL_SECONDS = 30 * 60
REQUIRED_BASELINE_PRS = ("OPF#94", "CON#24", "CON#26")

_GATE_B_REL_PARTS = ("src", "orchestrator", "gate_b.py")


def _find_repo_root() -> Path:
    """Locate repository root containing the deployed gate_b module."""
    candidates: list[Path] = []
    cwd = Path.cwd().resolve()
    candidates.append(cwd)
    candidates.extend(cwd.parents)
    here = Path(__file__).resolve().parent
    candidates.append(here)
    candidates.extend(here.parents)

    seen: set[Path] = set()
    for base in candidates:
        if base in seen:
            continue
        seen.add(base)
        if (base.joinpath(*_GATE_B_REL_PARTS)).is_file():
            return base

    pytest.fail(
        "Could not locate repository root containing orchestrator gate_b.py; "
        "run pytest from the COPUR/chief-orchestrator repository."
    )


def _ensure_src_on_path(repo_root: Path) -> None:
    src_dir = str(repo_root / "src")
    root_dir = str(repo_root)
    if src_dir not in sys.path:
        sys.path.insert(0, src_dir)
    if root_dir not in sys.path:
        sys.path.insert(0, root_dir)


def _maybe_await(value: Any) -> Any:
    if inspect.isawaitable(value):
        return asyncio.run(value)
    return value


def _get_field(obj: Any, *names: str, default: Any = None) -> Any:
    for name in names:
        if isinstance(obj, dict) and name in obj:
            return obj[name]
        if hasattr(obj, name):
            return getattr(obj, name)
    return default


def _normalize_pr_key(item: Any) -> str:
    if isinstance(item, (tuple, list)) and len(item) == 2:
        return f"{str(item[0]).strip().upper()}#{int(item[1])}"
    if isinstance(item, dict):
        repo = str(item.get("repo") or item.get("repository") or "").strip().upper()
        repo = repo.split("/")[-1]
        num = item.get("number") or item.get("pr_number") or item.get("pr")
        if repo and num is not None:
            return f"{repo}#{int(num)}"
    text = str(item).strip().upper()
    text = re.sub(r"\s+", "", text)
    if "/" in text:
        text = text.split("/")[-1]
    return text


def _discover_non_gate_b_source_files(repo_root: Path) -> list[Path]:
    src_root = repo_root / "src"
    if not src_root.is_dir():
        return []
    files: list[Path] = []
    for path in sorted(src_root.rglob("*.py")):
        if path.name == "gate_b.py" and path.parent.name == "orchestrator":
            continue
        files.append(path)
    return files


def _file_references_gate_b_wiring(path: Path) -> bool:
    source = path.read_text(encoding="utf-8")
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return False

    imports_gate_b = False
    calls_gate_b_fn = False
    mentions_schedule = SCHEDULE_ID in source

    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            mod = node.module or ""
            if mod == "gate_b" or mod.endswith(".gate_b"):
                imports_gate_b = True
            for alias in node.names:
                if alias.name in {"gate_b", "evaluate_and_execute_gate_b"}:
                    imports_gate_b = True
        elif isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name == "gate_b" or alias.name.endswith(".gate_b"):
                    imports_gate_b = True
        elif isinstance(node, ast.Call):
            fn = node.func
            if isinstance(fn, ast.Name) and fn.id == "evaluate_and_execute_gate_b":
                calls_gate_b_fn = True
            elif isinstance(fn, ast.Attribute) and fn.attr == "evaluate_and_execute_gate_b":
                calls_gate_b_fn = True

    return imports_gate_b or calls_gate_b_fn or mentions_schedule


def _module_name_from_src_file(repo_root: Path, path: Path) -> str:
    rel = path.relative_to(repo_root / "src")
    parts = list(rel.with_suffix("").parts)
    if parts and parts[-1] == "__init__":
        parts = parts[:-1]
    return ".".join(parts)


def _load_wiring_modules(repo_root: Path) -> tuple[list[Path], list[Any]]:
    _ensure_src_on_path(repo_root)
    candidate_files = [
        p for p in _discover_non_gate_b_source_files(repo_root)
        if _file_references_gate_b_wiring(p)
    ]
    assert candidate_files, (
        "No Gate B activation wiring found outside gate_b.py. "
        f"Expected Temporal schedule '{SCHEDULE_ID}' and event wiring calling "
        "evaluate_and_execute_gate_b."
    )
    modules: list[Any] = []
    for file_path in candidate_files:
        mod_name = _module_name_from_src_file(repo_root, file_path)
        if not mod_name:
            continue
        modules.append(importlib.import_module(mod_name))
    assert modules, "Discovered Gate B wiring files could not be imported."
    return candidate_files, modules


def _find_attr_across(modules: list[Any], names: tuple[str, ...]) -> tuple[Any, Any]:
    for mod in modules:
        for name in names:
            if hasattr(mod, name):
                return mod, getattr(mod, name)
    return None, None


def _extract_interval_seconds(obj: Any) -> float | None:
    if obj is None:
        return None
    if isinstance(obj, timedelta):
        return obj.total_seconds()
    if isinstance(obj, (int, float)):
        return float(obj)
    if isinstance(obj, dict):
        if "interval_seconds" in obj:
            return float(obj["interval_seconds"])
        if "interval_minutes" in obj:
            return float(obj["interval_minutes"]) * 60.0
        for key in ("interval", "every", "sweep_interval"):
            if key in obj:
                val = _extract_interval_seconds(obj[key])
                if val is not None:
                    return val
        for key in ("spec", "schedule"):
            if key in obj:
                val = _extract_interval_seconds(obj[key])
                if val is not None:
                    return val
        intervals = obj.get("intervals")
        if isinstance(intervals, (list, tuple)) and intervals:
            return _extract_interval_seconds(intervals[0])
        return None

    for attr in ("interval_seconds",):
        if hasattr(obj, attr):
            return float(getattr(obj, attr))
    for attr in ("interval_minutes", "sweep_interval_minutes"):
        if hasattr(obj, attr):
            return float(getattr(obj, attr)) * 60.0
    for attr in ("every", "interval", "sweep_interval", "spec", "schedule"):
        if hasattr(obj, attr):
            val = _extract_interval_seconds(getattr(obj, attr))
            if val is not None:
                return val
    intervals = getattr(obj, "intervals", None)
    if intervals:
        first = intervals[0]
        return _extract_interval_seconds(first)
    return None


def _make_gate_b_spy(real_fn: Any, calls: list[tuple[tuple[Any, ...], dict[str, Any]]]) -> Any:
    result = {
        "decision": "dry_run",
        "dry_run": True,
        "merged": False,
        "gates_green": True,
    }
    if inspect.iscoroutinefunction(real_fn):
        async def _async_spy(*args: Any, **kwargs: Any) -> dict[str, Any]:
            calls.append((args, kwargs))
            return dict(result)

        return _async_spy

    def _sync_spy(*args: Any, **kwargs: Any) -> dict[str, Any]:
        calls.append((args, kwargs))
        return dict(result)

    return _sync_spy


class _FakeTemporalClient:
    """In-memory Temporal client spy for testing schedule registration offline."""

    def __init__(self, namespace: str = TEMPORAL_NAMESPACE) -> None:
        self.namespace = namespace
        self.created_schedules: list[dict[str, Any]] = []

    async def create_schedule(self, id: str, schedule: Any, **kwargs: Any) -> Any:
        self.created_schedules.append(
            {"id": id, "schedule": schedule, "kwargs": kwargs}
        )
        return {"id": id, "schedule": schedule}

    def get_schedule_handle(self, id: str) -> Any:
        raise LookupError(f"Schedule {id} does not exist yet")


def _call_with_supported_kwargs(fn: Any, *args: Any, **kwargs: Any) -> Any:
    sig = inspect.signature(fn)
    accepts_var_kw = any(
        p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()
    )
    if accepts_var_kw:
        filtered = kwargs
    else:
        filtered = {k: v for k, v in kwargs.items() if k in sig.parameters}
    return _maybe_await(fn(*args, **filtered))


def _load_config_with_env(
    load_cfg: Any,
    monkeypatch: pytest.MonkeyPatch,
    *,
    live_merge: bool | None = None,
) -> Any:
    """Load activation config cleanly using env overrides or constructor kwargs."""
    env_map: dict[str, str] = {}
    if live_merge is True:
        env_map = {"GATE_B_LIVE_MERGE": "true", "GATE_B_DRY_RUN": "false"}
    elif live_merge is False:
        env_map = {"GATE_B_LIVE_MERGE": "false", "GATE_B_DRY_RUN": "true"}

    with monkeypatch.context() as mp:
        for key in ("GATE_B_LIVE_MERGE", "GATE_B_DRY_RUN", "GATE_B_MODE"):
            mp.delenv(key, raising=False)
        for key, value in env_map.items():
            mp.setenv(key, value)

        sig = inspect.signature(load_cfg)
        params = sig.parameters
        if "env" in params:
            return _maybe_await(load_cfg(env=dict(env_map)))
        if inspect.isclass(load_cfg) and live_merge is not None:
            kwargs: dict[str, Any] = {}
            if "live_merge_enabled" in params:
                kwargs["live_merge_enabled"] = live_merge
            if "dry_run" in params:
                kwargs["dry_run"] = not live_merge
            return load_cfg(**kwargs)
        return _call_with_supported_kwargs(load_cfg)


def _all_green_gates() -> dict[str, Any]:
    return {
        "ci_green": True,
        "bundle_line_coverage": 90.0,
        "module_line_coverage": {
            "gate_b": 92.0,
            "gate_b_activation": 91.0,
        },
        "tests_intact": True,
        "cumulative_regression_green": True,
        "open_blockers": 0,
    }


def _baseline_all_green() -> dict[str, bool]:
    return {"OPF#94": True, "CON#24": True, "CON#26": True}


def test_schedule_wiring_exists_and_uses_30_minute_interval() -> None:
    """Temporal schedule gate-b-automerge-sweep must exist outside gate_b.py on a 30-min cadence."""
    repo_root = _find_repo_root()
    _ensure_src_on_path(repo_root)

    gate_b = importlib.import_module("orchestrator.gate_b")
    assert callable(getattr(gate_b, "evaluate_and_execute_gate_b", None)), (
        "PR #48 prerequisite missing: orchestrator.gate_b.evaluate_and_execute_gate_b"
    )
    assert hasattr(gate_b, "gate_b_automerge_gates"), (
        "PR #48 prerequisite missing: orchestrator.gate_b.gate_b_automerge_gates"
    )

    wiring_files, wiring_modules = _load_wiring_modules(repo_root)

    has_real_call = False
    for path in wiring_files:
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Call):
                fn = node.func
                if (
                    (isinstance(fn, ast.Name) and fn.id == "evaluate_and_execute_gate_b")
                    or (
                        isinstance(fn, ast.Attribute)
                        and fn.attr == "evaluate_and_execute_gate_b"
                    )
                ):
                    has_real_call = True
                    break
    assert has_real_call, (
        "No module outside gate_b.py actually calls evaluate_and_execute_gate_b."
    )

    _, register_fn = _find_attr_across(
        wiring_modules,
        ("register_gate_b_schedule", "ensure_gate_b_schedule", "create_gate_b_schedule"),
    )
    _, build_fn = _find_attr_across(
        wiring_modules,
        ("build_gate_b_schedule", "get_gate_b_schedule_spec", "build_gate_b_schedule_spec"),
    )
    assert register_fn is not None or build_fn is not None, (
        "Expected schedule registration or builder hook "
        "(register_gate_b_schedule / build_gate_b_schedule) in activation wiring."
    )

    registered_id: str | None = None
    schedule_obj: Any = None
    namespace: str | None = None

    if register_fn is not None:
        fake_client = _FakeTemporalClient(namespace=TEMPORAL_NAMESPACE)
        _call_with_supported_kwargs(register_fn, fake_client, namespace=TEMPORAL_NAMESPACE)
        assert fake_client.created_schedules, (
            "register_gate_b_schedule did not register any schedule on the Temporal client."
        )
        record = fake_client.created_schedules[0]
        registered_id = record["id"]
        schedule_obj = record["schedule"]
        namespace = _get_field(schedule_obj, "namespace", default=fake_client.namespace)
    elif build_fn is not None:
        schedule_obj = _call_with_supported_kwargs(build_fn)
        registered_id = _get_field(schedule_obj, "id", "schedule_id")
        namespace = _get_field(schedule_obj, "namespace", default=TEMPORAL_NAMESPACE)

    assert registered_id == SCHEDULE_ID, (
        f"Expected schedule ID '{SCHEDULE_ID}', got '{registered_id}'."
    )
    assert namespace == TEMPORAL_NAMESPACE, (
        f"Expected Temporal namespace '{TEMPORAL_NAMESPACE}', got '{namespace}'."
    )

    interval_seconds = _extract_interval_seconds(schedule_obj)
    assert interval_seconds == SWEEP_INTERVAL_SECONDS, (
        f"Expected 30-minute sweep interval ({SWEEP_INTERVAL_SECONDS}s), "
        f"got {interval_seconds}s from schedule spec."
    )


def test_sweep_execution_invokes_gate_b_evaluate_and_execute(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Running a Gate B sweep must invoke gate_b.evaluate_and_execute_gate_b in dry-run by default."""
    repo_root = _find_repo_root()
    _, wiring_modules = _load_wiring_modules(repo_root)
    gate_b = importlib.import_module("orchestrator.gate_b")

    _, sweep_fn = _find_attr_across(
        wiring_modules,
        ("run_gate_b_sweep", "execute_gate_b_sweep", "gate_b_sweep"),
    )
    assert callable(sweep_fn), (
        "Expected callable sweep entrypoint (run_gate_b_sweep) in activation wiring."
    )

    calls: list[tuple[tuple[Any, ...], dict[str, Any]]] = []
    spy = _make_gate_b_spy(gate_b.evaluate_and_execute_gate_b, calls)
    monkeypatch.setattr(gate_b, "evaluate_and_execute_gate_b", spy)
    for mod in wiring_modules:
        if hasattr(mod, "evaluate_and_execute_gate_b"):
            monkeypatch.setattr(mod, "evaluate_and_execute_gate_b", spy)

    for env_key in ("GATE_B_LIVE_MERGE", "GATE_B_DRY_RUN", "GATE_B_MODE"):
        monkeypatch.delenv(env_key, raising=False)

    candidate_prs = [
        {"repo": "OPF", "number": 94, "pr_key": "OPF#94"},
        {"repo": "CON", "number": 24, "pr_key": "CON#24"},
        {"repo": "CON", "number": 26, "pr_key": "CON#26"},
    ]
    _call_with_supported_kwargs(sweep_fn, candidate_prs)

    assert len(calls) >= 1, (
        "Executing the Gate B sweep did not call gate_b.evaluate_and_execute_gate_b."
    )


def test_pr_check_events_trigger_gate_b_evaluation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Completed green PR check events must trigger Gate B; failed checks must never live-merge."""
    repo_root = _find_repo_root()
    _, wiring_modules = _load_wiring_modules(repo_root)
    gate_b = importlib.import_module("orchestrator.gate_b")

    _, event_fn = _find_attr_across(
        wiring_modules,
        (
            "handle_pr_check_event",
            "on_pr_check_event",
            "dispatch_pr_check_event",
            "handle_github_check_event",
        ),
    )
    assert callable(event_fn), (
        "Expected PR check event handler (handle_pr_check_event) in activation wiring."
    )

    calls: list[tuple[tuple[Any, ...], dict[str, Any]]] = []
    spy = _make_gate_b_spy(gate_b.evaluate_and_execute_gate_b, calls)
    monkeypatch.setattr(gate_b, "evaluate_and_execute_gate_b", spy)
    for mod in wiring_modules:
        if hasattr(mod, "evaluate_and_execute_gate_b"):
            monkeypatch.setattr(mod, "evaluate_and_execute_gate_b", spy)

    green_event = {
        "event_type": "check_suite",
        "action": "completed",
        "conclusion": "success",
        "repository": "COPUR/OPF",
        "repo": "OPF",
        "pr_number": 94,
        "pr_key": "OPF#94",
    }
    _call_with_supported_kwargs(event_fn, green_event)
    assert len(calls) >= 1, (
        "Completed successful PR check event did not invoke Gate B evaluation."
    )

    calls.clear()
    failed_event = {
        "event_type": "check_run",
        "action": "completed",
        "conclusion": "failure",
        "repository": "COPUR/CON",
        "repo": "CON",
        "pr_number": 24,
        "pr_key": "CON#24",
    }
    outcome = _call_with_supported_kwargs(event_fn, failed_event)
    merged = bool(_get_field(outcome, "merged", "live_merge_executed", default=False))
    assert not merged, "Failed PR check event must never execute a live merge."


def test_dry_run_default_holds_until_three_baseline_prs_pass_one_green_sweep(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Merges stay in dry-run until one green sweep covers OPF #94, CON #24, and CON #26."""
    repo_root = _find_repo_root()
    _, wiring_modules = _load_wiring_modules(repo_root)

    for env_key in ("GATE_B_LIVE_MERGE", "GATE_B_DRY_RUN", "GATE_B_MODE"):
        monkeypatch.delenv(env_key, raising=False)

    _, baseline_const = _find_attr_across(
        wiring_modules,
        ("REQUIRED_DRY_RUN_BASELINE_PRS", "BASELINE_DRY_RUN_PRS", "DRY_RUN_GATE_PRS"),
    )
    assert baseline_const is not None, (
        "Expected REQUIRED_DRY_RUN_BASELINE_PRS constant listing OPF #94, CON #24, CON #26."
    )
    normalized_required = {_normalize_pr_key(item) for item in baseline_const}
    assert set(REQUIRED_BASELINE_PRS).issubset(normalized_required), (
        f"Baseline dry-run PR list must include {REQUIRED_BASELINE_PRS}, "
        f"got {sorted(normalized_required)}."
    )

    _, load_cfg = _find_attr_across(
        wiring_modules, ("load_gate_b_config", "GateBActivationConfig")
    )
    _, resolve_mode = _find_attr_across(
        wiring_modules,
        ("resolve_gate_b_execution_mode", "evaluate_live_merge_eligibility"),
    )
    assert callable(load_cfg), "Expected load_gate_b_config or GateBActivationConfig."
    assert callable(resolve_mode), "Expected resolve_gate_b_execution_mode."

    default_cfg = _load_config_with_env(load_cfg, monkeypatch, live_merge=None)
    assert bool(_get_field(default_cfg, "dry_run", default=True)) is True
    assert bool(_get_field(default_cfg, "live_merge_enabled", default=False)) is False

    # Request live via config BEFORE baseline sweep is green -> must remain dry-run.
    live_requested_cfg = _load_config_with_env(load_cfg, monkeypatch, live_merge=True)
    no_baseline = _call_with_supported_kwargs(
        resolve_mode,
        live_requested_cfg,
        {},
        gates=_all_green_gates(),
        source="config:GATE_B_LIVE_MERGE",
    )
    assert bool(_get_field(no_baseline, "live_merge", "live_merge_allowed", default=False)) is False
    assert bool(_get_field(no_baseline, "dry_run", default=True)) is True

    # Partial green (only 2 of 3 PRs green) -> must still remain dry-run.
    partial_baseline = _call_with_supported_kwargs(
        resolve_mode,
        live_requested_cfg,
        {"OPF#94": True, "CON#24": True, "CON#26": False},
        gates=_all_green_gates(),
        source="config:GATE_B_LIVE_MERGE",
    )
    assert (
        bool(_get_field(partial_baseline, "live_merge", "live_merge_allowed", default=False))
        is False
    )
    assert bool(_get_field(partial_baseline, "dry_run", default=True)) is True

    # All 3 PRs green, but config STILL at default -> must stay dry-run until config switches on.
    default_after_green = _call_with_supported_kwargs(
        resolve_mode,
        default_cfg,
        _baseline_all_green(),
        gates=_all_green_gates(),
    )
    assert (
        bool(
            _get_field(
                default_after_green, "live_merge", "live_merge_allowed", default=False
            )
        )
        is False
    )
    assert bool(_get_field(default_after_green, "dry_run", default=True)) is True


def test_live_merge_switches_on_only_via_config_after_green_dry_run(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """After green dry-run on OPF #94, CON #24, CON #26, live merge is controlled strictly via config."""
    repo_root = _find_repo_root()
    _, wiring_modules = _load_wiring_modules(repo_root)

    _, load_cfg = _find_attr_across(
        wiring_modules, ("load_gate_b_config", "GateBActivationConfig")
    )
    _, resolve_mode = _find_attr_across(
        wiring_modules,
        ("resolve_gate_b_execution_mode", "evaluate_live_merge_eligibility"),
    )
    assert callable(load_cfg) and callable(resolve_mode)

    # Verify clean environment keeps code default in dry-run (not flipped ad hoc).
    default_cfg = _load_config_with_env(load_cfg, monkeypatch, live_merge=None)
    assert bool(_get_field(default_cfg, "live_merge_enabled", default=False)) is False

    # Enable live via config after green baseline -> live mode activates.
    live_cfg = _load_config_with_env(load_cfg, monkeypatch, live_merge=True)
    live_decision = _call_with_supported_kwargs(
        resolve_mode,
        live_cfg,
        _baseline_all_green(),
        gates=_all_green_gates(),
        source="config:GATE_B_LIVE_MERGE",
    )
    assert bool(_get_field(live_decision, "live_merge", "live_merge_allowed", default=False)) is True
    assert bool(_get_field(live_decision, "dry_run", default=False)) is False

    # Switching config back to dry-run immediately disables live mode.
    reverted_cfg = _load_config_with_env(load_cfg, monkeypatch, live_merge=False)
    reverted_decision = _call_with_supported_kwargs(
        resolve_mode,
        reverted_cfg,
        _baseline_all_green(),
        gates=_all_green_gates(),
    )
    assert (
        bool(
            _get_field(reverted_decision, "live_merge", "live_merge_allowed", default=False)
        )
        is False
    )
    assert bool(_get_field(reverted_decision, "dry_run", default=True)) is True


@pytest.mark.parametrize(
    "gate_mutation,reason",
    [
        ({"ci_green": False}, "CI red"),
        ({"bundle_line_coverage": 84.9}, "bundle coverage below 85%"),
        (
            {"module_line_coverage": {"gate_b": 92.0, "gate_b_activation": 84.5}},
            "per-module coverage below 85%",
        ),
        ({"tests_intact": False}, "test deleted, skipped, or weakened"),
        ({"cumulative_regression_green": False}, "cumulative regression red"),
        ({"open_blockers": 1}, "open BLOCKER present"),
    ],
)
def test_all_merge_gates_remain_required_when_live_mode_enabled(
    monkeypatch: pytest.MonkeyPatch,
    gate_mutation: dict[str, Any],
    reason: str,
) -> None:
    """Every merge gate must remain mandatory even after live mode is enabled via config."""
    repo_root = _find_repo_root()
    _, wiring_modules = _load_wiring_modules(repo_root)

    _, load_cfg = _find_attr_across(
        wiring_modules, ("load_gate_b_config", "GateBActivationConfig")
    )
    _, resolve_mode = _find_attr_across(
        wiring_modules,
        ("resolve_gate_b_execution_mode", "evaluate_live_merge_eligibility"),
    )
    assert callable(load_cfg) and callable(resolve_mode)

    live_cfg = _load_config_with_env(load_cfg, monkeypatch, live_merge=True)
    failing_gates = _all_green_gates()
    failing_gates.update(gate_mutation)

    decision = _call_with_supported_kwargs(
        resolve_mode,
        live_cfg,
        _baseline_all_green(),
        gates=failing_gates,
        source="config:GATE_B_LIVE_MERGE",
    )
    assert (
        bool(_get_field(decision, "live_merge", "live_merge_allowed", default=False))
        is False
    ), f"Live merge must be blocked when {reason}."


def test_kaneo_switch_record_hook_emits_timestamp_and_source(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Switching live merges on must record timestamp and source via the Kaneo hook."""
    repo_root = _find_repo_root()
    _, wiring_modules = _load_wiring_modules(repo_root)

    _, load_cfg = _find_attr_across(
        wiring_modules, ("load_gate_b_config", "GateBActivationConfig")
    )
    _, resolve_mode = _find_attr_across(
        wiring_modules,
        ("resolve_gate_b_execution_mode", "evaluate_live_merge_eligibility"),
    )
    _, record_hook = _find_attr_across(
        wiring_modules,
        ("record_live_merge_switch", "record_gate_b_live_switch"),
    )
    assert callable(load_cfg) and callable(resolve_mode), (
        "Expected activation config and execution-mode resolver in wiring."
    )

    recorded_events: list[dict[str, Any]] = []

    def _fake_kaneo_recorder(payload: dict[str, Any]) -> dict[str, Any]:
        recorded_events.append(dict(payload))
        return dict(payload)

    # Dry-run stay (partial baseline) must NOT emit a live-merge switch record.
    live_cfg = _load_config_with_env(load_cfg, monkeypatch, live_merge=True)
    dry_decision = _call_with_supported_kwargs(
        resolve_mode,
        live_cfg,
        {"OPF#94": True, "CON#24": True, "CON#26": False},
        gates=_all_green_gates(),
        kaneo_recorder=_fake_kaneo_recorder,
        source="config:GATE_B_LIVE_MERGE",
    )
    assert not recorded_events and not _get_field(dry_decision, "kaneo_record"), (
        "Kaneo live-switch record must not be emitted while Gate B stays in dry-run."
    )

    # Full green baseline + live config switch MUST emit Kaneo record with time and source.
    live_decision = _call_with_supported_kwargs(
        resolve_mode,
        live_cfg,
        _baseline_all_green(),
        gates=_all_green_gates(),
        kaneo_recorder=_fake_kaneo_recorder,
        source="config:GATE_B_LIVE_MERGE",
    )
    if not recorded_events:
        embedded = _get_field(live_decision, "kaneo_record")
        if isinstance(embedded, dict):
            recorded_events.append(dict(embedded))
    if not recorded_events and callable(record_hook):
        _call_with_supported_kwargs(
            record_hook,
            _fake_kaneo_recorder,
            source="config:GATE_B_LIVE_MERGE",
            baseline_prs=REQUIRED_BASELINE_PRS,
        )

    assert len(recorded_events) >= 1, (
        "Expected Kaneo record hook to capture the live-merge switch event."
    )
    event = recorded_events[0]
    raw_time = _get_field(event, "switched_at", "timestamp", "time")
    raw_source = _get_field(event, "source", "switch_source")

    if isinstance(raw_time, datetime):
        parsed_dt = raw_time
    else:
        assert isinstance(raw_time, str) and raw_time.strip(), (
            f"Kaneo live-switch record must include a timestamp; got {event!r}."
        )
        parsed_dt = datetime.fromisoformat(raw_time.replace("Z", "+00:00"))
    assert parsed_dt is not None

    assert raw_source == "config:GATE_B_LIVE_MERGE", (
        f"Kaneo live-switch record must preserve source; got {raw_source!r}."
    )
