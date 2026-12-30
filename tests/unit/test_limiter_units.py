"""Unit: global heavy-slot limiter whose capacity comes from mac_guard."""
import os, pathlib, sys, time
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[2] / "src"))
from orchestrator import limiter as L

LIM = {"slots_max": 2, "slots_under_pressure": 1, "swap_pressure_mb": 12000, "stale_seconds": 60}


def test_capacity_from_guard():
    assert L.capacity({"ok": False}, LIM) == 0
    assert L.capacity({"ok": True, "swap_used_mb": 17000}, LIM) == 1
    assert L.capacity({"ok": True, "swap_used_mb": 100}, LIM) == 2
    assert L.capacity({"ok": True}, LIM) == 2


def test_slots_acquire_release_and_capacity_bound(tmp_path):
    s = L.HeavySlots(tmp_path, 60)
    a = s.acquire(2, "den"); b = s.acquire(2, "con")
    assert {a, b} == {0, 1} and s.acquire(2, "x") is None and s.acquire(0, "x") is None
    s.release(a); assert s.acquire(2, "y") == a
    assert s.holders() == {a: "y", b: "con"}
    s.touch(b); s.release(99)


def test_stale_slot_is_reclaimed(tmp_path):
    s = L.HeavySlots(tmp_path, 1)
    a = s.acquire(1, "dead")
    old = time.time() - 10; os.utime(tmp_path / f"slot-{a}", (old, old))
    assert s.acquire(1, "alive") == a


# ---- 9 Dec 2026 (the owner's decision 3): the command runner waits for a slot when mac_guard defers
import pytest


def test_slot_waits_while_mac_guard_defers_then_runs(tmp_path):
    guards = iter([{"ok": False}, {"ok": False}, {"ok": True, "swap_used_mb": 1}])
    sleeps = []
    with L.slot("den", lambda: next(guards), L.HeavySlots(tmp_path, 60), LIM, wait_s=100, poll_s=5, sleep=sleeps.append, clock=iter(range(0, 1000)).__next__) as i:
        assert i == 0 and (tmp_path / "slot-0").exists()
    assert sleeps == [5, 5] and not (tmp_path / "slot-0").exists()


def test_slot_times_out_with_a_clear_error_and_releases_on_exception(tmp_path):
    with pytest.raises(L.SlotTimeout, match="mac_guard defers"):
        with L.slot("den", lambda: {"ok": False}, L.HeavySlots(tmp_path, 60), LIM, wait_s=3, poll_s=1, sleep=lambda s: None, clock=iter(range(0, 100)).__next__):
            pass
    s = L.HeavySlots(tmp_path, 60); s.acquire(1, "other")
    with pytest.raises(L.SlotTimeout, match="no free heavy slot"):
        with L.slot("den", lambda: {"ok": True, "swap_used_mb": 99999}, s, LIM, wait_s=2, poll_s=1, sleep=lambda s: None, clock=iter(range(0, 100)).__next__):
            pass
    s.release(0)
    with pytest.raises(RuntimeError):
        with L.slot("den", lambda: {"ok": True}, s, LIM, wait_s=2, poll_s=1, sleep=lambda s: None):
            raise RuntimeError("boom")
    assert s.holders() == {}
