"""Locked journey 6 (EL-137 round 9): gate-a worker graceful shutdown on SIGTERM.

The worker entry point must exit 0 promptly on SIGTERM even while the intake
watch loop is blocked inside one intake pass, and the systemd unit must bound
the stop with TimeoutStopSec and a KillMode.
"""
import os
import re
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
UNIT = REPO / "deploy" / "vm" / "chief-orch-worker@gate-a.service"
EXIT_BUDGET_S = 25.0

WRAPPER = r'''
import asyncio, sys
from orchestrator import gate_a_worker as g

async def _blocked_pass(*a, **k):
    with open(sys.argv[1], "w") as fh:
        fh.write("blocked")
    await asyncio.sleep(600)
    return []

g.process_intake_once = _blocked_pass
g.install_redacting_hooks()
asyncio.run(g._run_main())
'''


def _config_with_local_temporal(tmp_path: Path) -> Path:
    src = Path(os.environ.get("GATE_A_LOCKED_CONFIG", "/opt/agent-host/chief-orch-config/orchestrator.vm.yaml"))
    if not src.exists():
        pytest.skip("no orchestrator config available for the locked shutdown journey")
    dst = tmp_path / "orchestrator.vm.yaml"
    dst.write_text(src.read_text(encoding="utf-8"), encoding="utf-8")
    return dst


def test_locked_gate_a_worker_exits_promptly_on_sigterm_while_intake_pass_is_blocked(tmp_path):
    intake = tmp_path / "intake"
    intake.mkdir()
    (intake / "draft-shutdown.md").write_text("draft\n", encoding="utf-8")
    marker = tmp_path / "blocked.marker"
    wrapper = tmp_path / "busy_entry.py"
    wrapper.write_text(WRAPPER, encoding="utf-8")
    cfg = _config_with_local_temporal(tmp_path)
    env = dict(
        os.environ,
        PYTHONPATH=str(REPO / "src"),
        CHIEF_CONFIG=str(cfg),
        GATE_A_INTAKE_DIR=str(intake),
        GATE_A_APPROVALS_PATH=str(tmp_path / "order-approvals.json"),
    )
    env.pop("CREDENTIALS_DIRECTORY", None)
    log = open(tmp_path / "worker.log", "w")
    proc = subprocess.Popen([sys.executable, str(wrapper), str(marker)], cwd=str(REPO), env=env, stdout=log, stderr=subprocess.STDOUT)
    try:
        deadline = time.time() + 30
        while not marker.exists() and proc.poll() is None and time.time() < deadline:
            time.sleep(0.2)
        assert marker.exists(), "worker never entered the intake pass: " + (tmp_path / "worker.log").read_text()[-800:]
        started = time.time()
        proc.send_signal(signal.SIGTERM)
        try:
            rc = proc.wait(timeout=EXIT_BUDGET_S)
        except subprocess.TimeoutExpired:
            pytest.fail(f"worker still running {EXIT_BUDGET_S:.0f}s after SIGTERM while an intake pass was blocked")
        elapsed = time.time() - started
        assert rc == 0, f"worker exit code {rc} after SIGTERM (expected 0), after {elapsed:.1f}s"
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait()
        log.close()


def _unit_settings() -> dict:
    text = UNIT.read_text(encoding="utf-8")
    out = {}
    section = None
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or line.startswith(";"):
            continue
        if line.startswith("[") and line.endswith("]"):
            section = line[1:-1]
            continue
        if section == "Service" and "=" in line:
            k, v = line.split("=", 1)
            out[k.strip()] = v.strip()
    return out


def _seconds(value: str) -> float:
    m = re.fullmatch(r"(\d+(?:\.\d+)?)\s*(s|sec|seconds)?", value)
    if m:
        return float(m.group(1))
    m = re.fullmatch(r"(\d+(?:\.\d+)?)\s*(min|m|minutes?)", value)
    if m:
        return float(m.group(1)) * 60
    raise AssertionError(f"unparsable TimeoutStopSec: {value}")


def test_locked_gate_a_unit_bounds_stop_with_timeout_and_kill_mode():
    s = _unit_settings()
    assert "TimeoutStopSec" in s, "unit must set TimeoutStopSec"
    t = _seconds(s["TimeoutStopSec"])
    assert 10 <= t <= 60, f"TimeoutStopSec should be between 10s and 60s, got {s['TimeoutStopSec']}"
    assert s.get("KillMode") in {"mixed", "control-group"}, f"unit must set KillMode=mixed or control-group, got {s.get('KillMode')}"
