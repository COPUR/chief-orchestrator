"""Per-tier session ceilings and stall watchdog for agy chief dispatches.

agy exposes no live token counter on stdout (JSON is written only at exit), so live usage is read
from the conversation transcript that agy appends while it runs:
``<brain>/<conversation_id>/.system_generated/logs/transcript.jsonl``. Every PLANNER_RESPONSE step
carries ``input_tokens``, ``cache_read_tokens`` and ``output_tokens``; their sum over the steps of the
current dispatch is the session's token usage (the same figure that reached 28.9M on ELMS-70).

A session is terminated when it exceeds its tier's token or wall-clock ceiling (defaults calibrated
from the p95 of successful historical runs), or when the stall watchdog sees it waiting on / polling
background work (``schedule`` timers, "running as a background task") without file or commit progress.
"""
from __future__ import annotations

import datetime as dt
import json
import os
import pathlib
import signal
import subprocess
import time
from typing import Any, Callable, Mapping

BRAIN_DIR = pathlib.Path("~/.gemini/antigravity-cli/brain").expanduser()

# Defaults: p95 of successful historical runs per tier (transcript tokens incl. cache reads, wall seconds).
DEFAULT_CEILINGS: dict[str, dict[str, float]] = {
    "T1": {"tokens": 27_500_000, "seconds": 1920},   # gemini-4-carbon-low: p95 27.47M tok, 1920 s (27 ok runs)
    "T2": {"tokens": 7_200_000, "seconds": 975},     # gemini-4-neon-medium: p95 7.17M tok, 973 s (48 ok runs)
    "T3": {"tokens": 10_600_000, "seconds": 1225},   # gemini-4-neon-high: p95 10.64M tok, 1223 s (135 ok runs)
    "T4": {"tokens": 18_200_000, "seconds": 2075},   # gemini-4-neon-xhigh: p95 18.22M tok, 2075 s (105 ok runs)
}
MODEL_TIER = {
    "gemini-4-carbon-low": "T1",
    "gemini-4-neon-medium": "T2",
    "gemini-4-neon-high": "T3",
    "gemini-4-neon-xhigh": "T4",
}
# Stall watchdog defaults.
DEFAULT_STALL = {
    "poll_repeats": 3,        # schedule/background waits since last file or commit progress
    "poll_idle_s": 360,       # ...and no such progress for at least this long
    "silence_s": 720,         # no new transcript step at all for this long (successful max gap 11.3 min)
}
WRITE_TOOLS = {"write_file", "edit_file", "replace_file_content", "multi_replace_file_content", "write_to_file"}


def tier_for(tier: Any = None, model: Any = None, effort: Any = None) -> str:
    t = str(tier or "").strip().upper()
    if t in DEFAULT_CEILINGS:
        return t
    m = str(model or "").strip().lower()
    if m in MODEL_TIER:
        return MODEL_TIER[m]
    e = str(effort or t).strip().lower()
    return {"low": "T1", "medium": "T2", "high": "T3", "xhigh": "T4", "max": "T4"}.get(e, "T1")


def ceilings_for(tier: str, cfg: Mapping[str, Any] | None = None) -> dict[str, float]:
    base = dict(DEFAULT_CEILINGS.get(tier, DEFAULT_CEILINGS["T1"]))
    over = ((cfg or {}).get("ceilings") or {}).get(tier) or {}
    for k in ("tokens", "seconds"):
        if over.get(k):
            base[k] = float(over[k])
    return base


def _ts(raw: Any) -> float | None:
    try:
        return dt.datetime.fromisoformat(str(raw).replace("Z", "+00:00")).timestamp()
    except (TypeError, ValueError):
        return None


def find_transcripts(order_path: str, started_at: float, brain_dir: pathlib.Path | None = None) -> list[pathlib.Path]:
    """Transcripts of conversations that received this order at/after the dispatch start."""
    root = brain_dir or BRAIN_DIR
    name = pathlib.Path(str(order_path)).name
    found: list[pathlib.Path] = []
    if not root.is_dir() or not name:
        return found
    for d in root.iterdir():
        logs = d / ".system_generated" / "logs"
        t = logs / "transcript.jsonl"
        try:
            if not t.is_file() or t.stat().st_mtime < started_at - 5:
                continue
        except OSError:
            continue
        try:
            with t.open(errors="replace") as fh:
                for line in fh:
                    if name not in line:
                        continue
                    try:
                        rec = json.loads(line)
                    except ValueError:
                        continue
                    ts = _ts(rec.get("created_at"))
                    if rec.get("type") == "USER_INPUT" and ts is not None and ts >= started_at - 120:
                        found.append(t)
                        break
        except OSError:
            continue
    return found


def read_steps(paths: list[pathlib.Path], started_at: float) -> list[dict[str, Any]]:
    steps: list[dict[str, Any]] = []
    for p in paths:
        try:
            lines = p.read_text(errors="replace").splitlines()
        except OSError:
            continue
        # Only steps from the dispatch's own user input onwards (a reused conversation has older steps).
        begin = None
        parsed = []
        for line in lines:
            try:
                parsed.append(json.loads(line))
            except ValueError:
                continue
        for i, rec in enumerate(parsed):
            ts = _ts(rec.get("created_at"))
            if rec.get("type") == "USER_INPUT" and ts is not None and ts >= started_at - 120:
                begin = i
        if begin is None:
            continue
        for rec in parsed[begin:]:
            ts = _ts(rec.get("created_at"))
            if ts is not None:
                steps.append({**rec, "_ts": ts})
    steps.sort(key=lambda r: (r["_ts"], r.get("step_index") or 0))
    return steps


