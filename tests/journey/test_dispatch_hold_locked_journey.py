"""Locked behavioural journey tests for garbage collector dispatch-hold handling.

This file is copied byte-for-byte into the target repository and must never be
edited, skipped, or weakened. On unmodified main it fails because the
orchestrator does not yet honour the garbage collector dispatch-hold flag.
"""

from __future__ import annotations

import builtins
import errno
import importlib
import inspect
import logging
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import pytest


def _load_dispatch_hold() -> Any:
    """Import the dispatch-hold module; fail cleanly when behaviour is absent."""
    try:
        return importlib.import_module("orchestrator.dispatch_hold")
    except ModuleNotFoundError as exc:
        pytest.fail(
            "Expected orchestrator.dispatch_hold to implement garbage "
            f"collector dispatch-hold behaviour: {exc}"
        )


def _load_module(module_name: str) -> Any:
    try:
        return importlib.import_module(module_name)
    except ModuleNotFoundError as exc:
        pytest.fail(f"Expected module {module_name} to be importable: {exc}")


def _assert_no_paths(text: str, forbidden_tokens: list[str]) -> None:
    """Ensure no file paths, directory paths, or path separators leak into comments."""
    assert chr(47) not in text, f"Unexpected path separator in comment: {text!r}"
    assert chr(92) not in text, f"Unexpected backslash separator in comment: {text!r}"
    for token in forbidden_tokens:
        if token:
            assert token not in text, (
                f"Unexpected path token leaked into comment: {text!r}"
            )


class _MutableClock:
    """Deterministic UTC clock for verifying TSI comment timestamps."""

    def __init__(self, current: datetime) -> None:
        self._current = current

    def set(self, new_time: datetime) -> None:
        self._current = new_time

    def __call__(self) -> datetime:
        return self._current


def test_flag_absent_allows_dispatch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """When the configured dispatch-hold flag is absent, dispatch proceeds."""
    mod = _load_dispatch_hold()
    flag_file = tmp_path.joinpath("gc_flag")
    monkeypatch.setenv(mod.GC_DISPATCH_HOLD_ENV_VAR, str(flag_file))

    dispatched_cards: list[str] = []
    comments: list[tuple[str, str]] = []

    gate = mod.DispatchHoldGate(
        comment_sink=lambda card, body: comments.append((card, body)),
        dispatcher=lambda card: dispatched_cards.append(card),
        wip_limit=2,
    )

    gate.enqueue("PLT-901")
    started = gate.tick()

    assert started == ["PLT-901"]
    assert dispatched_cards == ["PLT-901"]
    assert "PLT-901" in gate.in_flight
    assert list(gate.queued) == []
    assert len(gate.failed) == 0
    assert gate.is_held is False
    assert comments == []


