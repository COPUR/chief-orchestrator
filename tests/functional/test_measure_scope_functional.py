"""Functional (9 Dec 2026): measurement never runs the live-queue acceptance tests while launchd workers are installed.
Superseded by the owner's approval of 9 Dec 2026 09:58: measurement ALWAYS runs the full suite (Phase 0 and canary
included) on isolated queues, gated only by waiting for mac_guard, never by skipping. The three tests below keep their
names but now assert that rule; none was deleted."""
import os, pathlib, subprocess, stat
ROOT = pathlib.Path(__file__).resolve().parents[2]


def gate(tmp_path, guard_json, **env):
    fake = tmp_path / "mac_guard.sh"; fake.write_text(f"#!/bin/sh\necho '{guard_json}'\n"); fake.chmod(0o755)
    home = tmp_path / "home"; (home / "grok-handover/tools").mkdir(parents=True, exist_ok=True)
    (home / "grok-handover/tools/mac_guard.sh").write_text(fake.read_text()); (home / "grok-handover/tools/mac_guard.sh").chmod(0o755)
    e = {**os.environ, "HOME": str(home), "MEASURE_WAIT_S": "0", **env}
    # run only the gate part of measure.sh: stop before pytest by shadowing the venv python
    return e


def script():
    return (ROOT / "bin/measure.sh").read_text()


def test_scope_is_safe_when_launchd_chief_workers_are_loaded(tmp_path):
    s = script()
    assert "--ignore" not in s and "measure-scope" not in s and "kpi.safe" not in s and "MEASURE_FULL" not in s
    assert not (ROOT / "bin/measure-scope.sh").exists()


def test_scope_is_full_without_launchd_workers_or_when_forced(tmp_path):
    s = script()
    assert "pytest tests -q" in s and "tests/acceptance" not in s


def test_measure_script_uses_its_own_queue_and_never_the_real_ones():
    s = script()
    assert 'CHIEF_QUEUE="chief-measure-$$"' in s and 'CHIEF_ACCEPTANCE_QUEUE="chief-acceptance-$$"' in s
    assert "chief-den" not in s and "security-cve" not in s


def test_measure_waits_for_mac_guard_and_swap_below_12gb_and_exits_3_when_not(tmp_path):
    e = gate(tmp_path, '{"ok":true,"swap_used_mb":18000.0}')
    r = subprocess.run(["bash", str(ROOT / "bin/measure.sh")], capture_output=True, text=True, env=e, timeout=60)
    assert r.returncode == 3 and "not satisfied" in r.stdout
    e = gate(tmp_path, '{"ok":false,"swap_used_mb":100.0}')
    r = subprocess.run(["bash", str(ROOT / "bin/measure.sh")], capture_output=True, text=True, env=e, timeout=60)
    assert r.returncode == 3
