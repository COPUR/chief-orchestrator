"""Unit tests for PLT-152: Layer 2 nightly production-scale volume coverage for ai_inventory."""
from __future__ import annotations
import json
import pathlib
import sys

import pytest
import yaml

ROOT = pathlib.Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

from orchestrator import config as C  # noqa: E402
from orchestrator.chiefs import volume as V  # noqa: E402


def test_volume_config_loaded_and_validated(tmp_path):
    base = yaml.safe_load((ROOT / "config/orchestrator.yaml").read_text())
    cfg = C.load(path=ROOT / "config/orchestrator.yaml", env={})
    vol = cfg["chiefs"]["ai_inventory_volume"]
    assert vol == {
        "records": 10000,
        "seed": 42,
        "iterations": 12,
        "page_limit": 100,
        "max_p95_regression_pct": 10.0,
        "min_free_disk_gb": 5.0,
        "fault_delay_ms": 0,
        "baseline_file": "regression/ai-inventory-volume-baseline.json",
    }

    for bad in (
        {"records": 99},
        {"records": True},
        {"seed": "42"},
        {"iterations": 0},
        {"page_limit": 0},
        {"page_limit": 501},
        {"max_p95_regression_pct": -1},
        {"max_p95_regression_pct": False},
        {"min_free_disk_gb": -0.5},
        {"fault_delay_ms": -1},
        {"baseline_file": ""},
    ):
        doc = json.loads(json.dumps(base))
        doc["chiefs"]["ai_inventory_volume"] = bad
        p = tmp_path / "bad_vol.yaml"
        p.write_text(yaml.safe_dump(doc))
        with pytest.raises(C.ConfigError):
            C.load(path=p, env={})


def test_generate_synthetic_dataset_is_reproducible_skewed_and_synthetic(tmp_path):
    d1 = tmp_path / "r1"
    d2 = tmp_path / "r2"
    m1 = V.generate_dataset(d1, records=300, seed=7, now=1_700_000_000.0)
    m2 = V.generate_dataset(d2, records=300, seed=7, now=1_700_000_000.0)
    assert (d1 / "chiefs.json").read_text() == (d2 / "chiefs.json").read_text()
    assert m1 == m2
    assert m1["records"] == 300 and m1["seed"] == 7 and m1["bytes"] > 0

    doc = json.loads((d1 / "chiefs.json").read_text())
    chiefs = doc["chiefs"]
    assert len(chiefs) == 300
    assert all(rec["identity_ref"] == "vault:synth.test-token" for rec in chiefs.values())
    assert all(1 <= len(rec["ai_models"]) <= 6 for rec in chiefs.values())
    statuses = {rec["status"] for rec in chiefs.values()}
    etypes = {rec["entity_type"] for rec in chiefs.values()}
    assert statuses == {"live", "deregistered"}
    assert etypes == {"chief", "agent"}

    prov = m1["providers_summary"]
    assert prov["google"] > prov["local"]


def test_compare_baseline_enforces_p95_io_error_gates_and_ratchet():
    base = {"p95_ms": 100.0, "error_rate": 0.0, "reads_per_op": 1.0, "audits_per_write": 1.0}

    ok_within = {"p95_ms": 108.0, "error_rate": 0.0, "reads_per_op": 1.0, "audits_per_write": 1.0}
    c_within = V.compare_baseline(ok_within, base, max_p95_regression_pct=10.0)
    assert c_within["ok"] is True and c_within["should_ratchet"] is False

    better = {"p95_ms": 85.0, "error_rate": 0.0, "reads_per_op": 1.0, "audits_per_write": 1.0}
    c_better = V.compare_baseline(better, base, max_p95_regression_pct=10.0)
    assert c_better["ok"] is True and c_better["should_ratchet"] is True

    slow = {"p95_ms": 111.0, "error_rate": 0.0, "reads_per_op": 1.0, "audits_per_write": 1.0}
    assert V.compare_baseline(slow, base, max_p95_regression_pct=10.0)["ok"] is False

    err = {"p95_ms": 50.0, "error_rate": 0.05, "reads_per_op": 1.0, "audits_per_write": 1.0}
    assert V.compare_baseline(err, base)["ok"] is False

    io_bad = {"p95_ms": 50.0, "error_rate": 0.0, "reads_per_op": 2.0, "audits_per_write": 1.0}
    assert V.compare_baseline(io_bad, base)["ok"] is False

    audit_bad = {"p95_ms": 50.0, "error_rate": 0.0, "reads_per_op": 1.0, "audits_per_write": 2.0}
    assert V.compare_baseline(audit_bad, base)["ok"] is False


