import os, subprocess, sys, time, pathlib, pytest
ROOT = pathlib.Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

@pytest.fixture(scope="session")
def root():
    return ROOT

@pytest.fixture(scope="session")
def worker():
    """Ensure the DEN worker runs (bin/worker.sh is idempotent)."""
    subprocess.run([str(ROOT / "bin/worker.sh"), "start"], check=True)
    yield
