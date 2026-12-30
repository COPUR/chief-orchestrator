"""Status-report integration for Gate B 15m/daily windowed telemetry (PLT-275).

Reads mode strictly from the append-only JSONL ledger and Temporal schedule state (never filename)
and filters counts/reasons to the requested time window.
"""

from __future__ import annotations

from collections import Counter
from datetime import datetime, timedelta, timezone
import json
import pathlib
from typing import Any


def _parse_ts(raw: str) -> datetime | None:
    s = str(raw or "").strip()
    if not s:
        return None
    try:
        dt_val = datetime.fromisoformat(s.replace("Z", "+00:00"))
        return dt_val if dt_val.tzinfo else dt_val.replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def render_gate_b_window_status(
    *,
    ledger_path: str | pathlib.Path,
    schedule_paused: bool = False,
    window_minutes: int = 15,
    now_utc: datetime | None = None,
) -> str:
    """Render windowed Turkish Gate B status line for 15m or daily status reports."""
    p = pathlib.Path(ledger_path)
    records: list[dict[str, Any]] = []
    if p.is_file():
        for line in p.read_text(encoding="utf-8").splitlines():
            if line.strip():
                try:
                    obj = json.loads(line)
                    if isinstance(obj, dict):
                        records.append(obj)
                except json.JSONDecodeError:
                    continue

    mode = "paused" if schedule_paused else "production"
    if not schedule_paused:
        for rec in reversed(records):
            m = str(rec.get("mode") or "").strip().lower()
            if m:
                mode = m
                break

    ref_now = now_utc or datetime.now(timezone.utc)
    cutoff = ref_now - timedelta(minutes=max(1, int(window_minutes)))
    in_window = [
        r for r in records
        if (_parse_ts(str(r.get("timestamp_utc") or "")) or ref_now) >= cutoff
    ]
    counts = Counter(str(r.get("status") or "unknown").lower() for r in in_window)
    reasons = Counter()
    for r in in_window:
        for reason in r.get("reasons") or []:
            reasons[str(reason)] += 1

    label = f"{window_minutes}m" if window_minutes < 1440 else "daily"
    reason_str = ", ".join(f"{k}:{v}" for k, v in reasons.most_common(6)) or "yok"
    return (
        f"Gate B ({label}) mod={mode} | "
        f"birleştirilen:{counts.get('merged', 0)} "
        f"engellenen:{counts.get('blocked', 0)} "
        f"bekletilen:{counts.get('held', 0)} "
        f"hata:{counts.get('error', 0)} | "
        f"nedenler: {reason_str}"
    )
