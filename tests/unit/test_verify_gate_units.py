"""Unit (TDD red -> green): VerificationGate (Dockerfile @sha256 pinning, CVE policy, diffverify version parity, KPIs)."""
from __future__ import annotations
import hashlib
import json
import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[2] / "src"))
import yaml

from orchestrator import config as C, verify_gate as VG


def _make_golden(tmp_path):
    ds = tmp_path / "golden"
    ds.mkdir()
    raw = b'{"v": 1}\n{"v": 2}\n'
    (ds / "inputs.jsonl").write_bytes(raw)
    (ds / "dataset.yaml").write_text(yaml.safe_dump({
        "version": 1,
        "sha256": hashlib.sha256(raw).hexdigest(),
        "volatile": ["ts"],
    }))
    return ds


def test_dockerfile_pinning_checks_digest_and_rejects_latest():
    c = C.load(env={})
    gate = VG.VerificationGate.from_config(c)
    ok = gate.check_dockerfile_pinning(
        "FROM python:3.13-slim@sha256:" + "a" * 64 + "\nUSER chief\n"
    )
    assert ok["ok"] is True and ok["violations"] == []

    bad = gate.check_dockerfile_pinning("FROM python:3.13-slim\nFROM node:latest\n")
    assert bad["ok"] is False and len(bad["violations"]) == 2


def test_cve_policy_blocks_critical_and_kev_only():
    gate = VG.VerificationGate.from_config(C.load(env={}))
    high_only = gate.evaluate_cve_findings([{"id": "CVE-2026-0001", "severity": "HIGH", "kev": False}])
    assert high_only["ok"] is True and high_only["high_count"] == 1

    crit = gate.evaluate_cve_findings([
        {"id": "CVE-2026-0002", "severity": "CRITICAL", "kev": False},
        {"id": "CVE-2026-0003", "severity": "MEDIUM", "kev": True},
    ])
    assert crit["ok"] is False and len(crit["blocking"]) == 2


def test_version_parity_uses_diffverify_and_checks_rollback(tmp_path):
    ds = _make_golden(tmp_path)
    gate = VG.VerificationGate.from_config(C.load(env={}))
    old_lines = [json.dumps({"fn": 1, "ts": "2026-12-10T01:00:00Z"}), json.dumps({"fn": 2})]
    new_lines = [json.dumps({"fn": 1, "ts": "2026-12-10T02:00:00Z"}), json.dumps({"fn": 2})]

    same = gate.verify_version_parity("pkg-1", "pkg-2", "F1", ds, old_lines, new_lines,
                                      changed=False, expected_diffs=[], versions=(1, 1))
    assert same["result"]["verdict"] == "verified"

    drift = gate.verify_version_parity("pkg-1", "pkg-2", "F1", ds, old_lines,
                                       [json.dumps({"fn": 99}), json.dumps({"fn": 2})],
                                       changed=False, expected_diffs=[], versions=(1, 2))
    assert drift["result"]["verdict"] == "rejected"


def test_release_readiness_enforces_coverage_85_and_manifest_and_security(tmp_path):
    gate = VG.VerificationGate.from_config(C.load(env={}))
    good_kpi = {"status": "met", "coverage_lines": 92.5, "inherited_missing": 0, "skipped": 0,
                "failed": 0, "id_collisions": [], "locked_tests_unmodified": True}
    ok = gate.evaluate_release_readiness(
        kpi_doc=good_kpi,
        cve_result={"ok": True, "blocking": []},
        pinning_result={"ok": True, "violations": []},
        diff_result={"result": {"verdict": "verified"}},
    )
    assert ok["verdict"] == "verified" and ok["reasons"] == []

    bad = gate.evaluate_release_readiness(
        kpi_doc={**good_kpi, "coverage_lines": 84.9, "inherited_missing": 1},
        cve_result={"ok": False, "blocking": [{"id": "CVE-1"}]},
        pinning_result={"ok": False, "violations": ["node:latest"]},
        diff_result={"result": {"verdict": "rejected"}},
    )
    assert bad["verdict"] == "blocked" and len(bad["reasons"]) >= 4
