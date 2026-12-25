"""Unit tests for orchestrator.verification_gate and orchestrator.mergegates (PLT-176)."""

from __future__ import annotations

import subprocess
import pytest

from orchestrator import activities as A, mergegates as MG, verification_gate as VG, worker as W


def test_sign_evidence_rejects_empty_key():
    with pytest.raises(ValueError):
        VG.sign_evidence({"head_sha": "abc"}, "")


def test_build_docker_command_is_isolated_and_network_disabled():
    cmd = VG.build_docker_command({"repo": "COPUR/example", "head_sha": "a" * 40, "image": "python:3.12-slim"})
    assert cmd[:4] == ["docker", "run", "--rm", "--network=none"]
    assert "--read-only" in cmd
    assert "-v" not in cmd and "--volume" not in cmd and "--mount" not in cmd


def test_default_container_runner_fails_closed_on_error(monkeypatch):
    monkeypatch.setattr(subprocess, "run", lambda *a, **kw: subprocess.CompletedProcess(a[0], 1, stdout="", stderr="err"))
    rep = VG.default_container_runner({"repo": "COPUR/example", "head_sha": "a" * 40})
    assert rep["suites"] == {}
    assert any("[BLOCKER]" in f for f in rep["findings"])

    def boom(*a, **kw):
        raise FileNotFoundError("docker not found")

    monkeypatch.setattr(subprocess, "run", boom)
    rep2 = VG.default_container_runner({"repo": "COPUR/example", "head_sha": "a" * 40})
    assert any("[BLOCKER]" in f for f in rep2["findings"])


def test_missing_signing_key_fails_closed(tmp_path):
    cfg = {"verification_gate": {"signing_key_file": str(tmp_path / "missing.key")}}
    res = VG.run_independent_verification(
        cfg,
        repo="COPUR/example",
        pr_number=1,
        head_sha="a" * 40,
        ci_status={"ok": True, "checks": [{"name": "ci", "conclusion": "SUCCESS"}]},
        container_runner=lambda _s: {
            "checked_out_sha": "a" * 40,
            "reused_workspace": False,
            "mounted_secrets": [],
            "suites": {
                "full": {"exit_code": 0, "passed": 1, "failed": 0},
                "regression": {"exit_code": 0, "passed": 1, "failed": 0},
                "bdd": {"exit_code": 0, "passed": 1, "failed": 0},
            },
            "coverage": {"bundle_pct": 95.0, "modules": {"m.py": 95.0}},
            "findings": [],
        },
    )
    assert res["ok"] is False and "invalid_signature" in res["reasons"]


def test_merge_gates_rejects_bad_verification_variants():
    base = {
        "ci": {"ok": True},
        "ap": {"ok": True},
        "tdd": {"ok": True, "violations": [], "metrics": {"coverage_lines": 92.0, "ignore_pragmas_added": 0, "inherited_missing": 0}},
        "sec": {"ok": True},
        "pol": {"ok": True},
    }
    assert MG.merge_gates(**base, verification=None)["independent_verification"] is False
    assert MG.merge_gates(**base, verification={"ok": True, "status": "GREEN", "signature_valid": False})["independent_verification"] is False
    assert MG.merge_gates(**base, verification={"ok": True, "status": "GREEN", "signature_valid": True, "ci_agreed": True, "bundle_coverage_pct": 80.0, "min_module_coverage_pct": 80.0})["independent_verification"] is False
    assert MG.merge_gates(**base, verification={"ok": True, "status": "GREEN", "signature_valid": True, "ci_agreed": True, "bundle_coverage_pct": 90.0, "min_module_coverage_pct": 90.0, "evidence": {"authority": "advisory"}})["independent_verification"] is False


def test_independent_verification_activity_registered():
    assert A.independent_verification in W.ACTS
    assert A.independent_verification in A.LIVE_ACTIVITIES


def test_verification_gate_edge_paths(monkeypatch):
    import json
    monkeypatch.setattr(subprocess, "run", lambda *a, **kw: subprocess.CompletedProcess(a[0], 0, stdout=json.dumps({"checked_out_sha": "x"}), stderr=""))
    assert VG.default_container_runner({"repo": "r", "head_sha": "x"})["checked_out_sha"] == "x"
    assert VG._parse_retry_after(None) is None
    assert VG._parse_retry_after({"Retry-After": ""}) is None
    assert VG._parse_retry_after({"Retry-After": "not-a-date"}) is None
    assert VG._parse_retry_after({"Retry-After": "Wed, 21 Oct 2015 07:28:00 GMT"}) == 0.0

    res = VG.run_independent_verification(
        {"verification_gate": {}},
        repo="COPUR/example",
        pr_number=2,
        head_sha="a" * 40,
        ci_status=None,
        container_runner=lambda _s: (_ for _ in ()).throw(RuntimeError("boom")),
        gh_poster=lambda *a: (_ for _ in ()).throw(RuntimeError("gh fail")),
    )
    assert res["ok"] is False and res["pr_commented"] is False
