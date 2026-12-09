"""Unit: the nightly cve-rescan worker boots like the chief worker (wait for Temporal, masked capped logs) so launchd can own it."""
import asyncio, pathlib, sys
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[2] / "src"))
import pytest
from orchestrator import rescan_worker as RW, workerboot as WB


def test_rescan_worker_waits_for_temporal_through_the_shared_boot(monkeypatch):
    calls = []

    async def fake_connect_with_retry(*a, **k):
        calls.append("retry-connect")
        raise RuntimeError("stop here")
    monkeypatch.setattr(WB, "connect_with_retry", fake_connect_with_retry)
    monkeypatch.setenv("CVE_RESCAN_QUEUE", "it-never-used")
    with pytest.raises(RuntimeError, match="stop here"):
        asyncio.run(RW.main())
    assert calls == ["retry-connect"]


def test_rescan_worker_uses_the_configured_queue_when_env_is_unset(monkeypatch):
    monkeypatch.delenv("CVE_RESCAN_QUEUE", raising=False)
    from orchestrator import cverescan as C
    assert C.load_targets()["schedule"]["task_queue"] == "security-cve"
