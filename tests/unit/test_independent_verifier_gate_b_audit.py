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


def test_multilanguage_coverage_parsers_language_detection_and_suites(tmp_path: pathlib.Path) -> None:
    """Covers Java/JaCoCo, Go coverprofile, JS/TS summary parsers, language detection, clone URL resolution, and fail-closed missing HMAC key."""
    from orchestrator import independent_verifier as IV

    # JaCoCo XML parser
    jacoco = tmp_path / "jacoco.xml"
    jacoco.write_text(
        '<report name="app">'
        '<package name="p">'
        '<class name="p/A"><counter type="LINE" missed="10" covered="90"/></class>'
        '<class name="p/B"><counter type="LINE" missed="15" covered="85"/></class>'
        '</package>'
        '<counter type="LINE" missed="25" covered="175"/>'
        '</report>',
        encoding="utf-8",
    )
    assert IV._parse_jacoco_xml(jacoco) == (87.5, 85.0)
    assert IV._parse_jacoco_xml(tmp_path / "missing.xml") == (0.0, 0.0)

    # Go coverprofile parser
    goprof = tmp_path / "cover.out"
    goprof.write_text(
        "mode: set\n"
        "mod/a.go:1.1,5.2 10 1\n"
        "mod/a.go:6.1,7.2 1 0\n"
        "mod/b.go:1.1,5.2 10 1\n",
        encoding="utf-8",
    )
    b_go, m_go = IV._parse_go_coverprofile(goprof)
    assert b_go > 90.0 and m_go > 90.0
    assert IV._parse_go_coverprofile(tmp_path / "missing.out") == (0.0, 0.0)

    # JS/TS coverage-summary.json parser
    js_cov = tmp_path / "coverage-summary.json"
    js_cov.write_text(
        json.dumps(
            {
                "total": {"lines": {"pct": 91.5}},
                "src/a.ts": {"lines": {"pct": 95.0}},
                "src/b.ts": {"lines": {"pct": 88.0}},
            }
        ),
        encoding="utf-8",
    )
    assert IV._parse_js_cov_summary(js_cov) == (91.5, 88.0)
    assert IV._parse_js_cov_summary(tmp_path / "missing.json") == (0.0, 0.0)
    assert IV._parse_python_cov_json(tmp_path / "missing_py.json") == (0.0, 0.0)

    # Language auto-detection
    java_dir = tmp_path / "j"; java_dir.mkdir(); (java_dir / "pom.xml").write_text("<project/>")
    go_dir = tmp_path / "g"; go_dir.mkdir(); (go_dir / "go.mod").write_text("module m\n")
    ts_dir = tmp_path / "t"; ts_dir.mkdir(); (ts_dir / "package.json").write_text("{}")
    unk_dir = tmp_path / "u"; unk_dir.mkdir()
    assert IV._detect_language(java_dir) == "java"
    assert IV._detect_language(go_dir) == "go"
    assert IV._detect_language(ts_dir) == "typescript"
    assert IV._detect_language(unk_dir) == "unknown"

    # Multi-language runners with mocked subprocess
    (java_dir / "target" / "site" / "jacoco").mkdir(parents=True)
    (java_dir / "target" / "site" / "jacoco" / "jacoco.xml").write_text(jacoco.read_text())
    (ts_dir / "coverage").mkdir(parents=True)
    (ts_dir / "coverage" / "coverage-summary.json").write_text(js_cov.read_text())

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(IV, "_run_subprocess", lambda cmd, **kw: (0, "ok", ""))
        j_res = IV._run_language_suite(java_dir, language="java")
        assert j_res["tests_passed"] is True and j_res["bundle_cov"] == 87.5
        ts_res = IV._run_language_suite(ts_dir, language="typescript")
        assert ts_res["tests_passed"] is True and ts_res["bundle_cov"] == 91.5
        g_res = IV._run_language_suite(go_dir, language="go")
        assert g_res["tests_passed"] is True
        u_res = IV._run_language_suite(unk_dir, language="unknown")
        assert u_res["tests_passed"] is False and "unsupported" in u_res["runner_error"]

    # Clone URL resolution: explicit, mirror, and default HTTPS
    mirrors = tmp_path / "mirrors"
    (mirrors / "COPUR_demo").mkdir(parents=True)
    assert IV._resolve_clone_url("COPUR/demo", {"clone_url": "/x"}, {}) == "/x"
    assert IV._resolve_clone_url("COPUR/demo", {}, {"mirrors_root": str(mirrors)}) == str(mirrors / "COPUR_demo")
    assert IV._resolve_clone_url("COPUR/other", {}, {}) == "https://github.com/COPUR/other.git"

    # Missing HMAC key fails closed (never produces signed PASS)
    cfg_nokey = C.independent_verifier_env({"GATE_B_VERIFIER_HMAC_KEY_FILE": str(tmp_path / "no-such.key")})
    assert IV.load_verifier_hmac_key(cfg_nokey) is None
    with pytest.raises(ValueError):
        IV.sign_verdict_payload({"sha": "a" * 40, "verdict": "PASS"}, key=b"")


