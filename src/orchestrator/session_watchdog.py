"""Per-tier session ceilings and stall watchdog for agy chief dispatches.

agy exposes no live token counter on stdout (JSON is written only at exit), so live usage is read
from the conversation transcript that agy appends while it runs:
``<brain>/<conversation_id>/.system_generated/logs/transcript.jsonl``. Every PLANNER_RESPONSE step
carries ``input_tokens``, ``cache_read_tokens`` and ``output_tokens``; their sum over the steps of the
current dispatch is the session's token usage (the same figure that reached 28.9M on ELMS-70).

A session is terminated when it exceeds its tier's token or wall-clock ceiling (defaults calibrated
from the p95 of successful historical runs), or when the stall watchdog detects CI or background-task
polling, repeated or near-identical tool calls, or high token growth or token rate without file or
commit progress.
"""
from __future__ import annotations

import datetime as dt
import re
from collections import Counter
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
# Stall watchdog defaults. Thresholds were checked against all successful historical transcripts.
DEFAULT_STALL: dict[str, Any] = {
    "silence_s": 720,         # no new transcript step at all for this long (successful max gap 11.3 min)
}
CI_POLL_RE = re.compile(
    r"(pr checks|statuscheckrollup|run view|run watch|run list|check-runs|actions/runs|actions/jobs|github actions|\bci\b)",
    re.I,
)
# Polling alone is common in successful sessions near their end. Each rule therefore combines
# polling or repetition with continued token use and no workspace change.
STALL_RULES: list[dict[str, Any]] = [
    {
        "name": "repeated CI polling after background waits",
        "reason": "stall_polling",
        "min": {"ci": 6, "timers_total": 5, "tokens": 20_000_000, "polls": 2},
    },
    {
        "name": "prolonged polling without workspace change",
        "reason": "stall_polling",
        "min": {"waited": 840, "polls": 2},
        "tiers": ["T1", "T2"],
    },
    {
        "name": "repeated identical or near-identical tool calls",
        "reason": "stall_repeated_tools",
        "min": {"similar": 4, "timers_total": 5, "polls": 1},
        "tiers": ["T1"],
    },
    {
        "name": "repeated tool calls during prolonged polling",
        "reason": "stall_repeated_tools",
        "min": {"repeated": 4, "waited": 360, "polls": 2},
        "tiers": ["T1"],
    },
    {
        "name": "token growth across repeated CI waits",
        "reason": "stall_token_growth",
        "min": {"since": 1_000_000, "ci_total": 8, "timers_total": 8, "polls": 1},
    },
    {
        "name": "token growth without workspace change",
        "reason": "stall_token_growth",
        "min": {"since": 7_500_000, "idle": 120},
        "tiers": ["T1", "T2", "T3"],
    },
    {
        "name": "token growth without workspace change",
        "reason": "stall_token_growth",
        "min": {"since": 10_500_000, "idle": 120},
        "tiers": ["T4"],
    },
    {
        "name": "high token rate during prolonged polling",
        "reason": "stall_token_rate",
        "min": {"rate": 700_000, "waited": 360, "polls": 2, "idle": 360},
        "tiers": ["T1", "T2", "T3"],
    },
    {
        "name": "high token rate during repeated background waits",
        "reason": "stall_token_rate",
        "min": {"rate": 1_000_000, "timers_total": 4, "tokens": 12_000_000, "elapsed": 1_800, "since": 1_000_000},
    },
    {
        "name": "high token rate during CI polling",
        "reason": "stall_token_rate",
        "min": {"rate": 1_300_000, "polls": 3, "idle": 120},
        "tiers": ["T1"],
    },
]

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


def _arg_text(tc: Mapping[str, Any]) -> str:
    args = tc.get("args") or {}
    if not isinstance(args, Mapping):
        return str(args)
    v = None
    for k in ("CommandLine", "Prompt", "Path"):
        if args.get(k):
            v = args[k]
            break
    if v is None:
        return json.dumps(args, ensure_ascii=False, sort_keys=True)
    s = v if isinstance(v, str) else json.dumps(v, ensure_ascii=False)
    try:
        if s.startswith('"') and s.endswith('"'):
            decoded = json.loads(s)
            if isinstance(decoded, str):
                s = decoded
    except ValueError:
        pass
    return s


def _normalize(s: str) -> str:
    s = re.sub(r"\|\|\s*true", "", s.lower())
    s = re.sub(r"\b[0-9a-f]{7,}\b", "#", s)
    s = re.sub(r"\d+", "#", s)
    return re.sub(r"\s+", " ", s).strip()


