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


def _read_jsonl(path: str | pathlib.Path) -> list[dict[str, Any]]:
    p = pathlib.Path(path)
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
    return records


def render_verifier_window_status(
    *,
    ledger_path: str | pathlib.Path,
    window_minutes: int = 15,
    now_utc: datetime | None = None,
) -> str:
    """Render windowed status summary for independent verifier runs (PLT-735)."""
    records = _read_jsonl(ledger_path)
    ref_now = now_utc or datetime.now(timezone.utc)
    cutoff = ref_now - timedelta(minutes=max(1, int(window_minutes)))
    in_window = [
        r for r in records
        if (_parse_ts(str(r.get("timestamp_utc") or "")) or ref_now) >= cutoff
    ]
    verdicts = Counter(str(r.get("verdict") or "UNKNOWN").upper() for r in in_window)
    signed = sum(1 for r in in_window if str(r.get("signature_status") or "") == "signed_hmac_sha256")
    label = f"{window_minutes}m" if window_minutes < 1440 else "daily"
    return (
        f"Verifier ({label}) | "
        f"PASS:{verdicts.get('PASS', 0)} FAIL:{verdicts.get('FAIL', 0)} "
        f"signed:{signed}/{len(in_window)}"
    )


def render_gate_b_window_status(
    *,
    ledger_path: str | pathlib.Path,
    schedule_paused: bool = False,
    window_minutes: int = 15,
    now_utc: datetime | None = None,
    verifier_ledger_path: str | pathlib.Path | None = None,
) -> str:
    """Render windowed Turkish Gate B status line for 15m or daily status reports."""
    records = _read_jsonl(ledger_path)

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
    line = (
        f"Gate B ({label}) mod={mode} | "
        f"birleştirilen:{counts.get('merged', 0)} "
        f"engellenen:{counts.get('blocked', 0)} "
        f"bekletilen:{counts.get('held', 0)} "
        f"hata:{counts.get('error', 0)} | "
        f"nedenler: {reason_str}"
    )
    if verifier_ledger_path is not None:
        v_line = render_verifier_window_status(
            ledger_path=verifier_ledger_path,
            window_minutes=window_minutes,
            now_utc=ref_now,
        )
        return f"{line}\n{v_line}"
    return line