def test_verifier_error_isolation_comment_dedupe_paused_sweep_and_schedule_retry(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Covers listing failure debt isolation, held/unmergeable filtering, comment dedupe, paused sweep, and schedule retry."""
    from temporalio.testing import WorkflowEnvironment
    from temporalio.worker import Worker
    from orchestrator import independent_verifier as IV

    key_file = tmp_path / "v.key"
    key_file.write_text("secret-key-for-error-isolation-test\n", encoding="utf-8")
    monkeypatch.setenv("GATE_B_VERIFIER_HMAC_KEY_FILE", str(key_file))
    monkeypatch.setenv("INDEPENDENT_VERIFIER_LEDGER_PATH", str(tmp_path / "v-ledger.jsonl"))

    # _gh_post_pr_comment success and error
    posted_cmds: list[list[str]] = []
    IV._gh_post_pr_comment(
        "COPUR/chief-orchestrator",
        5,
        "body",
        gh_app_bin="/bin/gh-app",
        runner=lambda cmd, **kw: (posted_cmds.append(cmd) or (0, "ok", "")),
    )
    assert posted_cmds and "comment" in posted_cmds[0]
    with pytest.raises(RuntimeError, match="gh pr comment failed"):
        IV._gh_post_pr_comment(
            "COPUR/chief-orchestrator",
            5,
            "body",
            gh_app_bin="/bin/gh-app",
            runner=lambda cmd, **kw: (1, "", "rate limited"),
        )

    # verifier_list_candidates_activity records debt on repo error & skips held/unmergeable/already-verified PRs
    debt_store = DE.DebtLedgerStore(tmp_path / "debt.jsonl")
    key = IV.load_verifier_hmac_key(C.independent_verifier_env())
    assert key is not None
    signed_existing = IV.sign_verdict_payload(
        {"sha": "e" * 40, "verdict": "PASS", "bundle_cov": 90.0, "min_module_cov": 88.0, "integrity_ok": True, "open_blockers": 0},
        key=key,
    )

    def flaky_lister(repo: str) -> list[dict]:
        if repo == "COPUR/broken-list":
            raise RuntimeError("gh api timeout")
        return [
            {"number": 146, "headRefOid": "1" * 40, "mergeable": "MERGEABLE", "isDraft": False},  # held
            {"number": 200, "headRefOid": "2" * 40, "mergeable": "CONFLICTING", "isDraft": False},  # not mergeable
            {
                "number": 201,
                "headRefOid": "e" * 40,
                "mergeable": "MERGEABLE",
                "isDraft": False,
                "author": {"login": "linux-agent-host-pilot[bot]"},
                "comments": [{"author": {"login": "linux-agent-host-pilot[bot]"}, "body": IV.format_verdict_comment(signed_existing)}],
            },
        ]

    IV.set_verifier_runtime_hooks(
        pr_lister=flaky_lister,
        debt_store=debt_store,
        scan_repos=["COPUR/broken-list", "COPUR/chief-orchestrator"],
    )
    try:
        listed = IV.verifier_list_candidates_activity({})
        assert listed["candidates"] == []
        assert listed["skipped_verified"] == 1
        assert len(listed["list_errors"]) == 1
        assert debt_store.open_debt_for(family="PLT")

        # Post activity refuses unsigned/empty and skips already-posted SHA
        assert IV.verifier_post_verdict_comment_activity({"repo": "COPUR/chief-orchestrator", "pr_number": 201, "comment_body": ""})["posted"] is False
        dup_res = IV.verifier_post_verdict_comment_activity(
            {
                "repo": "COPUR/chief-orchestrator",
                "pr_number": 201,
                "head_sha": "e" * 40,
                "author": "linux-agent-host-pilot[bot]",
                "family": "PLT",
                "comment_body": IV.format_verdict_comment(signed_existing),
                "signature_status": "signed_hmac_sha256",
            }
        )
        assert dup_res == {"posted": False, "reason": "already_posted"}
    finally:
        IV.clear_verifier_runtime_hooks()

    # Paused sweep workflow + status query
    async def _run_paused() -> tuple[dict, dict]:
        async with await WorkflowEnvironment.start_time_skipping() as env:
            async with Worker(
                env.client,
                task_queue="chief-plt",
                workflows=[IV.IndependentVerifierSweepWorkflow],
            ):
                handle = await env.client.start_workflow(
                    IV.IndependentVerifierSweepWorkflow.run,
                    {"paused": True},
                    id="/plt/independent-verifier/orchestrator/v01/paused-test",
                    task_queue="chief-plt",
                )
                out = await handle.result()
                st = await handle.query(IV.IndependentVerifierSweepWorkflow.status)
                return out, st

    p_out, p_st = asyncio.run(_run_paused())
    assert p_out["mode"] == "paused" and p_st["mode"] == "paused"

    # Schedule ensure retry succeeds on 2nd attempt and raises after max_attempts
    flaky_client = MagicMock()
    flaky_client.create_schedule = AsyncMock(side_effect=[RuntimeError("temp"), None])
    res_retry = asyncio.run(IV.ensure_independent_verifier_schedule_with_retry(flaky_client, backoff_s=0.0))
    assert res_retry["already_exists"] is False

    dead_client = MagicMock()
    dead_client.create_schedule = AsyncMock(side_effect=RuntimeError("down"))
    with pytest.raises(RuntimeError, match="failed after 2 attempts"):
        asyncio.run(IV.ensure_independent_verifier_schedule_with_retry(dead_client, max_attempts=2, backoff_s=0.0))


def test_unit_real_checkout_runner_activity_and_active_temporal_sweep(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Exercises real checkout+pytest+cov runner, execute/post activities, and active Temporal Sweep+Child workflows inside tests/unit."""
    import concurrent.futures
    import subprocess
    from temporalio.testing import WorkflowEnvironment
    from temporalio.worker import Worker
    from orchestrator import independent_verifier as IV

    repo = tmp_path / "mini-repo"
    repo.mkdir()

    def g(*args: str) -> str:
        return subprocess.run(["git", *args], cwd=str(repo), capture_output=True, text=True, check=True).stdout.strip()

    g("init", "-b", "main")
    g("config", "user.name", "linux-agent-host-pilot[bot]")
    g("config", "user.email", "373034877+linux-agent-host-pilot[bot]@users.noreply.github.com")
    (repo / "src").mkdir()
    (repo / "tests").mkdir()
    (repo / "src" / "m.py").write_text("def f(x):\n    return x + 1\n", encoding="utf-8")
    (repo / "tests" / "test_m.py").write_text(
        "import sys, pathlib\nsys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / 'src'))\n"
        "import m\ndef test_f():\n    assert m.f(1) == 2\n",
        encoding="utf-8",
    )
    g("add", ".")
    g("commit", "-m", "base")
    base_sha = g("rev-parse", "HEAD")

    g("checkout", "-b", "feat/ok", base_sha)
    (repo / "src" / "m.py").write_text("def f(x):\n    return x + 1\ndef g(x):\n    return x * 2\n", encoding="utf-8")
    (repo / "tests" / "test_m.py").write_text(
        "import sys, pathlib\nsys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / 'src'))\n"
        "import m\ndef test_f():\n    assert m.f(1) == 2\ndef test_g():\n    assert m.g(3) == 6\n",
        encoding="utf-8",
    )
    g("add", ".")
    g("commit", "-m", "feat: add g")
    head_sha = g("rev-parse", "HEAD")
    g("checkout", "main")

    key_file = tmp_path / "u.key"
    key_file.write_text("unit-active-sweep-hmac-key\n", encoding="utf-8")
    monkeypatch.setenv("GATE_B_VERIFIER_HMAC_KEY_FILE", str(key_file))
    monkeypatch.setenv("INDEPENDENT_VERIFIER_LEDGER_PATH", str(tmp_path / "u-ledger.jsonl"))
    monkeypatch.setenv("INDEPENDENT_VERIFIER_WORKSPACE_ROOT", str(tmp_path / "u-ws"))

    posted: list[str] = []
    debt_store = DE.DebtLedgerStore(tmp_path / "u-debt.jsonl")

    def lister(r: str) -> list[dict]:
        return [
            {
                "number": 7,
                "headRefOid": head_sha,
                "baseRefOid": base_sha,
                "baseRefName": "main",
                "isDraft": False,
                "mergeable": "MERGEABLE",
                "author": {"login": "linux-agent-host-pilot[bot]"},
                "comments": [],
                "clone_url": str(repo),
                "language": "python",
                "owning_chief": "PLT",
            },
            {
                "number": 8,
                "headRefOid": "9" * 40,
                "baseRefOid": base_sha,
                "baseRefName": "main",
                "isDraft": False,
                "mergeable": "MERGEABLE",
                "author": {"login": "linux-agent-host-pilot[bot]"},
                "comments": [],
                "clone_url": str(tmp_path / "missing-origin"),
                "language": "python",
                "owning_chief": "DEN",
            },
        ]

    IV.set_verifier_runtime_hooks(
        pr_lister=lister,
        pr_commenter=lambda r, n, b: posted.append(b),
        debt_store=debt_store,
        scan_repos=["COPUR/mini-repo"],
        python_bin=sys.executable,
    )
    try:
        async def _run() -> dict:
            async with await WorkflowEnvironment.start_time_skipping() as env:
                with concurrent.futures.ThreadPoolExecutor(max_workers=2) as ex:
                    async with Worker(
                        env.client,
                        task_queue="chief-plt",
                        workflows=[IV.IndependentVerifierSweepWorkflow, IV.IndependentVerifierChildWorkflow],
                        activities=[
                            IV.verifier_list_candidates_activity,
                            IV.verifier_execute_pr_head_activity,
                            IV.verifier_post_verdict_comment_activity,
                        ],
                        activity_executor=ex,
                    ):
                        return await env.client.execute_workflow(
                            IV.IndependentVerifierSweepWorkflow.run,
                            {"paused": False},
                            id="/plt/independent-verifier/orchestrator/v01/unit-active",
                            task_queue="chief-plt",
                        )

        out = asyncio.run(_run())
    finally:
        IV.clear_verifier_runtime_hooks()

    assert out["mode"] == "active" and out["candidates_count"] == 2
    by_pr = {r["pr_number"]: r for r in out["results"]}
    assert by_pr[7]["verdict"] == "PASS" and by_pr[7]["comment_posted"] is True
    assert by_pr[8]["verdict"] == "FAIL" and by_pr[8]["debt_id"]
    assert len(posted) == 2
    assert len(IV.IndependentVerifierLedger(tmp_path / "u-ledger.jsonl").read_all()) == 2