def test_volume_runner_checks_free_disk_cleans_up_dataset_and_detects_fault_injection(tmp_path, monkeypatch):
    cfg = C.load(path=ROOT / "config/orchestrator.yaml", env={})

    # Low free disk fails closed before dataset creation
    Usage = type("U", (), {"total": 100 * 1024**3, "used": 99 * 1024**3, "free": 1 * 1024**3})
    monkeypatch.setattr(V.shutil, "disk_usage", lambda _: Usage())
    with pytest.raises(RuntimeError, match="free disk"):
        V.run_volume_suite(cfg, records=100, iterations=2, tmp_parent=tmp_path)
    assert list(tmp_path.iterdir()) == []

    with pytest.raises(ValueError, match="min_free_disk_gb"):
        V.run_volume_suite(cfg, records=100, iterations=2, min_free_disk_gb=-0.1, tmp_parent=tmp_path)

    # 128 MiB container tmpfs (0.125 GiB) fails default 5.0 GiB guard, succeeds with min_free_disk_gb=0.05
    TmpfsUsage = type("U", (), {"total": 128 * 1024**2, "used": 1 * 1024**2, "free": 127 * 1024**2})
    monkeypatch.setattr(V.shutil, "disk_usage", lambda _: TmpfsUsage())
    with pytest.raises(RuntimeError, match="free disk"):
        V.run_volume_suite(cfg, records=100, iterations=2, tmp_parent=tmp_path)
    bounded = V.run_volume_suite(cfg, records=120, iterations=2, page_limit=50, min_free_disk_gb=0.05, tmp_parent=tmp_path)
    assert bounded["cleaned_up"] is True and list(tmp_path.iterdir()) == []

    # Sufficient free disk runs cleanly, cleans up temp dir, and slow-I/O fault increases p95
    OkUsage = type("U", (), {"total": 100 * 1024**3, "used": 50 * 1024**3, "free": 50 * 1024**3})
    monkeypatch.setattr(V.shutil, "disk_usage", lambda _: OkUsage())
    fast = V.run_volume_suite(cfg, records=150, iterations=4, page_limit=50, fault_delay_ms=0, tmp_parent=tmp_path)
    slow = V.run_volume_suite(cfg, records=150, iterations=4, page_limit=50, fault_delay_ms=15, tmp_parent=tmp_path)
    assert list(tmp_path.iterdir()) == []
    assert fast["cleaned_up"] is True and slow["cleaned_up"] is True
    assert slow["p95_ms"] >= fast["p95_ms"] + 10.0


def test_volume_compose_is_bounded_and_hardened():
    compose_path = ROOT / "deploy/chiefs/compose.volume.yaml"
    assert compose_path.exists()
    doc = yaml.safe_load(compose_path.read_text())
    svc = doc["services"]["ai-inventory-volume"]
    assert svc["mem_limit"] == "512m"
    assert svc["cpus"] == 1
    assert svc["pids_limit"] == 128
    assert svc["read_only"] is True
    assert svc["network_mode"] == "none"
    assert svc["user"] == "10001:10001"
    assert svc["cap_drop"] == ["ALL"]
    assert "no-new-privileges:true" in svc["security_opt"]
    assert "volume" in svc["profiles"]
    assert svc["tmpfs"]
    assert "../../regression:/app/regression:ro" in svc["volumes"]
    assert svc["command"] == [
        "python",
        "-m",
        "orchestrator.chiefs.volume",
        "--min-free-disk-gb",
        "0.05",
        "--baseline",
        "/app/regression/ai-inventory-volume-baseline.json",
    ]
    df = (ROOT / "deploy/intake/Dockerfile").read_text()
    assert "@sha256:" in df and ":latest" not in df
