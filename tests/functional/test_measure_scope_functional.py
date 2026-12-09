"""Functional (9 Dec 2026): measurement never runs the live-queue acceptance tests while launchd workers are installed."""
import os, pathlib, subprocess, stat
ROOT = pathlib.Path(__file__).resolve().parents[2]


def scope(tmp_path, launchctl_out, **env):
    fake = tmp_path / "launchctl"; fake.write_text(f"#!/bin/sh\nprintf '%s' '{launchctl_out}'\n"); fake.chmod(fake.stat().st_mode | stat.S_IEXEC)
    e = {**os.environ, "PATH": f"{tmp_path}:{os.environ['PATH']}", **env}; e.pop("MEASURE_FULL", None); e.update(env)
    return subprocess.run([str(ROOT / "bin/measure-scope.sh")], capture_output=True, text=True, env=e).stdout.strip()


def test_scope_is_safe_when_launchd_chief_workers_are_loaded(tmp_path):
    assert scope(tmp_path, "123\t0\tcom.copur.chief-orch.den") == "safe"


def test_scope_is_full_without_launchd_workers_or_when_forced(tmp_path):
    assert scope(tmp_path, "1\t0\tcom.apple.other") == "full"
    assert scope(tmp_path, "123\t0\tcom.copur.chief-orch.den", MEASURE_FULL="1") == "full"


def test_measure_script_uses_its_own_queue_and_never_the_real_ones():
    s = (ROOT / "bin/measure.sh").read_text()
    assert 'CHIEF_QUEUE="chief-measure-$$"' in s and "measure-scope.sh" in s
    assert "chief-den" not in s and "security-cve" not in s
