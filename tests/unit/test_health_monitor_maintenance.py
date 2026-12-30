import json
import subprocess
from pathlib import Path
from types import SimpleNamespace as NS

import pytest

from orchestrator import health_monitor as h

PLT = "chief-orch-worker@plt.service"
DEN = "chief-orch-worker@den.service"


@pytest.fixture
def cfg(tmp_path):
    c = h.defaults()
    c.update(state_dir=str(tmp_path / "state"), home=str(tmp_path / "home"),
             runtime=str(tmp_path), temp_root=str(tmp_path / "tmp"))
    Path(c["home"]).mkdir()
    Path(c["temp_root"]).mkdir()
    return c


def log(msg, ts, unit=PLT):
    return {"MESSAGE": msg, "_SYSTEMD_UNIT": unit, "__REALTIME_TIMESTAMP": str(int(ts * 1_000_000)),
            "__CURSOR": f"{ts}-{unit}-{msg}"}


def deployment(cfg, start, end, success=True, units=(PLT, DEN)):
    ident = h.begin_deploy(cfg, list(units), "revision", now=start)
    h.end_deploy(cfg, ident, success, now=end)
    return ident


def test_planned_deployments_are_excluded_but_crashes_are_not(cfg):
    deployment(cfg, 100, 110)
    deployment(cfg, 200, 210)
    windows = h.deploy_windows(cfg)
    entries = [log("Started worker", 105), log("Started worker", 205)]
    assert h.analyze_journal(entries, windows) == {}

    entries += [
        log("Started worker", 220),
        log("worker: Main process exited, code=exited, status=1/FAILURE", 207),
    ]
    assert h.analyze_journal(entries, windows) == {}
    entries.append(log("Started worker", 230))
    assert h.analyze_journal(entries, windows) == {"restart:" + PLT: 2}

    crash_loop = [
        log("worker: Main process exited, code=dumped, status=11/SEGV", 205),
        log("worker: Main process exited, code=exited, status=1/FAILURE", 206),
    ]
    assert h.analyze_journal(crash_loop, windows) == {"restart:" + PLT: 2}
    other = "chief-orch-worker@con.service"
    assert h.analyze_journal([log("Started worker", 105, other), log("Started worker", 106, other)],
                             windows) == {"restart:" + other: 2}


def test_abandoned_deployment_window_expires(cfg):
    h.begin_deploy(cfg, [PLT], now=100)
    windows = h.deploy_windows(cfg)
    late = 100 + h.DEPLOY_MAX_SECONDS + 1
    assert h.analyze_journal([log("Started worker", late), log("Started worker", late + 1)], windows) == {
        "restart:" + PLT: 2}


def journal(monkeypatch, entries):
    def fake(args, **kwargs):
        if args[0] == "journalctl":
            return "\n".join(json.dumps(e) for e in entries)
        return ""
    monkeypatch.setattr(h, "cmd", fake)


def test_activity_errors_before_successful_deploy_are_ignored(cfg, monkeypatch):
    error = "Activity function example is not registered on this worker"
    entries = [log(error, 90), log("ERROR HTTP 401 Unauthorized", 91)]
    journal(monkeypatch, entries)
    deployment(cfg, 100, 110, success=False)
    r = h.Report()
    h.check_journal(cfg, {}, r, 120)
    assert r.issues["journal:unregistered"]["text"].startswith("Son aralıkta 1 ")

    deployment(cfg, 130, 140)
    r = h.Report()
    h.check_journal(cfg, {}, r, 150)
    assert "journal:unregistered" not in r.issues
    assert "journal:auth401" in r.issues

    pending = {"pending": {"journal:unregistered": {
        "group": "journal", "text": "old", "recovery": "old"}}}
    sent = []
    h.notify(pending, r, lambda text: sent.append(text) or {})
    assert all("old" not in text for text in sent)
    assert not pending["pending"]

    entries.append(log(error, 160))
    r = h.Report()
    h.check_journal(cfg, {}, r, 170)
    assert r.issues["journal:unregistered"]["text"].startswith("Son aralıkta 1 ")


def test_recorded_restart_validates_units_and_idle_state(cfg, monkeypatch):
    calls = []
    monkeypatch.setattr(h, "running_agy", lambda: False)

    def fake_run(args, **kwargs):
        calls.append(args)
        return NS(returncode=0)

    monkeypatch.setattr(h.subprocess, "run", fake_run)
    monkeypatch.setattr(h, "cmd", lambda args, **kw: "revision" if args[0] == "git" else "active")
    with pytest.raises(ValueError):
        h.restart_deploy(cfg, ["telegram-bridge.service"])
    assert h.restart_deploy(cfg, [PLT], dry_run=True)["dry_run"]
    assert not calls and not h.deploy_windows(cfg)
    assert h.restart_deploy(cfg, [PLT])["success"]
    assert calls == [["sudo", "-n", "systemctl", "restart", PLT]]
    assert h.deploy_windows(cfg)[0]["success"]

    monkeypatch.setattr(h, "running_agy", lambda: True)
    with pytest.raises(RuntimeError):
        h.restart_deploy(cfg, [PLT])
    assert len(calls) == 1
    assert len(h.deploy_windows(cfg)) == 1


