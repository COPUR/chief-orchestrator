"""Observed-cost calibration for the RED pace keeper.

Every 5-minute quota snapshot recalibrates from observed consumption:

* weekly % per million tokens = cumulative weekly Gemini drop divided by the tokens
  agy recorded over the same span (cache reads included; they dominate consumption);
* expected lifetime tokens of a chief run per routing tier, from finished agy
  conversations (a run keeps spending long after launch, so a launch is charged its
  expected lifetime cost, not a launch fee);
* per-session burn rate (tokens per running hour), which turns the weekly pace target
  into a RED concurrency cap: max(1, floor(target / per-session burn)).

Token usage is read from the local agy conversation stores (read-only). The result is
stored in a local JSON file under the runtime state directory and read by the pace keeper. Nothing here
calls an external service; if calibration is unavailable the keeper keeps its previous
behaviour.
"""

from __future__ import annotations

import json
import math
import os
import pathlib
import sqlite3
import time
from typing import Any, Iterable, Mapping

MODEL_TIER_BY_NAME = {
    "Gemini Carbon (Low)": "T1",
    "Gemini Neon (Medium)": "T2",
    "Gemini Neon (High)": "T3",
    "Gemini Neon (XHigh)": "T4",
}
TIERS = ("T1", "T2", "T3", "T4")
CALIBRATION_LOOKBACK_H = 6.0  # rolling window of snapshots and generations
CALIBRATION_EXTENDED_LOOKBACK_H = 24.0
FINISHED_IDLE_S = 15 * 60  # a conversation with no generation for this long counts as finished
MIN_FINISHED_RUNS_PER_TIER = 2
SESSION_ACTIVE_GAP_S = 120  # gap between generations counted as active session time
MIN_TOKENS_FOR_RATIO = 5_000_000


# ---------------------------------------------------------------- protobuf (minimal)


def _varint(b: bytes, i: int) -> tuple[int, int]:
    r = 0
    s = 0
    while True:
        x = b[i]
        i += 1
        r |= (x & 0x7F) << s
        s += 7
        if x < 0x80:
            return r, i


def pb_fields(b: bytes) -> list[tuple[int, int, Any]]:
    i = 0
    out: list[tuple[int, int, Any]] = []
    n = len(b)
    while i < n:
        k, i = _varint(b, i)
        f, w = k >> 3, k & 7
        if f == 0:
            raise ValueError("field 0")
        if w == 0:
            v, i = _varint(b, i)
            out.append((f, w, v))
        elif w == 2:
            ln, i = _varint(b, i)
            if i + ln > n:
                raise ValueError("truncated")
            out.append((f, w, b[i:i + ln]))
            i += ln
        elif w == 1:
            out.append((f, w, b[i:i + 8]))
            i += 8
        elif w == 5:
            out.append((f, w, b[i:i + 4]))
            i += 4
        else:
            raise ValueError("wire type")
    return out


def _step_generation(md: bytes) -> tuple[int | None, int]:
    """(timestamp, tokens) for a step that records a model generation, else (None, 0)."""
    ts = None
    usage = None
    for f, w, v in pb_fields(md):
        if f == 1 and w == 2:
            for f2, w2, v2 in pb_fields(v):
                if f2 == 1 and w2 == 0:
                    ts = int(v2)
        elif f == 9 and w == 2:
            usage = v
    if usage is None:
        return None, 0
    tok = 0
    for f, w, v in pb_fields(usage):
        if w == 0 and f in (2, 3, 5):  # new input, output, cache read
            tok += int(v)
    return ts, tok


def _gen_model_name(data: bytes) -> str:
    for f, w, v in pb_fields(data):
        if f == 1 and w == 2:
            for f2, w2, v2 in pb_fields(v):
                if f2 == 21 and w2 == 2:
                    return v2.decode("utf-8", errors="replace")
    return ""


def conversations_dir() -> pathlib.Path:
    return pathlib.Path.home() / ".gemini" / "antigravity-cli" / "conversations"


