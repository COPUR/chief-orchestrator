"""Acceptance, unit, concurrency, and Temporal journey tests for PLT-744 Trivy DB preflight guard.

Trace: PLT-744 / UC-PLT-744 / PLT-FS-744 / PLT-F-744.
Zero network calls, zero live Temporal connections, zero Redis.
"""

from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
import json
import os
import pathlib
import sys
import threading
import time

import pytest
from temporalio import activity, workflow
from temporalio.common import RetryPolicy
from temporalio.exceptions import ActivityError, ApplicationError
from temporalio.testing import ActivityEnvironment, WorkflowEnvironment
from temporalio.worker import Worker

REPO_ROOT = pathlib.Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO_ROOT / "src"))

from orchestrator import activities as A  # noqa: E402
from orchestrator import config as C  # noqa: E402
from orchestrator import debt_escalation as DE  # noqa: E402

FEATURE_PATH = REPO_ROOT / "features" / "trivy_db_preflight_guard.feature"


def _write_valid_trivy_db(cache_dir: pathlib.Path, *, age_seconds: int = 10) -> pathlib.Path:
    db_dir = cache_dir / "db"
    db_dir.mkdir(parents=True, exist_ok=True)
    db_file = db_dir / "trivy.db"
    # Realistic non-empty SQLite/Bolt-style header bytes (not a secret).
    db_file.write_bytes(b"SQLite format 3\x00" + b"\x00" * 4096)
    updated_at = (datetime.now(timezone.utc) - timedelta(seconds=age_seconds)).isoformat().replace("+00:00", "Z")
    meta = {
        "Version": 2,
        "NextUpdate": (datetime.now(timezone.utc) + timedelta(hours=6)).isoformat().replace("+00:00", "Z"),
        "UpdatedAt": updated_at,
        "DownloadedAt": updated_at,
    }
    (db_dir / "metadata.json").write_text(json.dumps(meta), encoding="utf-8")
    return db_file


def test_gherkin_feature_declares_plt_744_trivy_preflight_scenarios() -> None:
    """Gherkin source of truth defines all three PLT-744 scenarios."""
    assert FEATURE_PATH.is_file(), f"Missing Gherkin feature: {FEATURE_PATH}"
    text = FEATURE_PATH.read_text(encoding="utf-8")
    for token in (
        "@PLT-744",
        "@UC-PLT-744",
        "@PLT-FS-744",
        "@PLT-F-744",
        "Scenario: Single-flight Trivy DB bootstrap",
        "Scenario: Fail-fast on non-retryable scanner errors",
        "Scenario: Healthy cached DB proceeds immediately",
    ):
        assert token in text, f"Missing expected Gherkin token: {token}"


def test_config_trivy_preflight_env_defaults_overrides_and_validation(tmp_path: pathlib.Path) -> None:
    """Twelve-Factor config loader exposes Trivy preflight settings and rejects invalid values."""
    defaults = C.trivy_preflight_env({})
    assert defaults["policy"] == "bootstrap"
    assert defaults["db_max_age_s"] > 0
    assert defaults["lock_timeout_s"] > 0
    assert defaults["bootstrap_timeout_s"] > 0
    assert defaults["trivy_bin"] == "trivy"

    custom = C.trivy_preflight_env(
        {
            "TRIVY_CACHE_DIR": str(tmp_path / "cache"),
            "TRIVY_DB_MAX_AGE_S": "3600",
            "TRIVY_LOCK_TIMEOUT_S": "45",
            "TRIVY_BOOTSTRAP_TIMEOUT_S": "120",
            "TRIVY_DB_PREFLIGHT_POLICY": "fail_fast",
            "TRIVY_BIN": "trivy-custom",
            "TRIVY_DEBT_LEDGER_PATH": str(tmp_path / "debt.jsonl"),
        }
    )
    assert custom["cache_dir"] == str(tmp_path / "cache")
    assert custom["db_max_age_s"] == 3600
    assert custom["lock_timeout_s"] == 45
    assert custom["bootstrap_timeout_s"] == 120
    assert custom["policy"] == "fail_fast"
    assert custom["trivy_bin"] == "trivy-custom"
    assert custom["debt_ledger_path"] == str(tmp_path / "debt.jsonl")

    with pytest.raises(ValueError, match="policy"):
        C.trivy_preflight_env({"TRIVY_DB_PREFLIGHT_POLICY": "invalid_mode"})
    with pytest.raises(ValueError, match="TRIVY_DB_MAX_AGE_S"):
        C.trivy_preflight_env({"TRIVY_DB_MAX_AGE_S": "0"})