class Docker:
    def __init__(self):
        self.size = 4 * 1024 ** 3
        self.busy = False
        self.calls = []
        self.denied = False

    def inspect(self, args, **kwargs):
        assert args[:2] == ["docker", "inspect"]
        return subprocess.CompletedProcess(args, 0, stdout="running\n", stderr="")

    def cmd(self, args, **kwargs):
        self.calls.append(list(args))
        if args[:2] == ["docker", "top"]:
            return "Runner.Listener Runner.Listener run\n" + ("Runner.Worker Runner.Worker spawnclient\n" if self.busy else "")
        if args[:3] == ["docker", "exec", "copur-runner-den"]:
            rest = args[4:]
            if rest[:1] == ["ps"]:
                return ""
            if rest[:2] == ["system", "df"]:
                return "\n".join([
                    json.dumps({"Type": "Images", "Size": f"{self.size}B"}),
                    json.dumps({"Type": "Build Cache", "Size": "0B"}),
                    json.dumps({"Type": "Local Volumes", "Size": "20GB"}),
                ])
            if rest[:2] in (["builder", "prune"], ["image", "prune"]):
                if not self.denied:
                    self.size = 0
                return ""
            raise AssertionError(args)
        if args[:2] in (["docker", "builder"], ["docker", "image"]):
            return ""
        raise AssertionError(args)


@pytest.fixture
def docker(monkeypatch):
    d = Docker()
    monkeypatch.setattr(h.subprocess, "run", d.inspect)
    monkeypatch.setattr(h, "cmd", d.cmd)
    return d


def test_den_cache_limit_and_busy_runner(cfg, docker):
    docker.busy = True
    assert h.maintain_den_cache(cfg)["status"] == "busy"
    assert not any("prune" in c for c in docker.calls)

    docker.busy = False
    r = h.maintain_den_cache(cfg)
    assert r["status"] == "pruned" and r["after"] == 0
    prunes = [c for c in docker.calls if "prune" in c]
    assert len(prunes) == 2
    assert all(c[:4] == ["docker", "exec", "copur-runner-den", "docker"] for c in prunes)

    docker.size = 3 * 1024 ** 3
    docker.calls.clear()
    assert h.maintain_den_cache(cfg)["status"] == "within-limit"
    assert not any("prune" in c for c in docker.calls)

    docker.size = 4 * 1024 ** 3
    docker.denied = True
    assert h.maintain_den_cache(cfg)["status"] == "over-limit"


def fake_disk(monkeypatch, state):
    monkeypatch.setattr(h, "free_bytes", lambda cfg: state["free"])
    monkeypatch.setattr(h.os, "statvfs", lambda p: NS(f_bavail=state["free"], f_frsize=1))


@pytest.mark.parametrize("recover", [True, False])
def test_watchdog_cleans_before_sending_disk_alert(cfg, monkeypatch, recover):
    gib = 1024 ** 3
    state = {"free": 4 * gib}
    fake_disk(monkeypatch, state)
    cache = Path(cfg["home"]) / ".cache" / "go-build"
    cache.mkdir(parents=True)
    (cache / "data").write_text("cache")
    protected = Path(cfg["home"]) / "temporal-upgrade-backup"
    protected.mkdir()
    (protected / "data").write_text("keep")
    calls = []

    monkeypatch.setattr(h, "collect_watchdog", lambda c, s, n: h.Report())
    monkeypatch.setattr(h, "process_names", lambda: set())
    monkeypatch.setattr(h, "open_paths", lambda: [])

    def den(c, force=False):
        calls.append(("den", force))
        if recover:
            state["free"] = 12 * gib
        return {"status": "pruned"}

    monkeypatch.setattr(h, "maintain_den_cache", den)
    monkeypatch.setattr(h, "cmd", lambda args, **kw: calls.append(tuple(args)) or "")

    sent = []
    h.execute(cfg, "watchdog", dry_run=True, sender=lambda t: sent.append(t) or {})
    assert not calls and cache.exists()

    result = h.execute(cfg, "watchdog", sender=lambda t: sent.append(t) or {})
    assert calls[0] == ("den", True)
    assert protected.exists()
    if recover:
        assert cache.exists()
        assert sent == []
    else:
        assert not cache.exists()
        assert len(sent) == 1 and "disk" in sent[0].lower()
    assert result["disk_maintenance"]["low_disk"]


