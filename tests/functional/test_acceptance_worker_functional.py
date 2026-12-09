"""Functional (Ali approved 9 Dec 2026 09:58 Dubai): the Phase 0 acceptance worker runs on its own queue and the A2 kill
targets only the worker the test started (tracked pid + CHIEF_QUEUE read from the process), never a launchd worker."""
import os, pathlib, signal, subprocess, sys, time
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[2] / "src"))
import pytest
from orchestrator import accworker as AW, config as C

FAKE = "import time\ntime.sleep(120)\n"


@pytest.fixture()
def fake(tmp_path):
    p = tmp_path / "fake_worker.py"; p.write_text(FAKE)
    procs = []
    def spawn(queue):
        pr = subprocess.Popen([sys.executable, str(p)], env={**os.environ, "CHIEF_QUEUE": queue})
        procs.append(pr); return pr
    yield spawn
    for pr in procs:
        if pr.poll() is None:
            pr.kill()
        pr.wait()


def test_process_queue_reads_chief_queue_from_the_process_environment(fake):
    pr = fake("chief-acceptance-x")
    time.sleep(0.5)
    assert AW.process_queue(pr.pid) == "chief-acceptance-x"


def test_kill_refuses_a_worker_that_serves_a_live_queue(fake, tmp_path):
    live = fake("chief-den")
    time.sleep(0.5)
    pf = tmp_path / "pid"; pf.write_text(f"{live.pid}\n")
    with pytest.raises(AW.RefusedToKill, match="live queue"):
        AW.kill_tracked(pf, C.load(env={}))
    assert live.poll() is None, "the live (launchd-like) worker must still be running"


def test_kill_stops_only_the_tracked_acceptance_worker(fake, tmp_path):
    live, mine = fake("chief-den"), fake(C.acceptance_queue(C.load(env={})))
    time.sleep(0.5)
    pf = tmp_path / "pid"; pf.write_text(f"{mine.pid}\n")
    assert AW.kill_tracked(pf, C.load(env={})) == mine.pid
    mine.wait(timeout=10)
    assert live.poll() is None and not pf.exists()


def test_kill_with_no_pidfile_or_dead_pid_is_a_noop(tmp_path):
    assert AW.kill_tracked(tmp_path / "none", C.load(env={})) is None
    pf = tmp_path / "pid"; pf.write_text("999999\n")
    assert AW.kill_tracked(pf, C.load(env={})) is None


def test_pidfile_is_per_test_process_and_under_var_dir():
    c = C.load(env={})
    assert AW.pidfile(c, owner=77).name == "acceptance-worker-77.pid"


def test_phase0_reads_its_queue_from_config_and_never_names_a_live_queue():
    import io, tokenize
    root = pathlib.Path(__file__).resolve().parents[2]
    for name in ("test_phase0.py", "conftest.py", "test_canary.py"):
        src = (root / "tests/acceptance" / name).read_text()
        code = "".join(t.string for t in tokenize.generate_tokens(io.StringIO(src).readline)
                       if t.type not in (tokenize.COMMENT, tokenize.STRING))
        assert 'task_queue="chief-den"' not in src.replace(" ", ""), name
        assert "worker.sh" not in code, name
    p0 = (root / "tests/acceptance/test_phase0.py").read_text()
    assert "ACC_QUEUE = _config.acceptance_queue()" in p0 and p0.count("task_queue=ACC_QUEUE)") == 2


def _cfg(tmp_path, wait=0):
    c = C.load(env={})
    c["paths"]["var_dir"] = str(tmp_path / "var")
    c["acceptance"]["worker_start_wait_s"] = wait
    return c


def test_start_launches_own_worker_on_acceptance_queue_tracks_pid_and_is_idempotent(fake, tmp_path, monkeypatch):
    c = _cfg(tmp_path)
    q = C.acceptance_queue(c)
    started = []
    real_popen = subprocess.Popen
    def fake_popen(cmd, **kw):
        if cmd[0] == "ps":
            return real_popen(cmd, **kw)
        assert cmd[-2:] == ["-m", "orchestrator.worker"] and kw["env"]["CHIEF_QUEUE"] == q
        kw.pop("start_new_session", None)
        pr = real_popen([sys.executable, str(tmp_path / "fake_worker.py")], env=kw["env"]); started.append(pr); return pr
    monkeypatch.setattr(AW.subprocess, "Popen", fake_popen)
    pid = AW.start(c)
    time.sleep(0.5)
    assert AW.pidfile(c).read_text().strip() == str(pid) and AW.process_queue(pid) == q
    assert AW.start(c) == pid and len(started) == 1          # already running: reused, no second worker
    assert AW.stop(c) == pid
    assert not AW.pidfile(c).exists()


def test_start_reports_a_worker_that_exits_early(tmp_path, monkeypatch):
    c = _cfg(tmp_path, wait=3)
    real_popen = subprocess.Popen
    def dead_popen(cmd, **kw):
        if cmd[0] == "ps":
            return real_popen(cmd, **kw)
        kw.pop("start_new_session", None)
        return real_popen([sys.executable, "-c", "raise SystemExit(1)"], **kw)
    monkeypatch.setattr(AW.subprocess, "Popen", dead_popen)
    with pytest.raises(RuntimeError, match="exited early"):
        AW.start(c)