def read_conversation(db: pathlib.Path) -> dict[str, Any] | None:
    """Generations of one conversation: list of (ts, tier, tokens) and its workspace kind."""
    try:
        con = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=2)
        try:
            steps = con.execute("select metadata from steps order by idx").fetchall()
            try:
                gm = con.execute("select data from gen_metadata order by idx").fetchall()
            except sqlite3.Error:
                gm = []
        finally:
            con.close()
    except sqlite3.Error:
        return None
    names = []
    for (data,) in gm:
        try:
            names.append(_gen_model_name(data or b""))
        except Exception:
            names.append("")
    gens: list[tuple[int, str, int]] = []
    k = 0
    for (md,) in steps:
        if not md:
            continue
        try:
            ts, tok = _step_generation(md)
        except Exception:
            continue
        if ts is None:
            continue
        name = names[k] if k < len(names) else ""
        k += 1
        gens.append((int(ts), MODEL_TIER_BY_NAME.get(name, ""), tok))
    return {"gens": gens}


def conversation_kinds(cdir: pathlib.Path) -> dict[str, str]:
    """conversation id -> 'chief' | 'gate_a' | 'other' from the local summaries store."""
    summ = cdir.parent / "conversation_summaries.db"
    kinds: dict[str, str] = {}
    if not summ.exists():
        return kinds
    try:
        con = sqlite3.connect(f"file:{summ}?mode=ro", uri=True, timeout=2)
        try:
            rows = con.execute("select conversation_id, workspace_uris from conversation_summaries").fetchall()
        finally:
            con.close()
    except sqlite3.Error:
        return kinds
    for cid, ws in rows:
        w = str(ws or "")
        if "gate-a" in w:
            kinds[str(cid)] = "gate_a"
        elif "agy-workspaces" in w:
            kinds[str(cid)] = "chief"
        else:
            kinds[str(cid)] = "other"
    return kinds


def load_conversations(cdir: pathlib.Path, *, since: float) -> dict[str, dict[str, Any]]:
    out: dict[str, dict[str, Any]] = {}
    if not cdir.is_dir():
        return out
    kinds = conversation_kinds(cdir)
    for db in cdir.glob("*.db"):
        try:
            mt = db.stat().st_mtime
            wal = db.with_name(db.name + "-wal")
            if wal.exists():
                mt = max(mt, wal.stat().st_mtime)
        except OSError:
            continue
        if mt < since:
            continue
        conv = read_conversation(db)
        if not conv or not conv["gens"]:
            continue
        conv["kind"] = kinds.get(db.stem, "chief")
        out[db.stem] = conv
    return out


# ---------------------------------------------------------------- calibration math


SNAPSHOT_JITTER_PCT = 1.0  # reported remaining quota can fluctuate by one rounding point


def cumulative_drop(series: list[tuple[float, float]]) -> list[tuple[float, float]]:
    """Cumulative consumed percentage.

    A one-point upward fluctuation is rounding noise and cancels the preceding or following
    drop; counting only the drops would report consumption while the host is idle. A larger
    increase is a window reset and is ignored.
    """
    res = []
    c = 0.0
    prev = None
    for ts, rem in series:
        if prev is not None:
            change = prev - rem
            if change > 0 or (change < 0 and -change <= SNAPSHOT_JITTER_PCT):
                c += change
        prev = rem
        res.append((ts, c))
    return res


def _at(cum: list[tuple[float, float]], t: float) -> float | None:
    v = None
    for ts, c in cum:
        if ts <= t:
            v = c
    return v