def test_cleanup_refuses_symlinks_protected_and_open_data(cfg):
    parent = Path(cfg["home"])
    target = parent / "board-data"
    target.mkdir()
    (target / "board-export.json").write_text("keep")
    assert not h.remove_cache_dir(target, parent, [])

    cache = parent / "cache"
    cache.mkdir()
    (cache / "file").write_text("x")
    assert not h.remove_cache_dir(cache, parent, [str(cache / "file")])
    assert not h.remove_cache_dir(cache, parent, None)
    link = parent / "link"
    link.symlink_to(cache, target_is_directory=True)
    assert not h.remove_cache_dir(link, parent, [])
    assert cache.exists() and target.exists()

    assert h.remove_cache_dir(cache, parent, [])
    assert not cache.exists()


def test_old_temporary_files_only(cfg, monkeypatch):
    gib = 1024 ** 3
    state = {"free": gib}
    fake_disk(monkeypatch, state)
    monkeypatch.setattr(h, "maintain_den_cache", lambda c, force=False: {"status": "busy"})
    monkeypatch.setattr(h, "cmd", lambda args, **kw: "")
    monkeypatch.setattr(h, "process_names", lambda: set())
    monkeypatch.setattr(h, "open_paths", lambda: [])
    temp = Path(cfg["temp_root"])
    old = temp / "trivy-123"
    new = temp / "trivy-456"
    unrelated = temp / "important"
    for p in (old, new, unrelated):
        p.mkdir()
        (p / "f").write_text("x")
    import os
    now = 2_000_000_000
    for p in (old, unrelated):
        os.utime(p / "f", (now - 8 * 3600, now - 8 * 3600))
        os.utime(p, (now - 8 * 3600, now - 8 * 3600))
    os.utime(new / "f", (now, now))
    os.utime(new, (now, now))
    h.low_disk_cleanup(cfg, now)
    assert not old.exists()
    assert new.exists() and unrelated.exists()


def test_cache_timer_units():
    d = Path(__file__).resolve().parents[2] / "deploy" / "vm" / "health-monitor"
    assert "OnCalendar=*:0/2" in (d / "vm-den-cache.timer").read_text()
    assert "--den-cache" in (d / "vm-den-cache.service").read_text()
    assert subprocess.run(["bash", "-n", str(d / "restart-orchestrator.sh")]).returncode == 0


@pytest.mark.parametrize("runner,size,expected", [
    ("copur-free-den", "4GB", True),
    ("copur-free-den", "2GB", False),
    ("copur-free-other", "4GB", False),
    (None, "4GB", False),
])
def test_den_completed_job_hook(tmp_path, runner, size, expected):
    import os
    fragment = Path(__file__).resolve().parents[2] / "deploy" / "vm" / "health-monitor" / "den-cache-hook.sh"
    bindir = tmp_path / "bin"
    bindir.mkdir()
    calls = tmp_path / "calls"
    docker = bindir / "docker"
    docker.write_text(
        "#!/bin/sh\n"
        f'echo "$*" >> "{calls}"\n'
        'if [ "$1" = system ]; then\n'
        f'  echo "Images|{size}"\n'
        '  echo "Build Cache|0B"\n'
        "fi\n")
    docker.chmod(0o755)
    env = dict(os.environ, PATH=str(bindir) + ":" + os.environ["PATH"])
    env.pop("START_DOCKER_SERVICE", None)
    env.pop("RUNNER_NAME", None)
    if runner is not None:
        env["RUNNER_NAME"] = runner
    calls.touch()
    subprocess.run(["bash", "-eu", str(fragment)], env=env, check=True, capture_output=True)
    assert ("prune" in calls.read_text()) == expected


def test_low_disk_cleanup_removes_rebuildable_trivy_db(cfg, monkeypatch):
    gib = 1024 ** 3
    state = {"free": gib}
    fake_disk(monkeypatch, state)
    monkeypatch.setattr(h, "maintain_den_cache", lambda c, force=False: {"status": "busy"})
    monkeypatch.setattr(h, "cmd", lambda args, **kw: "")
    monkeypatch.setattr(h, "process_names", lambda: set())
    monkeypatch.setattr(h, "open_paths", lambda: [])
    db = Path(cfg["home"]) / ".cache" / "trivy" / "db"
    db.mkdir(parents=True)
    (db / "trivy.db").write_text("cache")
    result = h.low_disk_cleanup(cfg)
    assert "cache-trivy-db" in result["actions"]
    assert not db.exists()


def test_low_disk_cleanup_keeps_trivy_db_while_trivy_runs(cfg, monkeypatch):
    gib = 1024 ** 3
    state = {"free": gib}
    fake_disk(monkeypatch, state)
    monkeypatch.setattr(h, "maintain_den_cache", lambda c, force=False: {"status": "busy"})
    monkeypatch.setattr(h, "cmd", lambda args, **kw: "")
    monkeypatch.setattr(h, "process_names", lambda: {"trivy"})
    monkeypatch.setattr(h, "open_paths", lambda: [])
    db = Path(cfg["home"]) / ".cache" / "trivy" / "db"
    db.mkdir(parents=True)
    (db / "trivy.db").write_text("cache")
    h.low_disk_cleanup(cfg)
    assert db.exists()
