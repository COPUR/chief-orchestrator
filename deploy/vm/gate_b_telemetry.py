"""Deploy-side Gate B Telegram 15m/daily telemetry (PLT-275).

Determines active mode strictly from the append-only JSONL decision log and Temporal schedule
state (never from filenames), and renders Turkish counts and blocking reasons.
"""

from __future__ import annotations

from collections import Counter
import json
import pathlib
from typing import Any


def read_gate_b_ledger(ledger_path: str | pathlib.Path) -> list[dict[str, Any]]:
    p = pathlib.Path(ledger_path)
    if not p.is_file():
        return []
    out: list[dict[str, Any]] = []
    for line in p.read_text(encoding="utf-8").splitlines():
        if line.strip():
            try:
                obj = json.loads(line)
                if isinstance(obj, dict):
                    out.append(obj)
            except json.JSONDecodeError:
                continue
    return out


def detect_gate_b_mode(*, records: list[dict[str, Any]], schedule_paused: bool) -> str:
    """Derive mode from schedule state and JSONL records only (never filename)."""
    if schedule_paused:
        return "paused"
    for rec in reversed(records):
        m = str(rec.get("mode") or "").strip().lower()
        if m:
            return m
    return "production"


def render_gate_b_telegram_summary(
    *,
    ledger_path: str | pathlib.Path,
    schedule_paused: bool = False,
    window_label: str = "15m",
) -> str:
    """Render concise Turkish Gate B summary (mode, counts, and top reasons) for 15m/daily Telegram."""
    records = read_gate_b_ledger(ledger_path)
    mode = detect_gate_b_mode(records=records, schedule_paused=schedule_paused)
    counts = Counter(str(r.get("status") or "unknown").lower() for r in records)
    reasons = Counter()
    for r in records:
        for reason in r.get("reasons") or []:
            reasons[str(reason)] += 1

    reason_str = ", ".join(f"{k}:{v}" for k, v in reasons.most_common(6)) or "yok"
    return (
        f"Gate B ({window_label}) mod={mode} | "
        f"birleştirilen:{counts.get('merged', 0)} "
        f"engellenen:{counts.get('blocked', 0)} "
        f"bekletilen:{counts.get('held', 0)} "
        f"hata:{counts.get('error', 0)} | "
        f"nedenler: {reason_str}"
    )
