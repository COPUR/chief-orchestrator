"""bin/worker.sh tracks the pid of the worker it started (pidfile from $!), never pgrep (9 Dec 2026).
Runs only against a throwaway WORKER_ROOT with a fake module `orchestrator.fake_worker`; no real Temporal queue is touched."""
import os, pathlib, shutil, signal, subprocess, time
import pytest

ROOT = pathlib.Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "bin/worker.sh"


def fake_root(tmp_path, name="root"):
    r = tmp_path / name
    (r / "src/orchestrator").mkdir(parents=True)
    (r / "src/orchestrator/__init__.py").write_text("")
    (r / "src/orchestrator/fake_worker.py").write_text("import time\nprint('fake worker up', flush=True)\ntime.sleep(120)\n")
    (r / "src/orchestrator/mask.py").write_text("def mask(s):\n    return s\n")
    return r


def run(root, *args):
    env = {**os.environ, "WORKER_ROOT": str(root), "WORKER_MODULE": "orchestrator.fake_worker", "WORKER_SKIP_GUARD": "1"}
    return subprocess.run(["bash", str(SCRIPT), *args], capture_output=True, text=True, env=env, timeout=60)


def pids_of(module):
    out = subprocess.run(["ps", "-axo", "pid,command"], capture_output=True, text=True).stdout
    return {int(l.split()[0]) for l in out.splitlines() if f"-m {module}" in l and "bash" not in l}


@pytest.fixture
def started():
    roots = []
    yield roots
    for r in roots:   # clean up only the fake workers these tests started
        run(r, "kill")


def test_script_does_not_use_pgrep():
    code = [l for l in SCRIPT.read_text().splitlines() if not l.lstrip().startswith("#")]
    assert not any("pgrep" in l for l in code)


def test_start_records_its_own_pid_and_stop_leaves_other_workers_alone(tmp_path, started):
    other = fake_root(tmp_path, "other")
    mine = fake_root(tmp_path, "mine")
    started += [other, mine]
    assert run(other, "start").returncode == 0
    other_pid = int((other / "var/worker.pid").read_text())
    assert run(mine, "start").returncode == 0
    mine_pid = int((mine / "var/worker.pid").read_text())
    assert mine_pid != other_pid
    assert {mine_pid, other_pid} <= pids_of("orchestrator.fake_worker")
    assert "running pid %d" % mine_pid in run(mine, "status").stdout
    run(mine, "stop")
    time.sleep(0.5)
    assert mine_pid not in pids_of("orchestrator.fake_worker")
    assert other_pid in pids_of("orchestrator.fake_worker"), "stop must not touch a worker it did not start"
    assert not (mine / "var/worker.pid").exists()


def test_start_is_idempotent_for_its_own_worker(tmp_path, started):
    mine = fake_root(tmp_path)
    started.append(mine)
    run(mine, "start")
    pid = (mine / "var/worker.pid").read_text()
    r = run(mine, "start")
    assert "worker running pid" in r.stdout and (mine / "var/worker.pid").read_text() == pid


def test_stale_or_foreign_pidfile_is_not_treated_as_running(tmp_path):
    mine = fake_root(tmp_path)
    (mine / "var").mkdir()
    (mine / "var/worker.pid").write_text("999999\n")
    assert run(mine, "status").stdout.strip() == "not running"
    sleeper = subprocess.Popen(["sleep", "30"])   # a live pid that is NOT our worker module
    try:
        (mine / "var/worker.pid").write_text(f"{sleeper.pid}\n")
        assert run(mine, "status").stdout.strip() == "not running"
        run(mine, "kill")
        assert sleeper.poll() is None, "kill must not kill a foreign process named by a stale pidfile"
    finally:
        sleeper.kill(); sleeper.wait()
