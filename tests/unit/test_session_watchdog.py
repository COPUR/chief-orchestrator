"""Session ceilings and stall watchdog, including the ELMS-70 runaway pattern (T1, 45 min, 28.9M tokens)."""
from __future__ import annotations

import datetime as dt
import json
import pathlib
import sys

ROOT = pathlib.Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

from orchestrator import session_watchdog as sw  # noqa: E402

FIXTURE = ROOT / "tests" / "fixtures" / "elms70_transcript.jsonl"
START = dt.datetime(2026, 12, 31, 13, 40, 12, tzinfo=dt.timezone.utc).timestamp()


def _steps():
    out = []
    for line in FIXTURE.read_text().splitlines():
        rec = json.loads(line)
        out.append({**rec, "_ts": sw._ts(rec["created_at"])})
    return out


def _replay(step_s=30):
    steps = _steps()
    now = START
    end = START + 46 * 60
    while now <= end:
        seen = [s for s in steps if s["_ts"] <= now]
        summ = sw.summarize(seen, START)
        d = sw.evaluate(summ, now=now, started_at=START, tier="T1")
        if d:
            return now - START, summ["tokens"], d
        now += step_s
    return None


def test_tier_mapping():
    assert sw.tier_for("T3") == "T3"
    assert sw.tier_for(None, "gemini-4-carbon-low") == "T1"
    assert sw.tier_for(None, None, "xhigh") == "T4"
    assert sw.tier_for("low") == "T1"


def test_elms70_total_tokens_match_reported_burn():
    summ = sw.summarize(_steps(), START)
    assert summ["tokens"] == 28_903_182


def test_elms70_pattern_is_killed_before_print_timeout():
    hit = _replay()
    assert hit is not None, "ELMS-70 pattern must be killed"
    elapsed, tokens, decision = hit
    assert elapsed < 45 * 60
    assert decision["reason"] in {"stall_polling", "time_ceiling", "token_ceiling", "stall_silent"}
    # Must save a meaningful share of the 28.9M tokens burned by the runaway session.
    assert tokens < 0.9 * 28_903_182
    print("ELMS-70 kill", int(elapsed), tokens, decision)


def test_token_ceiling_kills():
    s = {"tokens": 27_500_001, "last_progress": 1000, "last_step": 1000, "polls_since_progress": 0}
    d = sw.evaluate(s, now=1100, started_at=1000, tier="T1")
    assert d and d["reason"] == "token_ceiling"


def test_time_ceiling_kills_without_transcript():
    d = sw.evaluate({}, now=1000 + 1921, started_at=1000, tier="T1", transcript_seen=False)
    assert d and d["reason"] == "time_ceiling"
    assert sw.evaluate({}, now=1000 + 900, started_at=1000, tier="T2", transcript_seen=False) is None


def test_stall_polling_needs_repeats_and_idle():
    base = {"tokens": 1000, "last_step": 1990}
    assert sw.evaluate({**base, "polls_since_progress": 2, "last_progress": 1000}, now=2000, started_at=1000, tier="T3") is None
    assert sw.evaluate({**base, "polls_since_progress": 3, "last_progress": 1800}, now=2000, started_at=1000, tier="T3") is None
    d = sw.evaluate({**base, "polls_since_progress": 3, "last_progress": 1500}, now=2000, started_at=1000, tier="T3")
    assert d and d["reason"] == "stall_polling"


def test_silent_session_killed():
    s = {"tokens": 10, "last_progress": 1000, "last_step": 1000, "polls_since_progress": 0}
    d = sw.evaluate(s, now=1000 + 721, started_at=1000, tier="T4")
    assert d and d["reason"] == "stall_silent"


def test_progress_resets_poll_counter():
    steps = [
        {"_ts": 10, "type": "PLANNER_RESPONSE", "tool_calls": [{"name": "schedule"}]},
        {"_ts": 20, "type": "PLANNER_RESPONSE", "tool_calls": [{"name": "schedule"}]},
        {"_ts": 30, "type": "PLANNER_RESPONSE", "tool_calls": [{"name": "edit_file"}]},
        {"_ts": 40, "type": "PLANNER_RESPONSE", "tool_calls": [{"name": "schedule"}]},
    ]
    assert sw.summarize(steps, 0)["polls_since_progress"] == 1


def test_find_transcript_by_order(tmp_path):
    d = tmp_path / "conv1" / ".system_generated" / "logs"
    d.mkdir(parents=True)
    (d / "transcript.jsonl").write_text(FIXTURE.read_text())
    found = sw.find_transcripts("/x/orders/backlog-elms-elms_70.md", START, tmp_path)
    assert len(found) == 1
    assert sw.find_transcripts("/x/orders/other.md", START, tmp_path) == []
    steps = sw.read_steps(found, START)
    assert sw.summarize(steps, START)["tokens"] == 28_903_182


def test_run_monitored_kills_process_group_on_time_ceiling(tmp_path):
    import subprocess
    marker = tmp_path / "child.pid"
    script = f"sleep 300 & echo $! > {marker}; wait"
    proc, decision = sw.run_monitored(
        ["bash", "-c", script], timeout=60, tier="T1",
        cfg={"ceilings": {"T1": {"seconds": 2}}}, poll_s=0.5, order_path="", brain_dir=tmp_path,
    )
    assert decision and decision["reason"] == "time_ceiling"
    import os, time
    pid = int(marker.read_text().strip())
    time.sleep(0.3)
    try:
        os.kill(pid, 0)
        alive = True
    except OSError:
        alive = False
    assert not alive, "background child must be terminated with the session"


def test_run_monitored_returns_normal_completion():
    proc, decision = sw.run_monitored(["bash", "-c", "echo done"], timeout=30, poll_s=0.2)
    assert decision is None and proc.returncode == 0 and proc.stdout.strip() == "done"


def test_status_report_lists_kills(tmp_path):
    from orchestrator import status_report as sr
    log = tmp_path / "kills.jsonl"
    now = dt.datetime(2026, 12, 31, 15, 0, tzinfo=dt.timezone.utc)
    log.write_text(json.dumps({"ts": "2026-12-31T14:55:00+00:00", "card_key": "ELMS-70", "tier": "T1",
                               "model": "gemini-4-carbon-low", "tokens": 23151974, "reason": "time_ceiling"}) + "\n"
                   + json.dumps({"ts": "2026-12-31T10:00:00+00:00", "card_key": "OLD-1", "reason": "x"}) + "\n")
    kills = sr.watchdog_kills(now - dt.timedelta(minutes=15), now, log)
    lines = sr.watchdog_kill_lines(kills)
    assert len(kills) == 1
    assert "ELMS-70" in lines[1] and "T1" in lines[1] and "gemini-4-carbon-low" in lines[1]
    assert "23151974" in lines[1] and "time_ceiling" in lines[1]
