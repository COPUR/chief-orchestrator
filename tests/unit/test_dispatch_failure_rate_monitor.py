"""The 10-minute watchdog alerts when dispatch failures exceed 50% over 15 minutes with >= 5 attempts."""
from __future__ import annotations

import importlib.util
import pathlib

ROOT = pathlib.Path(__file__).resolve().parents[2]
spec = importlib.util.spec_from_file_location("hm_dispatch_rate", ROOT / "src/orchestrator/health_monitor.py")
hm = importlib.util.module_from_spec(spec)
spec.loader.exec_module(hm)


def line(status, card="PLT-1"):
    return f"2026-12-30 16:55:11,368 INFO orchestrator.vm_dispatch vm_dispatch completed: family=PLT card={card} status={status}"


def run(lines):
    r = hm.Report()
    hm.check_dispatch_failure_rate({}, r, 1_000_000.0, reader=lambda since, until: lines)
    return r


def test_outage_with_all_dispatches_failing_alerts():
    r = run([line("failed")] * 6 + ["unrelated"])
    assert "dispatch:failure-rate" in r.issues
    assert "dispatch" in r.checked


def test_exactly_half_failed_does_not_alert():
    r = run([line("failed")] * 3 + [line("ok")] * 3)
    assert "dispatch:failure-rate" not in r.issues


def test_fewer_than_five_attempts_does_not_alert():
    r = run([line("failed")] * 4)
    assert "dispatch:failure-rate" not in r.issues


def test_timeouts_count_as_failures():
    assert hm.dispatch_outcomes([line("timeout"), line("ok")]) == (2, 1)


def test_watchdog_runs_the_dispatch_check():
    src = (ROOT / "src/orchestrator/health_monitor.py").read_text()
    body = src.split("def collect_watchdog(", 1)[1].split("\ndef ", 1)[0]
    assert "check_dispatch_failure_rate(cfg, r, now)" in body


def test_agent_blocked_counts_as_failure():
    assert hm.dispatch_outcomes([line("agent_blocked"), line("ok")]) == (2, 1)
