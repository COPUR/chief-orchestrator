import os, subprocess, sys, time, pathlib, pytest
ROOT = pathlib.Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

@pytest.fixture(scope="session")
def root():
    return ROOT

@pytest.fixture(scope="session")
def worker():
    """Start the acceptance run's OWN worker on its dedicated queue (config: chief-acceptance-<pytest pid>), tracked by pid.
    Never bin/worker.sh: its pidfile is filled by pgrep and could be a launchd worker on a live queue. Stopped at the end.
    (Changed with Ali's approval, 9 Dec 2026 09:58 Dubai; assertions unchanged.)"""
    from orchestrator import accworker
    accworker.start()
    yield
    accworker.stop()
