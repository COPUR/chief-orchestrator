"""Unit tests never reach the real Temporal server (live queues chief-*, security-cve, release live there).
Integration tests, which use throwaway it-* / steward-it-* queues, are the only ones that connect."""
import pathlib, sys
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[2] / "src"))
import pytest


@pytest.fixture(autouse=True)
def _no_real_temporal(monkeypatch):
    from orchestrator import client as CL

    async def blocked(*a, **k):
        raise AssertionError("unit test tried to connect to the real Temporal server")
    monkeypatch.setattr(CL, "connect", blocked)