def weekly_pct_per_million(weekly: list[tuple[float, float]], gens: Iterable[tuple[int, str, int]], *, start: float, end: float) -> dict[str, Any]:
    cum = cumulative_drop(sorted(weekly))
    inside = [(ts, c) for ts, c in cum if start <= ts <= end]
    if len(inside) < 2:
        return {"pct_per_million": None, "drop": 0.0, "tokens": 0}
    t0, c0 = inside[0]
    t1, c1 = inside[-1]
    drop = max(0.0, c1 - c0)
    tokens = sum(tok for ts, _tier, tok in gens if t0 <= ts < t1)
    if tokens < MIN_TOKENS_FOR_RATIO or drop <= 0:
        return {"pct_per_million": None, "drop": drop, "tokens": tokens}
    return {"pct_per_million": drop / (tokens / 1e6), "drop": drop, "tokens": tokens, "span_h": (t1 - t0) / 3600.0}


def _median(xs: list[float]) -> float | None:
    if not xs:
        return None
    s = sorted(xs)
    n = len(s)
    return s[n // 2] if n % 2 else (s[n // 2 - 1] + s[n // 2]) / 2.0


def _mean(xs: list[float]) -> float | None:
    return sum(xs) / len(xs) if xs else None


def lifetime_tokens_by_tier(convs: Mapping[str, Mapping[str, Any]], *, now: float) -> dict[str, Any]:
    per_tier: dict[str, list[float]] = {t: [] for t in TIERS}
    all_runs: list[float] = []
    gate: list[float] = []
    for c, conv in convs.items():
        gens = conv["gens"]
        tot = float(sum(g[2] for g in gens))
        if tot <= 0:
            continue
        if conv.get("kind") == "gate_a":
            gate.append(tot)
            continue
        if conv.get("kind") != "chief":
            continue
        if now - max(g[0] for g in gens) < FINISHED_IDLE_S:
            continue  # still running: its lifetime is not known yet
        by: dict[str, float] = {}
        for _ts, tier, tok in gens:
            if tier:
                by[tier] = by.get(tier, 0.0) + tok
        dom = max(by, key=by.get) if by else ""
        all_runs.append(tot)
        if dom in per_tier:
            per_tier[dom].append(tot)
    # Expected lifetime cost is the mean: long runs dominate total consumption.
    overall = _mean(all_runs)
    out: dict[str, Any] = {}
    for t in TIERS:
        vals = per_tier[t]
        out[t] = _mean(vals) if len(vals) >= MIN_FINISHED_RUNS_PER_TIER else overall
    return {"lifetime_tokens": out, "finished_runs": len(all_runs), "gate_a_tokens": _mean(gate), "gate_a_runs": len(gate)}


def session_burn_tokens_per_hr(convs: Mapping[str, Mapping[str, Any]], *, start: float, end: float) -> float | None:
    """Median tokens per active hour of chief sessions inside the window."""
    rates = []
    for conv in convs.values():
        if conv.get("kind") != "chief":
            continue
        gens = sorted(g for g in conv["gens"] if start <= g[0] <= end)
        if len(gens) < 3:
            continue
        active = 0.0
        for a, b in zip(gens, gens[1:]):
            active += min(b[0] - a[0], SESSION_ACTIVE_GAP_S)
        tok = sum(g[2] for g in gens[1:])
        if active >= 120 and tok > 0:
            rates.append(tok / (active / 3600.0))
    return _median(rates)


def concurrency_cap(*, pace_target: float, pct_per_million: float | None, session_tokens_per_hr: float | None) -> int | None:
    if not pct_per_million or not session_tokens_per_hr or pace_target <= 0:
        return None
    per_session_pct_hr = session_tokens_per_hr / 1e6 * pct_per_million
    if per_session_pct_hr <= 0:
        return None
    return max(1, int(math.floor(pace_target / per_session_pct_hr)))


def compute_calibration(
    *,
    weekly: list[tuple[float, float]],
    convs: Mapping[str, Mapping[str, Any]],
    pace_target: float,
    now: float,
    lookback_h: float = CALIBRATION_LOOKBACK_H,
) -> dict[str, Any]:
    start = now - lookback_h * 3600.0
    gens = [g for conv in convs.values() for g in conv["gens"]]
    ratio = weekly_pct_per_million(weekly, gens, start=start, end=now)
    life = lifetime_tokens_by_tier(convs, now=now)
    burn = session_burn_tokens_per_hr(convs, start=start, end=now)
    ppm = ratio.get("pct_per_million")
    cost: dict[str, float] = {}
    if ppm:
        for t, tok in life["lifetime_tokens"].items():
            if tok:
                cost[t] = round(float(tok) / 1e6 * float(ppm), 6)
        if life.get("gate_a_tokens"):
            cost["GATE_A"] = round(float(life["gate_a_tokens"]) / 1e6 * float(ppm), 6)
    cap = concurrency_cap(pace_target=pace_target, pct_per_million=ppm, session_tokens_per_hr=burn)
    return {
        "weekly_pct_per_million": ppm,
        "weekly_drop": ratio.get("drop"),
        "tokens": ratio.get("tokens"),
        "lifetime_tokens": life["lifetime_tokens"],
        "finished_runs": life["finished_runs"],
        "gate_a_tokens": life.get("gate_a_tokens"),
        "tier_cost_pct": cost,
        "session_tokens_per_hr": burn,
        "session_pct_per_hr": (burn / 1e6 * ppm) if (burn and ppm) else None,
        "concurrency_cap": cap,
        "pace_target": pace_target,
    }


# ---------------------------------------------------------------- rolling per-launch costs

LAUNCH_COST_LOOKBACK_H = 12.0
MIN_LAUNCH_COST_PCT = 0.005   # weekly percentage points
MAX_LAUNCH_COST_PCT = 1.0
COST_SANITY_RATIO = 0.20      # estimated total may exceed observed drop by 20% ...
COST_SANITY_MIN_PCT = 1.0     # ... or one integer quota point, whichever is larger


def load_dispatch_launches(path: pathlib.Path) -> list[dict[str, Any]]:
    """Individual completed launches, including launches that resumed a shared conversation."""
    from datetime import datetime

    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    if not isinstance(raw, dict):
        return []
    out = []
    for v in raw.values():
        if not isinstance(v, Mapping):
            continue
        try:
            dt = datetime.fromisoformat(str(v.get("timestamp_tsi") or "").replace("Z", "+00:00"))
            ts = dt.timestamp()
        except (TypeError, ValueError, OverflowError):
            continue
        result = v.get("result") if isinstance(v.get("result"), Mapping) else {}
        routing = v.get("routing_decision") if isinstance(v.get("routing_decision"), Mapping) else {}
        cid = str(v.get("conversation_id") or result.get("conversation_id") or "")
        if not cid:
            continue
        tier = str(routing.get("tier") or "").upper()
        out.append({"ts": ts, "cid": cid, "tier": tier if tier in TIERS else ""})
    return out


def _dominant_tier(gens: Iterable[tuple[int, str, int]]) -> str:
    by: dict[str, float] = {}
    for _ts, tier, tok in gens:
        if tier in TIERS and tok > 0:
            by[tier] = by.get(tier, 0.0) + float(tok)
    return max(by, key=by.get) if by else ""


def launch_samples(
    convs: Mapping[str, Mapping[str, Any]],
    launches: list[Mapping[str, Any]],
    *,
    start: float,
    end: float,
) -> list[dict[str, Any]]:
    """Tokens of each launch.

    Chief conversations are reused for many launches over several days. Charging the whole
    conversation to its dominant tier counts all of those launches as one. Each recorded
    launch therefore gets only the generations up to the next launch of that conversation,
    or until the conversation goes idle. Conversations without launch records are split into
    sessions on idle gaps.
    """
    import bisect

    by_cid: dict[str, list[Mapping[str, Any]]] = {}
    for l in launches:
        by_cid.setdefault(str(l.get("cid") or ""), []).append(l)
    samples: list[dict[str, Any]] = []
    recorded = any(start <= float(l["ts"]) <= end for l in launches)

    def add(ts: float, tier: str, gens: list[tuple[int, str, int]]) -> None:
        if not (start <= ts <= end):
            return
        within = [g for g in gens if g[0] <= end]
        tok = float(sum(max(0, g[2] or 0) for g in within))
        tier = tier or _dominant_tier(within)
        if tier in TIERS:
            samples.append({"ts": ts, "tier": tier, "tokens": tok})

    for cid, conv in convs.items():
        kind = conv.get("kind", "chief")
        if kind == "gate_a":
            continue
        gens = sorted((g for g in conv.get("gens") or [] if g[0] <= end), key=lambda g: g[0])
        if not gens:
            continue
        rs = sorted(by_cid.get(str(cid), []), key=lambda l: float(l["ts"]))
        if rs:
            times = [g[0] for g in gens]
            for i, l in enumerate(rs):
                t = float(l["ts"])
                if not (start <= t <= end):
                    continue
                next_t = float(rs[i + 1]["ts"]) if i + 1 < len(rs) else math.inf
                lo = bisect.bisect_left(times, t - 5.0 if i == 0 else t)
                seg = []
                last = t
                for j in range(lo, len(gens)):
                    g = gens[j]
                    if g[0] >= next_t:
                        break
                    # A later, still-running launch is not in the completed-launch records yet.
                    if seg and g[0] - last > FINISHED_IDLE_S:
                        break
                    if not seg and g[0] - t > FINISHED_IDLE_S:
                        break
                    seg.append(g)
                    last = g[0]
                add(t, str(l.get("tier") or ""), seg)
        elif not recorded and kind == "chief":
            seg = []
            for g in gens:
                if g[0] < start:
                    continue
                if seg and g[0] - seg[-1][0] > FINISHED_IDLE_S:
                    add(float(seg[0][0]), "", seg)
                    seg = []
                seg.append(g)
            if seg:
                add(float(seg[0][0]), "", seg)
    return sorted(samples, key=lambda x: x["ts"])


def regression_pct_per_million(
    weekly: list[tuple[float, float]],
    gens: Iterable[tuple[int, str, int]],
    *,
    start: float,
    end: float,
) -> dict[str, Any]:
    """Least-squares slope of cumulative quota consumption against cumulative tokens."""
    cum = cumulative_drop(sorted((float(t), float(r)) for t, r in weekly if math.isfinite(float(t)) and math.isfinite(float(r))))
    inside = [(t, c) for t, c in cum if start <= t <= end]
    if len(inside) < 2:
        return {"pct_per_million": None, "drop": 0.0, "tokens": 0}
    t0, c0 = inside[0]
    t1, c1 = inside[-1]
    ordered = sorted((float(t), max(0.0, float(tok or 0))) for t, _tier, tok in gens if t0 <= t < t1)
    points = []
    idx = 0
    total = 0.0
    for t, c in inside:
        while idx < len(ordered) and ordered[idx][0] <= t:
            total += ordered[idx][1]
            idx += 1
        points.append((total / 1e6, c - c0))
    all_tokens = sum(tok for _t, tok in ordered)
    drop = max(0.0, c1 - c0)
    out: dict[str, Any] = {"pct_per_million": None, "drop": drop, "tokens": int(all_tokens), "span_h": (t1 - t0) / 3600.0}
    if all_tokens < MIN_TOKENS_FOR_RATIO or drop <= 0:
        return out
    aggregate = drop / (all_tokens / 1e6)
    n = len(points)
    mx = sum(x for x, _y in points) / n
    my = sum(y for _x, y in points) / n
    den = sum((x - mx) ** 2 for x, _y in points)
    slope = (sum((x - mx) * (y - my) for x, y in points) / den) if den > 0 else aggregate
    # Regression reduces the weight of the two integer endpoints; bound it by the aggregate.
    bounded = min(max(slope, 0.5 * aggregate), 1.5 * aggregate)
    out.update({"pct_per_million": bounded, "aggregate_pct_per_million": aggregate, "regression_pct_per_million": slope})
    return out


def _robust_mean(values: list[float]) -> float | None:
    vals = [float(v) for v in values if v and math.isfinite(float(v)) and v > 0]
    if not vals:
        return None
    med = float(_median(vals) or 0.0)
    # Winsorize outliers on both sides while retaining the mean, which tracks total spend.
    return sum(min(max(v, 0.25 * med), 3.0 * med) for v in vals) / len(vals)


def estimate_launch_costs(
    *,
    weekly: list[tuple[float, float]],
    convs: Mapping[str, Mapping[str, Any]],
    launches: list[Mapping[str, Any]],
    now: float,
    lookback_h: float = LAUNCH_COST_LOOKBACK_H,
) -> dict[str, Any] | None:
    start = now - lookback_h * 3600.0
    gens = [g for conv in convs.values() for g in conv.get("gens") or []]
    ratio = regression_pct_per_million(weekly, gens, start=start, end=now)
    ppm = ratio.get("pct_per_million")
    samples = launch_samples(convs, launches, start=start, end=now)
    if not ppm or not samples:
        return None
    drop = float(ratio["drop"])
    per_tier: dict[str, list[float]] = {t: [] for t in TIERS}
    for s in samples:
        per_tier[s["tier"]].append(float(s["tokens"]))
    overall = _robust_mean([float(s["tokens"]) for s in samples])
    if not overall:
        return None

    wider: list[dict[str, Any]] | None = None
    average = drop / len(samples)
    lower = max(MIN_LAUNCH_COST_PCT, min(MAX_LAUNCH_COST_PCT, 0.15 * average))
    upper = max(lower, min(MAX_LAUNCH_COST_PCT, 3.0 * (drop + COST_SANITY_MIN_PCT) / len(samples)))
    costs: dict[str, float] = {}
    tokens: dict[str, float] = {}
    for t in TIERS:
        vals = [v for v in per_tier[t] if v > 0]
        if len(vals) < MIN_FINISHED_RUNS_PER_TIER and lookback_h < CALIBRATION_EXTENDED_LOOKBACK_H:
            if wider is None:
                wider = launch_samples(convs, launches, start=now - CALIBRATION_EXTENDED_LOOKBACK_H * 3600.0, end=now)
            old = [float(s["tokens"]) for s in wider if s["tier"] == t and s["tokens"] > 0]
            if len(old) >= MIN_FINISHED_RUNS_PER_TIER:
                vals = old
        tok = _robust_mean(vals) or overall
        tokens[t] = tok
        costs[t] = min(max(tok / 1e6 * float(ppm), lower), upper)

    estimated = sum(costs[s["tier"]] for s in samples)
    margin = max(COST_SANITY_MIN_PCT, COST_SANITY_RATIO * drop)
    allowed = drop + margin
    scale = 1.0
    if estimated > allowed and estimated > 0:
        scale = allowed / estimated
        costs = {t: c * scale for t, c in costs.items()}
    # Round down so rounding cannot push the checked sum over the limit.
    costs = {t: math.floor(c * 1e6 + 1e-9) / 1e6 for t, c in costs.items()}

    gate = []
    for conv in convs.values():
        if conv.get("kind") == "gate_a":
            tok = sum(max(0, g[2] or 0) for g in conv.get("gens") or [] if start <= g[0] <= now)
            if tok > 0:
                gate.append(float(tok))
    gate_mean = _robust_mean(gate)
    if gate_mean:
        costs["GATE_A"] = math.floor(min(max(gate_mean / 1e6 * float(ppm), MIN_LAUNCH_COST_PCT), MAX_LAUNCH_COST_PCT) * scale * 1e6) / 1e6

    return {
        "method": "regression",
        "lookback_h": float(lookback_h),
        "source": "dispatch_records" if any(start <= float(l["ts"]) <= now for l in launches) else "conversation_sessions",
        "observed_drop": drop,
        "pct_per_million": float(ppm),
        "aggregate_pct_per_million": ratio.get("aggregate_pct_per_million"),
        "regression_pct_per_million": ratio.get("regression_pct_per_million"),
        "launches": {t: len(per_tier[t]) for t in TIERS},
        "tokens_per_launch": tokens,
        "tier_cost_pct": costs,
        "estimated_sum_before": round(estimated, 6),
        "estimated_sum": round(sum(costs[s["tier"]] for s in samples), 6),
        "allowed_sum": round(allowed, 6),
        "sanity_scale": scale,
    }


def rolling_launch_costs(
    *,
    weekly: list[tuple[float, float]],
    convs: Mapping[str, Mapping[str, Any]],
    launches: list[Mapping[str, Any]],
    now: float,
) -> dict[str, Any] | None:
    first = estimate_launch_costs(weekly=weekly, convs=convs, launches=launches, now=now, lookback_h=LAUNCH_COST_LOOKBACK_H)
    if first and first["observed_drop"] >= 2.0 and sum(first["launches"].values()) >= 3:
        return first
    wider = estimate_launch_costs(weekly=weekly, convs=convs, launches=launches, now=now, lookback_h=CALIBRATION_EXTENDED_LOOKBACK_H)
    if wider and (first is None or wider["observed_drop"] >= first["observed_drop"]):
        return wider
    return first


def _dispatch_path_for(store: Any) -> pathlib.Path | None:
    if not isinstance(store, FileCalibrationStore):
        return None
    # Default calibration file: <root>/var/agent-economics/quota_pace_calibration.json
    return pathlib.Path(store.path).parent.parent / "vm_dispatch" / "idempotency.json"

# ---------------------------------------------------------------- Postgres


def calibration_path() -> pathlib.Path:
    """Calibration file beside the runtime ledger state (var/ is not tracked)."""
    from . import config as _cfg

    return pathlib.Path(_cfg.ROOT) / "var" / "agent-economics" / "quota_pace_calibration.json"


class FileCalibrationStore:
    """Latest calibration in a local JSON file (atomic replace), plus weekly snapshots from Postgres."""

    def __init__(self, path: pathlib.Path | None = None) -> None:
        self.path = path or calibration_path()

    def write(self, data: Mapping[str, Any]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        payload = dict(data)
        payload["written_at"] = time.time()
        tmp = self.path.with_name(self.path.name + ".tmp")
        tmp.write_text(json.dumps(payload), encoding="utf-8")
        os.replace(tmp, self.path)

    def latest(self, *, max_age_minutes: int = 60) -> dict[str, Any] | None:
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        if not isinstance(data, dict):
            return None
        if max_age_minutes > 0 and time.time() - float(data.get("written_at") or 0.0) > max_age_minutes * 60:
            return None
        return data

    def weekly_series(self, *, hours: float) -> list[tuple[float, float]]:
        from .quota_governor import PgQuotaStore

        inner = PgQuotaStore()
        s = inner.schema
        out = inner._psql(
            f"SELECT extract(epoch from ts), remaining_pct FROM {s}.quota_snapshots "
            f"WHERE pool = 'Gemini Models' AND \"window\" = 'weekly' AND ts >= now() - interval '{int(hours * 60)} minutes' ORDER BY ts;"
        )
        res = []
        for line in out.splitlines():
            parts = line.split("\x1f")
            if len(parts) >= 2:
                try:
                    res.append((float(parts[0]), float(parts[1])))
                except ValueError:
                    pass
        return res


_CACHE: dict[str, Any] = {"ts": 0.0, "data": None}


def latest_calibration(*, store: Any = None, ttl_s: float = 60.0) -> dict[str, Any] | None:
    if store is None:
        try:
            from .test_isolation import under_test

            if under_test():
                return None  # tests opt in explicitly by passing a store
        except Exception:
            pass
    now = time.monotonic()
    if store is None and _CACHE["data"] is not None and now - float(_CACHE["ts"]) < ttl_s:
        return dict(_CACHE["data"])
    try:
        target = store or FileCalibrationStore()
        data = target.latest()
        if data is None and isinstance(target, FileCalibrationStore):
            # The default costs are tiny compared with a whole run, and losing calibration
            # also removes the concurrency cap. Retain the last valid calibration instead.
            previous = target.latest(max_age_minutes=0)
            if previous and previous.get("weekly_pct_per_million") and previous.get("tier_cost_pct"):
                data = dict(previous)
                data["retained"] = True
    except Exception:
        data = None
    if store is None:
        _CACHE["ts"] = now
        _CACHE["data"] = dict(data) if data else None
    return data


def recalibrate(*, pace_target: float, store: Any = None, now: float | None = None, cdir: pathlib.Path | None = None) -> dict[str, Any]:
    """Recompute calibration from snapshots and local agy token usage, and persist it."""
    now = float(now or time.time())
    st = store or FileCalibrationStore()
    weekly = st.weekly_series(hours=CALIBRATION_LOOKBACK_H)
    convs = load_conversations(cdir or conversations_dir(), since=now - 24 * 3600.0)
    data = compute_calibration(weekly=weekly, convs=convs, pace_target=pace_target, now=now)
    data["conversations"] = len(convs)
    wide: list[tuple[float, float]] | None = None
    if not data.get("weekly_pct_per_million"):
        # A quiet six-hour window may show no whole-point drop. Use a wider window before
        # falling back to the previous calibration.
        wide = st.weekly_series(hours=CALIBRATION_EXTENDED_LOOKBACK_H)
        for hours in (12.0, CALIBRATION_EXTENDED_LOOKBACK_H):
            candidate = compute_calibration(
                weekly=wide, convs=convs, pace_target=pace_target, now=now, lookback_h=hours
            )
            if candidate.get("weekly_pct_per_million"):
                candidate["conversations"] = len(convs)
                candidate["lookback_h"] = hours
                data = candidate
                break

    previous = None
    try:
        previous = st.latest(max_age_minutes=0) if isinstance(st, FileCalibrationStore) else st.latest()
    except Exception:
        previous = None

    rolling = None
    try:
        if wide is None:
            wide = st.weekly_series(hours=CALIBRATION_EXTENDED_LOOKBACK_H)
        path = _dispatch_path_for(st)
        launches = load_dispatch_launches(path) if path is not None else []
        rolling = rolling_launch_costs(weekly=wide, convs=convs, launches=launches, now=now)
    except Exception as exc:
        import logging

        logging.getLogger(__name__).warning("rolling launch cost estimation skipped: %s", type(exc).__name__)

    # The session-based concurrency cap above keeps its original calculation.
    if rolling:
        if not data.get("weekly_pct_per_million"):
            if previous and previous.get("weekly_pct_per_million") and previous.get("tier_cost_pct"):
                data = dict(previous)
                data.pop("written_at", None)
                data.pop("retained", None)
            else:
                data["weekly_pct_per_million"] = rolling["pct_per_million"]
        costs = dict(data.get("tier_cost_pct") or {})
        costs.update(rolling["tier_cost_pct"])
        data["tier_cost_pct"] = costs
        data["launch_cost_estimation"] = rolling
    elif previous and previous.get("launch_cost_estimation") and previous.get("tier_cost_pct"):
        # Do not overwrite a corrected estimate with the legacy conversation-wide one.
        costs = dict(data.get("tier_cost_pct") or {})
        costs.update(previous["tier_cost_pct"])
        data["tier_cost_pct"] = costs
        data["launch_cost_estimation"] = dict(previous["launch_cost_estimation"])
        data["launch_cost_estimation"]["retained"] = True

    if data.get("weekly_pct_per_million"):
        st.write(data)
        data["stored"] = True
    else:
        data["stored"] = False
    return data