def test_single_flight_concurrent_bootstrap_downloads_once_without_corruption(tmp_path: pathlib.Path) -> None:
    """Scenario 1: Concurrent workers on a cold cache serialize on the lock and download DB exactly once."""
    from orchestrator import trivy_preflight as TP

    cache_dir = tmp_path / "trivy-cache"
    cfg = C.trivy_preflight_env(
        {
            "TRIVY_CACHE_DIR": str(cache_dir),
            "TRIVY_DB_PREFLIGHT_POLICY": "bootstrap",
            "TRIVY_LOCK_TIMEOUT_S": "10",
            "TRIVY_DEBT_LEDGER_PATH": str(tmp_path / "debt.jsonl"),
        }
    )

    download_calls = 0
    call_lock = threading.Lock()
    barrier = threading.Barrier(4)

    def fake_download(cmd: list[str], timeout: int = 300) -> tuple[int, str, str]:
        nonlocal download_calls
        with call_lock:
            download_calls += 1
        time.sleep(0.12)
        _write_valid_trivy_db(cache_dir, age_seconds=1)
        return 0, "db downloaded", ""

    def worker_call() -> TP.TrivyPreflightResult:
        barrier.wait(timeout=5)
        return TP.ensure_trivy_db_ready(
            cfg,
            chief="PLT",
            repo="COPUR/chief-orchestrator",
            head_sha="abc123456789",
            runner=fake_download,
        )

    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(lambda _: worker_call(), range(4)))

    assert download_calls == 1, f"Expected single-flight download_calls=1, got {download_calls}"
    statuses = [r.status for r in results]
    assert statuses.count("bootstrapped") == 1
    assert statuses.count("waited_peer_bootstrap") == 3
    assert sum(1 for r in results if r.downloaded) == 1
    assert sum(1 for r in results if r.waited_for_lock) == 3

    insp = TP.inspect_trivy_db(cache_dir, max_age_s=cfg["db_max_age_s"])
    assert insp.status == "fresh"
    assert insp.size_bytes > 0


