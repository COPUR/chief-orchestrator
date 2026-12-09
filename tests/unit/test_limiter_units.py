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
