"""Functional tests for PLT-152: 10,000-record Layer 2 volume run, baseline comparison & ratchet CLI."""
from __future__ import annotations
import io
import json
import os
import pathlib
import sys

import yaml

ROOT = pathlib.Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

from orchestrator import config as C  # noqa: E402
from orchestrator.chiefs import volume as V  # noqa: E402


def test_production_scale_10k_volume_run_meets_baseline_and_cleans_up(tmp_path):
    cfg = C.load(path=ROOT / "config/orchestrator.yaml", env={})
    res = V.run_volume_suite(cfg, tmp_parent=tmp_path)
    assert res["records"] == 10000
    assert res["error_rate"] == 0.0
    assert res["reads_per_op"] <= 1.0
    assert res["audits_per_write"] <= 1.0
    assert res["cleaned_up"] is True
    assert list(tmp_path.iterdir()) == []

    bpath = ROOT / cfg["chiefs"]["ai_inventory_volume"]["baseline_file"]
    baseline = V.load_baseline(bpath)
    cmp_res = V.compare_baseline(
        res,
        baseline,
        max_p95_regression_pct=cfg["chiefs"]["ai_inventory_volume"]["max_p95_regression_pct"],
    )
    assert cmp_res["ok"] is True, cmp_res


def test_volume_cli_entrypoint_runs_and_ratchets_atomically(tmp_path):
    base = yaml.safe_load((ROOT / "config/orchestrator.yaml").read_text())
    cfg_path = tmp_path / "orchestrator.yaml"
    cfg_path.write_text(yaml.safe_dump(base))
    env = {"PATH": os.environ["PATH"], "PYTHONPATH": str(ROOT / "src"), "CHIEF_CONFIG": str(cfg_path)}

    bpath = tmp_path / "baseline.json"
    bpath.write_text(json.dumps({"p95_ms": 5000.0, "error_rate": 0.0, "reads_per_op": 1.0, "audits_per_write": 1.0}))

    out = io.StringIO()
    rc = V.main(["--records", "200", "--iterations", "5", "--min-free-disk-gb", "0.05", "--baseline", str(bpath), "--ratchet"], env=env, out=out)
    assert rc == 0
    payload = json.loads(out.getvalue())
    assert payload["comparison"]["ok"] is True and payload["ratcheted"] is True
    updated = json.loads(bpath.read_text())
    assert updated["p95_ms"] < 5000.0

    # Missing baseline without --ratchet must fail closed (never pass silently)
    out_missing = io.StringIO()
    rc_missing = V.main(
        ["--records", "150", "--iterations", "2", "--baseline", str(tmp_path / "missing.json")],
        env=env,
        out=out_missing,
    )
    assert rc_missing == 1
    missing_payload = json.loads(out_missing.getvalue())
    assert missing_payload["comparison"]["ok"] is False
    assert any("missing baseline" in r for r in missing_payload["comparison"]["reasons"])

    # Forced regression via slow-disk fault injection against a tight baseline must fail non-zero
    tight = tmp_path / "tight.json"
    tight.write_text(json.dumps({"p95_ms": 5.0, "error_rate": 0.0, "reads_per_op": 1.0, "audits_per_write": 1.0}))
    out_fail = io.StringIO()
    rc_fail = V.main(
        ["--records", "150", "--iterations", "3", "--fault-delay-ms", "15", "--baseline", str(tight)],
        env=env,
        out=out_fail,
    )
    assert rc_fail == 1
    assert json.loads(out_fail.getvalue())["comparison"]["ok"] is False
