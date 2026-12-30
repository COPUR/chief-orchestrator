"""Unit tests for PLT-735 independent verifier, HMAC verdict authenticity, test-integrity scan, and Gate B integration.

Trace: PLT-735 / UC-PLT-735 / PLT-FS-735 / PLT-F735.
Zero live Temporal server connections, zero live GitHub calls, zero Redis.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
import importlib.util
import json
import pathlib
import sys
from unittest.mock import AsyncMock, MagicMock

import pytest

REPO_ROOT = pathlib.Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO_ROOT / "src"))

from orchestrator import config as C  # noqa: E402
from orchestrator import debt_escalation as DE  # noqa: E402
from orchestrator import gate_b_prod as GBP  # noqa: E402
from orchestrator import worker as W  # noqa: E402

FEATURE_PATH = REPO_ROOT / "features" / "plt" / "plt_735_independent_verifier_gate_b_audit.feature"
STATUS_REPORT_PATH = REPO_ROOT / "deploy" / "vm" / "status-report" / "gate_b_status.py"


def _load_status_module():
    spec = importlib.util.spec_from_file_location("gate_b_status_plt735", STATUS_REPORT_PATH)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_plt_735_gherkin_feature_declares_all_seven_scenarios() -> None:
    """Gherkin source of truth defines all 7 PLT-735 acceptance scenarios."""
    assert FEATURE_PATH.is_file(), f"Missing feature file: {FEATURE_PATH}"
    text = FEATURE_PATH.read_text(encoding="utf-8")
    for token in (
        "@PLT-735",
        "@UC-PLT-735",
        "@PLT-FS-735",
        "@PLT-F735",
        "Scenario: Verifier writes a signed PASS verdict for a green head",
        "Scenario: Failing tests produce a FAIL verdict",
        "Scenario: Weakened or deleted tests fail integrity",
        "Scenario: Forged verdict is rejected",
        "Scenario: Stale verdict is ignored after a new push",
        "Scenario: Verdict is idempotent per head",
        "Scenario: Verifier failure does not stall the pipeline",
    ):
        assert token in text, f"Missing expected Gherkin token: {token}"


def test_config_independent_verifier_env_defaults_overrides_and_ratchet(tmp_path: pathlib.Path) -> None:
    """Twelve-Factor config loader exposes independent verifier and Gate B HMAC settings and rejects <85% floor."""
    defaults = C.independent_verifier_env({})
    assert defaults["schedule_id"] == "independent-verifier"
    assert defaults["overlap_policy"] == "SKIP"
    assert defaults["min_coverage_pct"] == 85.0
    assert defaults["task_queue"] == "chief-plt"
    assert "linux-agent-host-pilot[bot]" in defaults["automation_auditors"]

    key_file = tmp_path / "hmac.key"
    key_file.write_text("verifier-signing-material-for-unit-test\n", encoding="utf-8")
    custom = C.independent_verifier_env(
        {
            "INDEPENDENT_VERIFIER_SCHEDULE_ID": "iv-custom",
            "INDEPENDENT_VERIFIER_INTERVAL_S": "300",
            "INDEPENDENT_VERIFIER_PAUSED": "true",
            "GATE_B_VERIFIER_HMAC_KEY_FILE": str(key_file),
            "INDEPENDENT_VERIFIER_MIN_COV_PCT": "90",
        }
    )
    assert custom["schedule_id"] == "iv-custom"
    assert custom["interval_s"] == 300
    assert custom["paused"] is True
    assert custom["min_coverage_pct"] == 90.0
    assert custom["hmac_key_file"] == str(key_file)

    with pytest.raises(ValueError, match="85"):
        C.independent_verifier_env({"INDEPENDENT_VERIFIER_MIN_COV_PCT": "80"})

    gb_env = C.gate_b_prod_env({"GATE_B_VERIFIER_HMAC_KEY_FILE": str(key_file)})
    assert gb_env["verifier_hmac_key_file"] == str(key_file)
    assert "linux-agent-host-pilot[bot]" not in gb_env["trusted_auditors"]
    assert "linux-agent-host-pilot[bot]" in gb_env["automation_auditors"]


def test_hmac_signing_and_gate_b_forged_stale_and_human_verdict_rules(tmp_path: pathlib.Path) -> None:
    """Scenarios 4 & 5: Valid HMAC verdict from bot passes Gate B; forged/unsigned/stale verdicts are rejected; human auditors still work."""
    from orchestrator import independent_verifier as IV

    key = b"unit-test-hmac-key-only-for-verifier"
    wrong_key = b"different-hmac-key-must-fail-verify"
    sha_v1 = "a" * 40
    sha_v2 = "b" * 40

    payload = {
        "sha": sha_v1,
        "verdict": "PASS",
        "bundle_cov": 92.4,
        "min_module_cov": 88.1,
        "integrity_ok": True,
        "open_blockers": 0,
    }
    signed = IV.sign_verdict_payload(payload, key=key)
    assert IV.verify_verdict_signature(signed, key=key) is True
    assert IV.verify_verdict_signature(signed, key=wrong_key) is False
    assert IV.verify_verdict_signature(signed, key=None) is False

    # Tampering any signed field invalidates signature
    tampered = dict(signed)
    tampered["bundle_cov"] = 99.9
    assert IV.verify_verdict_signature(tampered, key=key) is False

    comment_valid = {"author": {"login": "linux-agent-host-pilot[bot]"}, "body": IV.format_verdict_comment(signed)}
    comment_unsigned = {
        "author": {"login": "linux-agent-host-pilot[bot]"},
        "body": f"[GATE-B-AUDIT] {json.dumps(payload)}",
    }
    comment_bad_sig = {
        "author": {"login": "linux-agent-host-pilot[bot]"},
        "body": IV.format_verdict_comment({**signed, "sig": "0" * 64}),
    }

    # Forged unsigned or bad-signature bot comments are rejected as missing
    for forged in (comment_unsigned, comment_bad_sig):
        raw_pr = {
            "number": 42,
            "headRefOid": sha_v1,
            "author": {"login": "linux-agent-host-pilot[bot]"},
            "mergeable": "MERGEABLE",
            "files": [{"path": "features/plt/x.feature"}],
            "statusCheckRollup": [{"conclusion": "SUCCESS", "status": "COMPLETED"}],
            "comments": [forged],
        }
        inp = GBP.collect_pr_gate_inputs(
            "COPUR/chief-orchestrator",
            raw_pr,
            owning_chief="PLT",
            verifier_hmac_key=key,
        )
        assert inp["audit"]["marker"] is False
        gates, reasons = GBP.evaluate_pr_gates(inp)
        assert gates["independent_audit"] is False
        assert "independent_audit_missing" in reasons

    # Valid signed bot verdict passes even though PR author is the same automation bot login
    raw_ok = {
        "number": 42,
        "headRefOid": sha_v1,
        "author": {"login": "linux-agent-host-pilot[bot]"},
        "mergeable": "MERGEABLE",
        "files": [{"path": "features/plt/x.feature"}],
        "statusCheckRollup": [{"conclusion": "SUCCESS", "status": "COMPLETED"}],
        "comments": [comment_valid],
    }
    inp_ok = GBP.collect_pr_gate_inputs(
        "COPUR/chief-orchestrator",
        raw_ok,
        owning_chief="PLT",
        repo_language="java",
        verifier_hmac_key=key,
    )
    assert inp_ok["audit"]["marker"] is True
    assert inp_ok["audit"]["signature_valid"] is True
    assert inp_ok["java_25_ok"] is True
    gates_ok, reasons_ok = GBP.evaluate_pr_gates(inp_ok)
    assert reasons_ok == []
    assert all(gates_ok.values())

    # Stale signed verdict for sha_v1 is ignored after new push sha_v2
    raw_stale = {**raw_ok, "headRefOid": sha_v2}
    inp_stale = GBP.collect_pr_gate_inputs(
        "COPUR/chief-orchestrator",
        raw_stale,
        owning_chief="PLT",
        verifier_hmac_key=key,
    )
    assert inp_stale["audit"]["marker"] is False
    _, reasons_stale = GBP.evaluate_pr_gates(inp_stale)
    assert "independent_audit_missing" in reasons_stale

    # Existing trusted human auditor identities continue to work without HMAC signature
    human_comment = {
        "author": {"login": "independent-auditor"},
        "body": f"[GATE-B-AUDIT] {json.dumps(payload)}",
    }
    inp_human = GBP.collect_pr_gate_inputs(
        "COPUR/chief-orchestrator",
        {**raw_ok, "comments": [human_comment]},
        owning_chief="PLT",
        trusted_auditors={"independent-auditor"},
        verifier_hmac_key=key,
    )
    assert inp_human["audit"]["marker"] is True
    _, reasons_human = GBP.evaluate_pr_gates(inp_human)
    assert reasons_human == []


def test_integrity_diff_scanner_catches_deleted_skipped_lowered_cov_and_weakened_tests() -> None:
    """Scenario 3: Test-integrity diff scanner catches deleted tests, skips, lowered cov, pragma exclusions, weakened asserts, and manifest removals."""
    from orchestrator import independent_verifier as IV

    clean_diff = (
        "diff --git a/tests/unit/test_clean.py b/tests/unit/test_clean.py\n"
        "+++ b/tests/unit/test_clean.py\n"
        "+def test_new_feature():\n"
        "+    assert 2 + 2 == 4\n"
    )
    clean_rep = IV.analyze_test_integrity_diff(clean_diff, name_status_lines=["M\ttests/unit/test_clean.py"])
    assert clean_rep.integrity_ok is True
    assert clean_rep.violations == []

    # 1. Deleted test file
    del_file = IV.analyze_test_integrity_diff("", name_status_lines=["D\ttests/unit/test_old.py"])
    assert del_file.integrity_ok is False
    assert any(v["code"] == "deleted_test_file" for v in del_file.violations)

    # 2. Deleted test method
    del_fn_diff = (
        "diff --git a/tests/unit/test_core.py b/tests/unit/test_core.py\n"
        "--- a/tests/unit/test_core.py\n"
        "+++ b/tests/unit/test_core.py\n"
        "-def test_must_stay():\n"
        "-    assert True == False\n"
    )
    del_fn = IV.analyze_test_integrity_diff(del_fn_diff, name_status_lines=["M\ttests/unit/test_core.py"])
    assert del_fn.integrity_ok is False
    assert any(v["code"] == "deleted_test_method" for v in del_fn.violations)

    # 3. Added skip/xfail marker
    skip_tok = "@" + "pytest.mark." + "skip(reason='later')"
    skip_diff = (
        "diff --git a/tests/unit/test_core.py b/tests/unit/test_core.py\n"
        "+++ b/tests/unit/test_core.py\n"
        f"+{skip_tok}\n"
        "+def test_x():\n"
        "+    assert 1 == 1\n"
    )
    skip_rep = IV.analyze_test_integrity_diff(skip_diff, name_status_lines=["M\ttests/unit/test_core.py"])
    assert skip_rep.integrity_ok is False
    assert any(v["code"] == "added_skip_marker" for v in skip_rep.violations)

    # 4. Lowered coverage threshold + added pragma exclusion
    cov_diff = (
        "diff --git a/.github/workflows/ci.yml b/.github/workflows/ci.yml\n"
        "--- a/.github/workflows/ci.yml\n"
        "+++ b/.github/workflows/ci.yml\n"
        "-  pytest --cov-fail-under=85\n"
        "+  pytest --cov-fail-under=70\n"
        "diff --git a/src/orchestrator/foo.py b/src/orchestrator/foo.py\n"
        "+++ b/src/orchestrator/foo.py\n"
        "+def skipped_branch():  # " + "pragma: no" + " cover\n"
    )
    cov_rep = IV.analyze_test_integrity_diff(cov_diff, name_status_lines=["M\t.github/workflows/ci.yml", "M\tsrc/orchestrator/foo.py"])
    assert cov_rep.integrity_ok is False
    codes = {v["code"] for v in cov_rep.violations}
    assert "lowered_coverage_threshold" in codes
    assert "added_coverage_exclusion" in codes

    # 5. Weakened assertion + manifest entry deleted
    weak_tok = "assert " + "True"
    weak_diff = (
        "diff --git a/tests/unit/test_core.py b/tests/unit/test_core.py\n"
        "+++ b/tests/unit/test_core.py\n"
        f"+    {weak_tok}\n"
        "diff --git a/regression/chief-orch.manifest b/regression/chief-orch.manifest\n"
        "--- a/regression/chief-orch.manifest\n"
        "+++ b/regression/chief-orch.manifest\n"
        "-tests.unit.test_core::test_existing\n"
    )
    weak_rep = IV.analyze_test_integrity_diff(
        weak_diff,
        name_status_lines=["M\ttests/unit/test_core.py", "M\tregression/chief-orch.manifest"],
    )
    assert weak_rep.integrity_ok is False
    w_codes = {v["code"] for v in weak_rep.violations}
    assert "weakened_assertion" in w_codes
    assert "deleted_manifest_entry" in w_codes


def test_worker_registers_verifier_and_schedule_ensure_and_status_report(tmp_path: pathlib.Path) -> None:
    """Worker registers verifier workflows/activities, schedule ensure uses SKIP overlap, and status report exposes verifier runs."""
    from orchestrator import independent_verifier as IV

    assert IV.IndependentVerifierSweepWorkflow in W.WORKFLOWS
    assert IV.IndependentVerifierChildWorkflow in W.WORKFLOWS
    for act in (
        IV.verifier_list_candidates_activity,
        IV.verifier_execute_pr_head_activity,
        IV.verifier_post_verdict_comment_activity,
    ):
        assert act in W.ACTS

    # Schedule ensure idempotent (create + already exists)
    client = MagicMock()
    client.create_schedule = AsyncMock(side_effect=[None, RuntimeError("schedule already exists")])
    env_cfg = C.independent_verifier_env({"INDEPENDENT_VERIFIER_INTERVAL_S": "600"})
    r1 = asyncio.run(IV.ensure_independent_verifier_schedule(client, env_cfg=env_cfg))
    r2 = asyncio.run(IV.ensure_independent_verifier_schedule(client, env_cfg=env_cfg))
    assert r1["schedule_id"] == "independent-verifier" and r1["overlap_policy"] == "SKIP" and r1["already_exists"] is False
    assert r2["already_exists"] is True

    # Verifier ledger + status report rendering
    v_ledger = IV.IndependentVerifierLedger(tmp_path / "verifier.jsonl")
    now = datetime(2026, 12, 30, 12, 0, 0, tzinfo=timezone.utc)
    v_ledger.append(
        {
            "timestamp_utc": now.isoformat(timespec="seconds"),
            "repo": "COPUR/chief-orchestrator",
            "pr_number": 99,
            "head_sha": "c" * 40,
            "verdict": "PASS",
            "bundle_cov": 92.0,
            "min_module_cov": 88.0,
            "integrity_ok": True,
            "duration_s": 4.2,
            "signature_status": "signed_hmac_sha256",
        }
    )
    v_ledger.append(
        {
            "timestamp_utc": now.isoformat(timespec="seconds"),
            "repo": "COPUR/daily-ev-news-agent",
            "pr_number": 100,
            "head_sha": "d" * 40,
            "verdict": "FAIL",
            "bundle_cov": 72.0,
            "min_module_cov": 60.0,
            "integrity_ok": False,
            "duration_s": 3.1,
            "signature_status": "signed_hmac_sha256",
        }
    )
    st_mod = _load_status_module()
    line = st_mod.render_verifier_window_status(ledger_path=tmp_path / "verifier.jsonl", window_minutes=15, now_utc=now)
    assert "PASS:1" in line and "FAIL:1" in line and "signed:2" in line
    gb_line = st_mod.render_gate_b_window_status(
        ledger_path=tmp_path / "gate-b.jsonl",
        verifier_ledger_path=tmp_path / "verifier.jsonl",
        window_minutes=15,
        now_utc=now,
    )
    assert "Verifier" in gb_line and "PASS:1" in gb_line