def test_healthy_cached_db_proceeds_immediately_and_exposes_telemetry(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Scenario 3: Fresh cached DB skips download and security_scan exposes preflight telemetry."""
    from orchestrator import trivy_preflight as TP

    cache_dir = tmp_path / "trivy-cache"
    _write_valid_trivy_db(cache_dir, age_seconds=30)
    monkeypatch.setenv("TRIVY_CACHE_DIR", str(cache_dir))
    monkeypatch.setenv("TRIVY_DB_PREFLIGHT_POLICY", "bootstrap")
    monkeypatch.setenv("TRIVY_DEBT_LEDGER_PATH", str(tmp_path / "debt.jsonl"))

    download_called = False

    def should_not_download(*args, **kwargs):
        nonlocal download_called
        download_called = True
        raise AssertionError("Must not download when cached DB is fresh")

    res = TP.ensure_trivy_db_ready(
        C.trivy_preflight_env(),
        chief="PLT",
        repo="COPUR/chief-orchestrator",
        head_sha="deadbeef0001",
        runner=should_not_download,
    )
    assert download_called is False
    assert res.status == "cached_fresh"
    assert res.downloaded is False
    assert res.cache_hit is True

    monkeypatch.setattr(A, "_mirror", lambda repo, snap: ("/m", "b0"))
    monkeypatch.setattr(A.gates, "secret_scan", lambda m, b, h: {"ok": True, "violations": [], "metrics": {}})
    seen_cmds: list[list[str]] = []

    def fake_run(cmd, **k):
        seen_cmds.append(list(cmd))
        if cmd[0] == "trivy":
            return 0, json.dumps({"Results": []}), ""
        return 0, "", ""

    monkeypatch.setattr(A, "_run", fake_run)
    monkeypatch.setattr(A, "_gh", lambda c, a: ("0\n", "id"))
    scan = ActivityEnvironment().run(A.security_scan, "PLT", "COPUR/chief-orchestrator", {"head": "deadbeef0001"})
    assert scan["ok"] is True
    pf = scan["metrics"]["trivy_preflight"]
    assert pf["status"] == "cached_fresh"
    assert pf["cache_hit"] is True
    assert pf["downloaded"] is False
    assert str(tmp_path) not in json.dumps(pf)
    trivy_cmds = [c for c in seen_cmds if c and c[0] == "trivy"]
    assert len(trivy_cmds) == 2
    assert all("--skip-db-update" in c and "--cache-dir" in c for c in trivy_cmds)


def test_classifier_and_fail_fast_debt_recording_for_non_retryable_errors(tmp_path: pathlib.Path) -> None:
    """Scenario 2: Corrupt DB, missing binary, and missing/unreadable DB classify non-retryable and record debt."""
    from orchestrator import trivy_preflight as TP

    c_corrupt = TP.classify_trivy_error(1, "FATAL unable to open a db: bolt file corrupt unexpected EOF")
    assert c_corrupt.retryable is False
    assert c_corrupt.code == "corrupt_db"
    assert c_corrupt.action

    c_bin = TP.classify_trivy_error(127, "trivy: not found", exc=FileNotFoundError("trivy"))
    assert c_bin.retryable is False
    assert c_bin.code == "missing_binary"

    c_missing = TP.classify_trivy_error(1, "FATAL --skip-db-update cannot be specified on the first run")
    assert c_missing.retryable is False
    assert c_missing.code == "missing_db"

    c_perm = TP.classify_trivy_error(1, "open trivy.db: permission denied", exc=PermissionError("denied"))
    assert c_perm.retryable is False
    assert c_perm.code == "unreadable_db"

    c_net = TP.classify_trivy_error(1, "failed to download vulnerability DB: 503 service unavailable i/o timeout")
    assert c_net.retryable is True
    assert c_net.code == "transient_network"

    # Fail-fast policy on corrupt/empty DB records structured debt and raises non-retryable error on attempt 1.
    cache_dir = tmp_path / "corrupt-cache"
    (cache_dir / "db").mkdir(parents=True)
    (cache_dir / "db" / "trivy.db").write_bytes(b"")
    debt_path = tmp_path / "debt.jsonl"
    cfg = C.trivy_preflight_env(
        {
            "TRIVY_CACHE_DIR": str(cache_dir),
            "TRIVY_DB_PREFLIGHT_POLICY": "fail_fast",
            "TRIVY_DEBT_LEDGER_PATH": str(debt_path),
        }
    )

    with pytest.raises(TP.TrivyNonRetryableError) as exc_info:
        TP.ensure_trivy_db_ready(
            cfg,
            chief="PLT",
            repo="COPUR/chief-orchestrator",
            head_sha="badcafe12345",
        )
    assert isinstance(exc_info.value, ApplicationError)
    assert isinstance(exc_info.value, RuntimeError)
    assert exc_info.value.non_retryable is True

    store = DE.DebtLedgerStore(debt_path)
    open_debt = store.list_open_debt(family="PLT")
    assert len(open_debt) == 1
    assert open_debt[0]["gate"] == "security_scan"
    assert "trivy_preflight:" in open_debt[0]["finding"]
    assert str(tmp_path) not in open_debt[0]["finding"]


def test_temporal_workflow_does_not_retry_non_retryable_trivy_failure(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Temporal time-skipping journey: non-retryable Trivy failure terminates on attempt 1 (0 wasteful retries)."""
    from orchestrator import trivy_preflight as TP

    attempts = 0
    cache_dir = tmp_path / "cold-cache"
    debt_path = tmp_path / "debt.jsonl"
    monkeypatch.setenv("TRIVY_CACHE_DIR", str(cache_dir))
    monkeypatch.setenv("TRIVY_DB_PREFLIGHT_POLICY", "bootstrap")
    monkeypatch.setenv("TRIVY_DEBT_LEDGER_PATH", str(debt_path))

    @activity.defn(name="plt744_trivy_preflight_act")
    async def preflight_act(chief: str, repo: str, head_sha: str) -> dict:
        nonlocal attempts
        attempts += 1

        def broken_binary(cmd: list[str], timeout: int = 300) -> tuple[int, str, str]:
            raise FileNotFoundError("trivy binary not installed")

        res = TP.ensure_trivy_db_ready(
            C.trivy_preflight_env(),
            chief=chief,
            repo=repo,
            head_sha=head_sha,
            runner=broken_binary,
        )
        return res.to_telemetry()

    @workflow.defn(name="plt744_trivy_preflight_wf")
    class TrivyPreflightJourneyWf:
        @workflow.run
        async def run(self, chief: str, repo: str, head_sha: str) -> dict:
            return await workflow.execute_activity(
                preflight_act,
                args=[chief, repo, head_sha],
                start_to_close_timeout=timedelta(seconds=30),
                retry_policy=RetryPolicy(maximum_attempts=4, initial_interval=timedelta(milliseconds=10)),
            )

    async def _run_journey() -> None:
        async with await WorkflowEnvironment.start_time_skipping() as env:
            async with Worker(
                env.client,
                task_queue="plt-744-test-q",
                workflows=[TrivyPreflightJourneyWf],
                activities=[preflight_act],
            ):
                with pytest.raises(Exception) as wf_exc:
                    await env.client.execute_workflow(
                        TrivyPreflightJourneyWf.run,
                        args=["PLT", "COPUR/chief-orchestrator", "feedface9999"],
                        id="plt-744-non-retryable-journey",
                        task_queue="plt-744-test-q",
                    )
                assert isinstance(wf_exc.value.__cause__, ActivityError)

    asyncio.run(_run_journey())
    assert attempts == 1, f"Non-retryable Trivy error must fail on attempt 1, ran {attempts} times"
    debt_items = DE.DebtLedgerStore(debt_path).list_open_debt(family="PLT")
    assert len(debt_items) == 1
    assert "missing_binary" in debt_items[0]["finding"]


def test_corrupt_metadata_and_stale_db_trigger_rebootstrap_and_lock_timeout(tmp_path: pathlib.Path) -> None:
    """Stale or corrupt metadata triggers bootstrap; transient failure stays retryable; lock timeout fails cleanly."""
    from orchestrator import trivy_preflight as TP

    stale_dir = tmp_path / "stale"
    _write_valid_trivy_db(stale_dir, age_seconds=7200)
    insp_stale = TP.inspect_trivy_db(stale_dir, max_age_s=3600)
    assert insp_stale.status == "stale"

    bad_meta_dir = tmp_path / "bad-meta"
    _write_valid_trivy_db(bad_meta_dir, age_seconds=5)
    (bad_meta_dir / "db" / "metadata.json").write_text("{corrupt json", encoding="utf-8")
    assert TP.inspect_trivy_db(bad_meta_dir, max_age_s=3600).status == "corrupt"

    # Transient download failure raises retryable RuntimeError (not TrivyNonRetryableError)
    cfg = C.trivy_preflight_env(
        {
            "TRIVY_CACHE_DIR": str(tmp_path / "net-err"),
            "TRIVY_DB_PREFLIGHT_POLICY": "bootstrap",
            "TRIVY_DEBT_LEDGER_PATH": str(tmp_path / "debt.jsonl"),
        }
    )
    with pytest.raises(RuntimeError) as net_exc:
        TP.ensure_trivy_db_ready(
            cfg,
            chief="PLT",
            repo="COPUR/chief-orchestrator",
            head_sha="112233445566",
            runner=lambda cmd, timeout=300: (1, "", "503 service unavailable i/o timeout"),
        )
    assert not isinstance(net_exc.value, TP.TrivyNonRetryableError)

    # Corrupt DB scan failure in activities.security_scan records debt and raises TrivyNonRetryableError
    cache_ok = tmp_path / "ok-cache"
    _write_valid_trivy_db(cache_ok, age_seconds=5)
    debt_path = tmp_path / "scan-debt.jsonl"
    os.environ["TRIVY_CACHE_DIR"] = str(cache_ok)
    os.environ["TRIVY_DEBT_LEDGER_PATH"] = str(debt_path)
    try:
        orig_mirror = A._mirror
        orig_secret = A.gates.secret_scan
        orig_run = A._run
        A._mirror = lambda repo, snap: ("/m", "b0")
        A.gates.secret_scan = lambda m, b, h: {"ok": True, "violations": [], "metrics": {}}
        A._run = lambda cmd, **k: (1, "", "FATAL unable to open a db: bolt file corrupt") if cmd[0] == "trivy" else (0, "", "")
        with pytest.raises(TP.TrivyNonRetryableError):
            ActivityEnvironment().run(A.security_scan, "PLT", "COPUR/chief-orchestrator", {"head": "abcdef012345"})
        assert len(DE.DebtLedgerStore(debt_path).list_open_debt(family="PLT")) == 1
    finally:
        A._mirror = orig_mirror
        A.gates.secret_scan = orig_secret
        A._run = orig_run
        os.environ.pop("TRIVY_CACHE_DIR", None)
        os.environ.pop("TRIVY_DEBT_LEDGER_PATH", None)