def summarize(steps: list[dict[str, Any]], started_at: float) -> dict[str, Any]:
    tokens = 0
    calls = 0
    last_progress = started_at
    last_step = started_at
    polls = 0
    waits_background = 0
    for rec in steps:
        ts = rec["_ts"]
        last_step = max(last_step, ts)
        kind = rec.get("type")
        if kind == "PLANNER_RESPONSE":
            calls += 1
            tokens += int(rec.get("input_tokens") or 0) + int(rec.get("cache_read_tokens") or 0) + int(rec.get("output_tokens") or 0)
            for tc in rec.get("tool_calls") or []:
                name = str(tc.get("name") or "")
                if name in WRITE_TOOLS:
                    last_progress, polls = ts, 0
                elif name == "schedule":
                    polls += 1
        elif kind == "GENERIC":
            content = str(rec.get("content") or "")
            if "running as a background task" in content:
                waits_background += 1
            if "files changed" in content:
                last_progress, polls = ts, 0
    return {
        "tokens": tokens,
        "model_calls": calls,
        "last_progress": last_progress,
        "last_step": last_step,
        "polls_since_progress": polls,
        "background_waits": waits_background,
    }


def evaluate(
    summary: Mapping[str, Any],
    *,
    now: float,
    started_at: float,
    tier: str,
    cfg: Mapping[str, Any] | None = None,
    transcript_seen: bool = True,
) -> dict[str, Any] | None:
    """Return a kill decision {reason, ...} or None to keep running."""
    cfg = cfg or {}
    ceil = ceilings_for(tier, cfg)
    stall = {**DEFAULT_STALL, **(cfg.get("stall") or {})}
    elapsed = now - started_at
    tokens = int(summary.get("tokens") or 0)
    if transcript_seen and tokens > ceil["tokens"]:
        return {"reason": "token_ceiling", "detail": f"tokens {tokens} > {tier} ceiling {int(ceil['tokens'])}"}
    if elapsed > ceil["seconds"]:
        return {"reason": "time_ceiling", "detail": f"elapsed {int(elapsed)}s > {tier} ceiling {int(ceil['seconds'])}s"}
    if transcript_seen:
        idle = now - float(summary.get("last_progress") or started_at)
        polls = int(summary.get("polls_since_progress") or 0)
        if polls >= int(stall["poll_repeats"]) and idle >= float(stall["poll_idle_s"]):
            return {
                "reason": "stall_polling",
                "detail": f"{polls} scheduled/background waits and no file or commit progress for {int(idle)}s",
            }
        silent = now - float(summary.get("last_step") or started_at)
        if silent >= float(stall["silence_s"]):
            return {"reason": "stall_silent", "detail": f"no new transcript step for {int(silent)}s"}
    return None


def order_caused_stall(order_path: str) -> bool:
    """True when the order itself tells the agent to wait for or poll external CI/background work."""
    try:
        text = pathlib.Path(os.path.expanduser(str(order_path))).read_text(errors="replace").lower()
    except OSError:
        return False
    import re

    return bool(re.search(r"(wait|poll|bekle)\w*\s+(for\s+)?(the\s+)?(ci|checks?|background|actions)", text))


def kill_tree(proc: subprocess.Popen) -> None:
    try:
        pgid = os.getpgid(proc.pid)
    except OSError:
        return
    for sig, wait in ((signal.SIGTERM, 10), (signal.SIGKILL, 5)):
        try:
            os.killpg(pgid, sig)
        except OSError:
            return
        try:
            proc.wait(timeout=wait)
            # give the dispatcher trap a moment; then make sure no group member survives
            time.sleep(0.5)
            try:
                os.killpg(pgid, 0)
            except OSError:
                return
        except subprocess.TimeoutExpired:
            continue
    try:
        os.killpg(pgid, signal.SIGKILL)
    except OSError:
        pass


def run_monitored(
    cmd: list[str],
    *,
    timeout: int,
    env: dict[str, str] | None = None,
    tier: str = "T1",
    order_path: str = "",
    cfg: Mapping[str, Any] | None = None,
    poll_s: float = 15.0,
    clock: Callable[[], float] = time.time,
    brain_dir: pathlib.Path | None = None,
) -> tuple[subprocess.CompletedProcess, dict[str, Any] | None]:
    """Run the dispatcher in its own process group and enforce ceilings and the stall watchdog."""
    started = clock()
    proc = subprocess.Popen(
        cmd, shell=False, text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        env=dict(env) if env is not None else None, start_new_session=True,
    )
    decision = None
    last = summarize([], started)
    while True:
        try:
            out, err = proc.communicate(timeout=poll_s)
            return subprocess.CompletedProcess(cmd, proc.returncode, out, err), None
        except subprocess.TimeoutExpired:
            pass
        now = clock()
        paths = find_transcripts(order_path, started, brain_dir) if order_path else []
        if paths:
            last = summarize(read_steps(paths, started), started)
        decision = evaluate(last, now=now, started_at=started, tier=tier, cfg=cfg, transcript_seen=bool(paths))
        if decision is None and now - started >= timeout:
            kill_tree(proc)
            out, err = proc.communicate()
            raise subprocess.TimeoutExpired(cmd=cmd, timeout=timeout, output=out, stderr=err)
        if decision is not None:
            kill_tree(proc)
            out, err = proc.communicate()
            decision = {
                **decision,
                "tier": tier,
                "tokens": int(last.get("tokens") or 0),
                "elapsed_s": int(now - started),
                "model_calls": int(last.get("model_calls") or 0),
                "live_signal": "agy transcript.jsonl per-step usage" if paths else "wall clock only (transcript not found)",
            }
            return subprocess.CompletedProcess(cmd, proc.returncode if proc.returncode is not None else -15, out, err), decision