def summarize(steps: list[dict[str, Any]], started_at: float) -> dict[str, Any]:
    tokens = 0
    calls = 0
    last_progress = started_at
    last_step = started_at
    waits_background = 0
    polls = 0
    ci_polls = 0
    first_poll = None
    tokens_at_progress = 0
    ci_total = 0
    timers_total = 0
    repeats: Counter[str] = Counter()
    recent: list[tuple[str, set[str]]] = []
    near = 0
    repeated = 0

    def progress(ts: float) -> None:
        nonlocal last_progress, polls, ci_polls, first_poll, tokens_at_progress, near, repeated
        last_progress = ts
        polls = ci_polls = 0
        first_poll = None
        tokens_at_progress = tokens
        repeats.clear()
        recent.clear()
        near = repeated = 0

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
                    progress(ts)
                    continue
                if name not in ("run_command", "schedule", "manage_task", "read_file"):
                    continue
                v = _arg_text(tc)
                if name != "read_file":
                    is_ci = bool(CI_POLL_RE.search(v)) and (name != "run_command" or len(v) < 1200)
                    if is_ci or name in ("schedule", "manage_task"):
                        polls += 1
                        if first_poll is None:
                            first_poll = ts
                    if is_ci:
                        ci_polls += 1
                        ci_total += 1
                    if name == "schedule":
                        timers_total += 1
                key = name + ":" + _normalize(v)
                repeats[key] += 1
                repeated = max(repeated, repeats[key])
                words = {w for w in re.findall(r"[a-z_]+", v.lower()) if len(w) > 2}
                if words and name != "read_file":
                    similar = 1
                    for prev_name, prev_words in recent:
                        if prev_name == name or {prev_name, name} <= {"schedule", "run_command"}:
                            union = len(words | prev_words)
                            if union and len(words & prev_words) / union >= 0.5:
                                similar += 1
                    near = max(near, similar)
                recent.append((name, words))
        elif kind == "GENERIC":
            content = str(rec.get("content") or "")
            if "running as a background task" in content:
                waits_background += 1
            if "files changed" in content:
                progress(ts)
    return {
        "tokens": tokens,
        "model_calls": calls,
        "last_progress": last_progress,
        "last_step": last_step,
        "polls_since_progress": polls,
        "background_waits": waits_background,
        "ci_polls_since_progress": ci_polls,
        "first_poll": first_poll,
        "tokens_since_progress": tokens - tokens_at_progress,
        "ci_polls_total": ci_total,
        "timers_total": timers_total,
        "repeated_calls": repeated,
        "similar_calls": near,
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
    if transcript_seen:
        idle = now - float(summary.get("last_progress") or started_at)
        polls = int(summary.get("polls_since_progress") or 0)
        ci = int(summary.get("ci_polls_since_progress") or 0)
        since = int(summary.get("tokens_since_progress") or 0)
        ci_total = int(summary.get("ci_polls_total") or 0)
        timers_total = int(summary.get("timers_total") or 0)
        repeated = int(summary.get("repeated_calls") or 0)
        similar = int(summary.get("similar_calls") or 0)
        first_poll = summary.get("first_poll")
        waited = now - float(first_poll) if first_poll else 0
        rate = since / max(idle / 60.0, 0.25)
        values = {
            "tokens": tokens, "elapsed": elapsed, "idle": idle, "polls": polls, "ci": ci,
            "since": since, "ci_total": ci_total, "timers_total": timers_total,
            "repeated": repeated, "similar": similar, "waited": waited, "rate": rate,
        }
        for rule in stall.get("rules", STALL_RULES):
            if rule.get("tiers") and tier not in rule["tiers"]:
                continue
            if all(values.get(k, 0) >= v for k, v in rule["min"].items()):
                return {
                    "reason": rule["reason"],
                    "detail": (
                        f"{rule['name']}: {polls} polls, {repeated} identical/{similar} similar calls, "
                        f"{since} tokens ({int(rate)}/min) with no file or commit progress for {int(idle)}s"
                    ),
                }
        silent = now - float(summary.get("last_step") or started_at)
        if silent >= float(stall["silence_s"]):
            return {"reason": "stall_silent", "detail": f"no new transcript step for {int(silent)}s"}
    if transcript_seen and tokens > ceil["tokens"]:
        return {"reason": "token_ceiling", "detail": f"tokens {tokens} > {tier} ceiling {int(ceil['tokens'])}"}
    if elapsed > ceil["seconds"]:
        return {"reason": "time_ceiling", "detail": f"elapsed {int(elapsed)}s > {tier} ceiling {int(ceil['seconds'])}s"}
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
