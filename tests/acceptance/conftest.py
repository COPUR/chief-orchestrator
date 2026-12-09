import os, subprocess, sys, time, pathlib, pytest
ROOT = pathlib.Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

@pytest.fixture(scope="session")
def root():
    return ROOT

@pytest.fixture(scope="session")
def worker():
    """Start the acceptance run's OWN worker on its dedicated queue (config: chief-acceptance-<pytest pid>), tracked by pid,
    against the acceptance tests' OWN Temporal (compose.acceptance.yml, separate port): one acceptance session at a time
    (session_lock), the acceptance Temporal ensured up before the worker starts. Never bin/worker.sh and never the live
    chief-orch-temporal. Stopped at the end. (Changed with Ali's approval, 9 Dec 2026 09:58 and 11:16 Dubai; assertions unchanged.)"""
    from orchestrator import accworker, acctemporal
    with acctemporal.session_lock():
        started = acctemporal.ensure()
        accworker.start()
        yield
        accworker.stop()
        if started:
            acctemporal.down()
