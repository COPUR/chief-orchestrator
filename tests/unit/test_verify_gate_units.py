"""Unit tests (TDD): VerificationGate Dockerfile digest pinning, CVE blocking, diffverify parity and release readiness."""
from __future__ import annotations

import hashlib
import json
import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[2] / "src"))

from orchestrator import verify_gate as VG


def test_dockerfile_pinning_checks_digests_and_latest(tmp_path):
    gate = VG.VerificationGate(min_coverage_pct=85.0, require_digest_pinning=True, block_severities=("CRITICAL", "KEV"))
    digest = "0" * 64
    good_df = tmp_path / "Dockerfile.good"
    good_df.write_text(f"FROM python:3.13-slim@sha256:{digest}\nFROM scratch\nRUN echo ok\n")
    res_good = gate.check_dockerfile_pinning(good_df)
    assert res_good["ok"] is True and len(res_good["images"]) == 1

    bad_text = "FROM node:22-alpine\nFROM busybox:latest\n"
    res_bad = gate.check_dockerfile_pinning(bad_text)
    assert res_bad["ok"] is False and len(res_bad["violations"]) == 2


def test_evaluate_cve_findings_blocks_critical_and_kev():
    gate = VG.VerificationGate()
    clean = gate.evaluate_cve_findings([{"id": "CVE-1", "severity": "HIGH", "kev": False, "package": "tar"}])
    assert clean["ok"] is True and clean["high_count"] == 1 and clean["critical_count"] == 0

    blocked = gate.evaluate_cve_findings(
        [
            {"id": "GHSA-crit", "severity": "CRITICAL", "kev": False, "package": "mongodb"},
            {"id": "CVE-kev", "severity": "MEDIUM", "kev": True, "package": "openssl"},
        ]
    )
    assert blocked["ok"] is False and len(blocked["blocking"]) == 2
    assert blocked["critical_count"] == 1 and blocked["kev_count"] == 1


def test_verify_version_parity_and_release_readiness(tmp_path):
    gate = VG.VerificationGate(min_coverage_pct=85.0)
    ds_dir = tmp_path / "golden"
    ds_dir.mkdir()
    inputs = '{"id": 1, "ts": "2026-12-11T00:00:00Z"}\n'
    (ds_dir / "inputs.jsonl").write_text(inputs)
    (ds_dir / "dataset.yaml").write_text(
        f"version: v1\nsha256: {hashlib.sha256(inputs.encode()).hexdigest()}\nvolatile: [ts]\n"
    )

    old_out = [json.dumps({"fn": "ok", "ts": "2026-12-11T00:00:01Z"})]
    new_out = [json.dumps({"fn": "ok", "ts": "2026-12-11T00:05:00Z"})]
    parity_ok = gate.verify_version_parity("pkg1", "pkg2", "F1", ds_dir, old_out, new_out)
    assert parity_ok["result"]["verdict"] == "verified"

    bad_out = [json.dumps({"fn": "changed", "ts": "2026-12-11T00:05:00Z"})]
    parity_bad = gate.verify_version_parity("pkg1", "pkg2", "F1", ds_dir, old_out, bad_out)
    assert parity_bad["result"]["verdict"] == "rejected"

    ok_verdict = gate.evaluate_release_readiness(
        {"coverage_lines": 91.2, "inherited_missing": 0, "skipped": 0, "failed": 0, "locked_tests_unmodified": True},
        {"ok": True, "blocking": []},
        {"ok": True, "violations": []},
        parity_ok,
    )
    assert ok_verdict["verdict"] == "verified"

    blocked_verdict = gate.evaluate_release_readiness(
        {"coverage_lines": 80.0, "inherited_missing": 1, "skipped": 1, "failed": 1, "locked_tests_unmodified": False},
        {"ok": False, "blocking": [{"id": "CVE-1"}]},
        {"ok": False, "violations": ["unpinned"]},
        parity_bad,
    )
    assert blocked_verdict["verdict"] == "blocked" and len(blocked_verdict["reasons"]) == 8

    # Summary checks repo root deploy/intake/Dockerfile
    root = pathlib.Path(__file__).resolve().parents[2]
    summary = gate.summary(root, tmp_path / "missing-kpi.json")
    assert summary["dockerfile"]["ok"] is True and summary["min_coverage_pct"] == 85.0
