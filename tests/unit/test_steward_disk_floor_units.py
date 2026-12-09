"""Unit: mac_guard refuses new heavy jobs when free disk is below the configured floor (default 20 GiB); cleanup is not blocked."""
import json, pathlib, sys, types
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[2] / "src"))
import pytest
from orchestrator import limiter as L, config as C

LIM = {"slots_max": 2, "slots_under_pressure": 1, "swap_pressure_mb": 12000, "refuse_heavy_below_free_gib": 20}


def test_floor_turns_an_ok_guard_into_a_refusal():
    g = L.disk_floor({"ok": True, "reason": "safe"}, free_gib=12.5, floor=20)
    assert g["ok"] is False and "12.5" in g["reason"] and g["free_gib"] == 12.5
    assert L.capacity(g, LIM) == 0


def test_above_floor_keeps_the_guard_unchanged():
    g = L.disk_floor({"ok": True, "reason": "safe"}, free_gib=31.0, floor=20)
    assert g == {"ok": True, "reason": "safe"} and L.capacity(g, LIM) == 2


def test_capacity_also_refuses_when_only_free_gib_is_reported():
    assert L.capacity({"ok": True, "free_gib": 5}, LIM) == 0
    assert L.capacity({"ok": True, "free_gib": None}, LIM) == 2


def test_floor_is_configurable_through_the_single_loader(tmp_path):
    import yaml
    d = yaml.safe_load((C.ROOT / "config/artifact-lifecycle.yaml").read_text())
    d["safety"]["mac_guard"]["refuse_heavy_below_free_gib"] = 25
    lf = tmp_path / "lf.yaml"; lf.write_text(yaml.safe_dump(d))
    main = tmp_path / "o.yaml"; main.write_text(yaml.safe_dump({"paths": {"lifecycle": str(lf)}}))
    assert C.load(main)["limiter"]["refuse_heavy_below_free_gib"] == 25
    assert C.load()["limiter"]["refuse_heavy_below_free_gib"] == 20


def test_activities_mac_guard_applies_the_floor(monkeypatch):
    from orchestrator import activities as A
    monkeypatch.setattr(A, "_run", lambda *a, **k: (0, json.dumps({"ok": True, "reason": "safe"}), ""))
    monkeypatch.setattr(A, "_free_gib", lambda: 3.0)
    g = A.mac_guard()
    assert g["ok"] is False and g["free_gib"] == 3.0 and "free disk" in g["reason"]
    monkeypatch.setattr(A, "_free_gib", lambda: 300.0)
    assert A.mac_guard()["ok"] is True