def test_flag_present_holds_new_dispatch_and_keeps_inflight_running(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """When the flag is present, new work stays queued (not failed) and in-flight work continues."""
    mod = _load_dispatch_hold()
    flag_file = tmp_path.joinpath("gc_flag")
    monkeypatch.setenv(mod.GC_DISPATCH_HOLD_ENV_VAR, str(flag_file))

    dispatched_cards: list[str] = []
    comments: list[tuple[str, str]] = []

    gate = mod.DispatchHoldGate(
        comment_sink=lambda card, body: comments.append((card, body)),
        dispatcher=lambda card: dispatched_cards.append(card),
        wip_limit=3,
    )

    # First card starts while the flag is absent.
    gate.enqueue("PLT-901")
    assert gate.tick() == ["PLT-901"]
    assert "PLT-901" in gate.in_flight

    # Garbage collector sets the dispatch-hold flag with an ISO-8601 timestamp line.
    flag_file.write_text("2026-12-25T18:20:00Z\n", encoding="utf-8")

    # New cards arrive while the flag is present.
    gate.enqueue("PLT-902")
    gate.enqueue("PLT-903")
    assert gate.tick() == []

    assert gate.is_held is True
    assert list(gate.queued) == ["PLT-902", "PLT-903"]
    assert dispatched_cards == ["PLT-901"]
    assert "PLT-901" in gate.in_flight
    assert len(gate.failed) == 0

    # In-flight work can finish normally while new dispatches remain held.
    gate.complete("PLT-901")
    assert "PLT-901" not in gate.in_flight
    assert gate.tick() == []
    assert list(gate.queued) == ["PLT-902", "PLT-903"]
    assert len(gate.failed) == 0


def test_flag_cleared_resumes_held_dispatches_in_queue_order(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Once the flag clears, held jobs resume automatically in preserved queue order."""
    mod = _load_dispatch_hold()
    flag_file = tmp_path.joinpath("gc_flag")
    flag_file.write_text("2026-12-25T18:20:00Z\n", encoding="utf-8")
    monkeypatch.setenv(mod.GC_DISPATCH_HOLD_ENV_VAR, str(flag_file))

    dispatched_cards: list[str] = []
    comments: list[tuple[str, str]] = []

    gate = mod.DispatchHoldGate(
        comment_sink=lambda card, body: comments.append((card, body)),
        dispatcher=lambda card: dispatched_cards.append(card),
        wip_limit=2,
    )

    gate.enqueue("PLT-911")
    gate.enqueue("PLT-912")
    gate.enqueue("PLT-913")

    # Multiple ticks during hysteresis keep all cards held in queue order.
    assert gate.tick() == []
    assert gate.tick() == []
    assert list(gate.queued) == ["PLT-911", "PLT-912", "PLT-913"]
    assert len(gate.failed) == 0

    # Flag clears; held jobs resume automatically in queue order up to WIP.
    flag_file.unlink()
    assert gate.tick() == ["PLT-911", "PLT-912"]
    assert gate.is_held is False
    assert list(gate.queued) == ["PLT-913"]
    assert len(gate.failed) == 0

    # Freeing one WIP slot dispatches the remaining held card in order.
    gate.complete("PLT-911")
    assert gate.tick() == ["PLT-913"]
    assert dispatched_cards == ["PLT-911", "PLT-912", "PLT-913"]
    assert list(gate.queued) == []
    assert len(gate.failed) == 0


def test_hold_and_release_each_produce_one_kaneo_comment_in_tsi_without_paths(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Each hold and each release emits one Kaneo comment with TSI time, logical name, and no paths."""
    mod = _load_dispatch_hold()
    flag_file = tmp_path.joinpath("gc_flag")
    monkeypatch.setenv(mod.GC_DISPATCH_HOLD_ENV_VAR, str(flag_file))

    clock = _MutableClock(datetime(2026, 12, 25, 18, 20, 0, tzinfo=timezone.utc))
    dispatched_cards: list[str] = []
    comments: list[tuple[str, str]] = []

    gate = mod.DispatchHoldGate(
        comment_sink=lambda card, body: comments.append((card, body)),
        dispatcher=lambda card: dispatched_cards.append(card),
        clock=clock,
        wip_limit=2,
    )

    # Cycle 1: hold then repeated ticks while held, then release then extra unheld tick.
    flag_file.write_text("2026-12-25T18:20:00Z\n", encoding="utf-8")
    gate.enqueue("PLT-921")
    assert gate.tick() == []

    clock.set(datetime(2026, 12, 25, 18, 22, 0, tzinfo=timezone.utc))
    assert gate.tick() == []
    assert gate.tick() == []
    assert len(comments) == 1

    flag_file.unlink()
    clock.set(datetime(2026, 12, 25, 18, 25, 0, tzinfo=timezone.utc))
    assert gate.tick() == ["PLT-921"]

    clock.set(datetime(2026, 12, 25, 18, 26, 0, tzinfo=timezone.utc))
    assert gate.tick() == []
    assert len(comments) == 2

    hold_card, hold_body = comments[0]
    release_card, release_body = comments[1]

    assert hold_card == "PLT-921"
    assert release_card == "PLT-921"
    assert mod.GC_DISPATCH_HOLD_LOGICAL_NAME == "gc-dispatch-hold"
    assert mod.GC_DISPATCH_HOLD_LOGICAL_NAME in hold_body
    assert mod.GC_DISPATCH_HOLD_LOGICAL_NAME in release_body
    assert "TSI" in hold_body and "2026-12-25" in hold_body and "21:20" in hold_body
    assert "TSI" in release_body and "2026-12-25" in release_body and "21:25" in release_body
    assert any(word in hold_body.lower() for word in ("hold", "held"))
    assert any(word in release_body.lower() for word in ("release", "resum", "clear"))
    _assert_no_paths(hold_body, [str(flag_file), str(tmp_path)])
    _assert_no_paths(release_body, [str(flag_file), str(tmp_path)])

    # Cycle 2: a subsequent hold and release produces one new comment each.
    flag_file.write_text("2026-12-25T18:30:00Z\n", encoding="utf-8")
    clock.set(datetime(2026, 12, 25, 18, 30, 0, tzinfo=timezone.utc))
    gate.enqueue("PLT-922")
    assert gate.tick() == []
    assert len(comments) == 3

    flag_file.unlink()
    clock.set(datetime(2026, 12, 25, 18, 35, 0, tzinfo=timezone.utc))
    assert gate.tick() == ["PLT-922"]
    assert len(comments) == 4

    second_hold_body = comments[2][1]
    second_release_body = comments[3][1]
    assert "TSI" in second_hold_body and "21:30" in second_hold_body
    assert "TSI" in second_release_body and "21:35" in second_release_body
    _assert_no_paths(second_hold_body, [str(flag_file), str(tmp_path)])
    _assert_no_paths(second_release_body, [str(flag_file), str(tmp_path)])


def test_unreadable_flag_fails_open_and_logs_warning(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """An unreadable flag (PermissionError) is treated as not held and logs a warning."""
    mod = _load_dispatch_hold()
    restricted_dir = tmp_path.joinpath("collector_state")
    restricted_dir.mkdir(mode=0o700)
    flag_file = restricted_dir.joinpath("gc_flag")
    flag_file.write_text("2026-12-25T18:20:00Z\n", encoding="utf-8")
    monkeypatch.setenv(mod.GC_DISPATCH_HOLD_ENV_VAR, str(flag_file))

    dispatched_cards: list[str] = []
    comments: list[tuple[str, str]] = []

    gate = mod.DispatchHoldGate(
        comment_sink=lambda card, body: comments.append((card, body)),
        dispatcher=lambda card: dispatched_cards.append(card),
        wip_limit=2,
    )

    running_as_root = hasattr(os, "geteuid") and os.geteuid() == 0
    if running_as_root:
        targets = {os.fspath(flag_file), os.path.realpath(flag_file)}
        real_stat = os.stat
        real_open = builtins.open

        def _denied_stat(path: Any, *args: Any, **kwargs: Any) -> Any:
            if isinstance(path, (str, os.PathLike)) and os.fspath(path) in targets:
                raise PermissionError(errno.EACCES, "Permission denied")
            return real_stat(path, *args, **kwargs)

        def _denied_open(file: Any, *args: Any, **kwargs: Any) -> Any:
            if isinstance(file, (str, os.PathLike)) and os.fspath(file) in targets:
                raise PermissionError(errno.EACCES, "Permission denied")
            return real_open(file, *args, **kwargs)

        monkeypatch.setattr(os, "stat", _denied_stat)
        monkeypatch.setattr(builtins, "open", _denied_open)
    else:
        restricted_dir.chmod(0o000)

    try:
        with caplog.at_level(logging.WARNING):
            status = mod.probe_gc_dispatch_hold()
            gate.enqueue("PLT-931")
            started = gate.tick()
    finally:
        if not running_as_root:
            restricted_dir.chmod(0o700)

    assert status.held is False
    assert status.readable is False
    assert status.logical_name == mod.GC_DISPATCH_HOLD_LOGICAL_NAME
    assert started == ["PLT-931"]
    assert dispatched_cards == ["PLT-931"]
    assert len(gate.failed) == 0
    assert comments == []

    warning_messages = [
        record.getMessage()
        for record in caplog.records
        if record.levelno >= logging.WARNING
    ]
    assert warning_messages, "Unreadable flag must log a warning (do not swallow PermissionError)"
    assert any(
        mod.GC_DISPATCH_HOLD_LOGICAL_NAME in msg for msg in warning_messages
    ), f"Warning log must identify logical flag name: {warning_messages!r}"


def test_flag_location_read_from_configuration(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Flag location is read from Twelve-Factor configuration, never hard-coded."""
    mod = _load_dispatch_hold()
    flag_a = tmp_path.joinpath("configured_a")
    flag_b = tmp_path.joinpath("configured_b")
    flag_b.write_text("2026-12-25T18:20:00Z\n", encoding="utf-8")

    # Point configuration to absent location A while B exists -> proceeds.
    monkeypatch.setenv(mod.GC_DISPATCH_HOLD_ENV_VAR, str(flag_a))
    started_a: list[str] = []
    gate_a = mod.DispatchHoldGate(
        comment_sink=lambda _c, _b: None,
        dispatcher=lambda card: started_a.append(card),
        wip_limit=1,
    )
    gate_a.enqueue("PLT-941")
    assert gate_a.tick() == ["PLT-941"]
    assert started_a == ["PLT-941"]

    # Switch configuration to present location B -> holds, then resumes on removal.
    monkeypatch.setenv(mod.GC_DISPATCH_HOLD_ENV_VAR, str(flag_b))
    started_b: list[str] = []
    gate_b = mod.DispatchHoldGate(
        comment_sink=lambda _c, _b: None,
        dispatcher=lambda card: started_b.append(card),
        wip_limit=1,
    )
    gate_b.enqueue("PLT-942")
    assert gate_b.tick() == []
    assert list(gate_b.queued) == ["PLT-942"]

    flag_b.unlink()
    assert gate_b.tick() == ["PLT-942"]
    assert started_b == ["PLT-942"]

    # Unconfigured env var fails open with a warning (no hard-coded fallback path).
    monkeypatch.delenv(mod.GC_DISPATCH_HOLD_ENV_VAR, raising=False)
    started_unset: list[str] = []
    gate_unset = mod.DispatchHoldGate(
        comment_sink=lambda _c, _b: None,
        dispatcher=lambda card: started_unset.append(card),
        wip_limit=1,
    )
    with caplog.at_level(logging.WARNING):
        gate_unset.enqueue("PLT-943")
        assert gate_unset.tick() == ["PLT-943"]

    assert started_unset == ["PLT-943"]
    assert any(
        record.levelno >= logging.WARNING for record in caplog.records
    ), "Missing flag configuration must log a warning instead of falling back silently"


def test_existing_hold_markers_keep_current_behaviour(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Existing hold markers keep raising HoldBlockedError, including fail-closed on missing dir."""
    mod = _load_dispatch_hold()
    vm_dispatch = _load_module("orchestrator.vm_dispatch")

    flag_file = tmp_path.joinpath("gc_flag")
    monkeypatch.setenv(mod.GC_DISPATCH_HOLD_ENV_VAR, str(flag_file))
    assert mod.probe_gc_dispatch_hold().held is False

    hold_dir = tmp_path.joinpath("hold_markers")
    hold_dir.mkdir()

    global_marker = hold_dir.joinpath("GLOBAL.hold")
    global_marker.write_text("manual hold\n", encoding="utf-8")
    with pytest.raises(vm_dispatch.HoldBlockedError):
        vm_dispatch.check_hold_markers(hold_dir, "PLT", "PLT-951")
    global_marker.unlink()

    family_marker = hold_dir.joinpath("PLT.hold")
    family_marker.write_text("family hold\n", encoding="utf-8")
    with pytest.raises(vm_dispatch.HoldBlockedError):
        vm_dispatch.check_hold_markers(hold_dir, "PLT", "PLT-951")
    family_marker.unlink()

    missing_dir = tmp_path.joinpath("missing_hold_markers")
    with pytest.raises(vm_dispatch.HoldBlockedError):
        vm_dispatch.check_hold_markers(missing_dir, "PLT", "PLT-951")


def test_orchestrator_dispatch_path_integrates_dispatch_hold() -> None:
    """The orchestrator workflow or dispatch module wires the dispatch-hold gate."""
    _load_dispatch_hold()
    workflows = _load_module("orchestrator.workflows")
    vm_dispatch = _load_module("orchestrator.vm_dispatch")

    combined_source = (
        inspect.getsource(workflows) + "\n" + inspect.getsource(vm_dispatch)
    )
    integration_markers = (
        "dispatch_hold",
        "DispatchHoldGate",
        "probe_gc_dispatch_hold",
    )
    assert any(marker in combined_source for marker in integration_markers), (
        "orchestrator.workflows or orchestrator.vm_dispatch must integrate "
        "orchestrator.dispatch_hold before dispatching chief jobs"
    )
