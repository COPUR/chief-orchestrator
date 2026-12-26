"""Repo Turkish 15-minute status report with Gate A process visibility and persisted/fallback error counts.

Trace: UC-PLT-129 / PLT-FS-80 / PLT-F179 (PLT-246, epic PLT-204).
Sibling module (reconciled with PLT-178 once merged). Zero model calls, zero hard-coded paths/hosts/ports/ids.
"""

from __future__ import annotations

import argparse
from collections import Counter
from datetime import datetime, timezone
import json
import pathlib
import re
from typing import Any, Iterable, Mapping

MAX_REPORT_CHARS = 1200

GATE_A_CLASS_LABELS: dict[str, str] = {
    "non-retryable data error": "kalıcı veri hatası",
    "config error": "yapılandırma hatası",
    "transient error": "geçici hata",
    "external dependency error": "dış bağımlılık hatası",
    "superseded": "eski taslak karantinaya alındı",
    "needs_refinement": "taslak düzeltme bekliyor",
    "late_completion": "zaman aşımı sonrası geç tamamlanma",
}

_SECRET_RE = re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9_]{8,}|AKIA[0-9A-Z]{16}|sk-[A-Za-z0-9]{16,})\b")
_PATH_RE = re.compile(r"(?:/[A-Za-z0-9_.-]+){2,}")
_HOST_PORT_RE = re.compile(r"\b(?:\d{1,3}(?:\.\d{1,3}){3}|[a-zA-Z0-9.-]+\.[a-zA-Z]{2,}):\d{2,5}\b")
_PROJ_ID_RE = re.compile(r"\bproj-[A-Za-z0-9_-]+\b", re.I)
_CARD_DISPATCH_RE = re.compile(r"--card\s+([A-Z]+-\d+).*?--family\s+([A-Za-z0-9_-]+)")


def sanitize_report_text(text: str, *, max_chars: int = MAX_REPORT_CHARS) -> str:
    """Mask secrets, paths, hosts/ports, and project IDs, and enforce the 1200-char cap."""
    out = _SECRET_RE.sub("[MASKED_SECRET]", text)
    out = _HOST_PORT_RE.sub("[MASKED_ENDPOINT]", out)
    out = _PROJ_ID_RE.sub("[MASKED_ID]", out)
    out = _PATH_RE.sub("[MASKED_PATH]", out)
    if len(out) > max_chars:
        out = out[: max_chars - 3].rstrip() + "..."
    return out


def _is_descendant(pid: int, ancestors: set[int], ppid_map: dict[int, int]) -> bool:
    cur = ppid_map.get(pid)
    seen: set[int] = set()
    while cur is not None and cur not in seen:
        if cur in ancestors:
            return True
        seen.add(cur)
        cur = ppid_map.get(cur)
    return False


def _render_active_work(
    processes: Iterable[Mapping[str, Any]],
    provider_executables: Iterable[str],
) -> list[str]:
    procs = list(processes)
    ppid_map = {int(p["pid"]): int(p["ppid"]) for p in procs if "pid" in p and "ppid" in p}
    gate_a_pids = {
        int(p["pid"])
        for p in procs
        if "gate_a_worker" in str(p.get("cmd") or "") and "pid" in p
    }
    execs = [e.strip() for e in provider_executables if e and e.strip()]

    items: list[str] = []
    for p in procs:
        cmd = str(p.get("cmd") or "")
        mins = int(p.get("elapsed_min", 0))
        pid = int(p.get("pid", 0))
        m_card = _CARD_DISPATCH_RE.search(cmd)
        if m_card:
            items.append(f"{m_card.group(1)} ({m_card.group(2)}), {mins} dk")
            continue
        if pid and gate_a_pids and _is_descendant(pid, gate_a_pids, ppid_map):
            if any(exe in cmd for exe in execs):
                items.append(f"Gate A kontrolü, {mins} dk")
                continue
    return items


def _read_gate_a_jsonl_counts(
    records_path: pathlib.Path,
    last_report_at: str | None,
) -> Counter[str]:
    counts: Counter[str] = Counter()
    cutoff = datetime.fromisoformat(last_report_at.replace("Z", "+00:00")) if last_report_at else None
    for line in records_path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            row = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(row, dict):
            continue
        status = str(row.get("status") or "").strip().lower()
        if not status or status == "approved":
            continue
        if cutoff is not None and row.get("ts"):
            try:
                ts = datetime.fromisoformat(str(row["ts"]).replace("Z", "+00:00"))
                if ts < cutoff:
                    continue
            except ValueError:
                pass
        label = GATE_A_CLASS_LABELS.get(status, "geçici hata")
        counts[label] += 1
    return counts


def _classify_journal_line(line: str) -> str:
    low = line.lower()
    if "not found" in low or "missing" in low:
        return "kalıcı veri hatası"
    if "completing activity as failed" in low or "traceback" in low:
        return "aktivite hatası"
    return "servis uyarısı"


def _render_issues(
    journal_lines: Iterable[str],
    unhealthy_containers: Iterable[str],
    gate_a_records_path: pathlib.Path | None,
    last_report_at: str | None,
) -> list[str]:
    issues: list[str] = []
    persisted_used = False

    if gate_a_records_path is not None and gate_a_records_path.is_file():
        counts = _read_gate_a_jsonl_counts(gate_a_records_path, last_report_at)
        if counts:
            persisted_used = True
            for label, cnt in counts.items():
                issues.append(f"{label} ({cnt})")

    if not persisted_used:
        j_counts: Counter[str] = Counter()
        for line in journal_lines:
            if line and line.strip():
                j_counts[_classify_journal_line(line)] += 1
        for label, cnt in j_counts.items():
            issues.append(f"{label} ({cnt})")

    for container in unhealthy_containers:
        if container and container.strip():
            issues.append(f"sağlıksız konteyner: {container.strip()}")
    return issues


def build_turkish_status_report(
    *,
    services_ok: bool = True,
    dispatched_summary: str = "yok",
    processes: Iterable[Mapping[str, Any]] = (),
    provider_executables: Iterable[str] = (),
    merge_decisions: Iterable[str] = (),
    kaneo_plt_summary: str = "güncel",
    journal_lines: Iterable[str] = (),
    unhealthy_containers: Iterable[str] = (),
    gate_a_records_path: str | pathlib.Path | None = None,
    last_report_at: str | None = None,
) -> str:
    """Build the sanitized 1200-char Turkish 15-minute status report (zero model calls)."""
    active = _render_active_work(processes, provider_executables)
    rec_path = pathlib.Path(gate_a_records_path) if gate_a_records_path is not None else None
    issues = _render_issues(journal_lines, unhealthy_containers, rec_path, last_report_at)

    lines = [
        f"Servisler: {'sağlıklı' if services_ok else 'uyarı'}.",
        f"Şeflere giden işler: {dispatched_summary}.",
        f"Şu an çalışan: {', '.join(active) if active else 'yok'}.",
        "Merge kararları: deneme modunda (dry-run)",
    ]
    for m in merge_decisions:
        lines.append(f"- {m}")
    lines.append(f"Kaneo PLT kartları: {kaneo_plt_summary}.")
    if issues:
        lines.append("Sorunlar: " + "; ".join(issues) + ".")
    else:
        lines.append("Sorunlar: yok.")

    return sanitize_report_text("\n".join(lines), max_chars=MAX_REPORT_CHARS)


def run_cli(
    argv: list[str],
    *,
    state_path: str | pathlib.Path | None = None,
    **report_kwargs: Any,
) -> str:
    """Deterministic CLI entry point supporting --dry-run and --force."""
    parser = argparse.ArgumentParser(prog="status-report", add_help=False)
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--force", action="store_true")
    args, _ = parser.parse_known_args(argv)

    text = build_turkish_status_report(**report_kwargs)
    if not args.dry_run and state_path is not None:
        p = pathlib.Path(state_path)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(
            json.dumps({"last_report_at": datetime.now(timezone.utc).isoformat(timespec="seconds")}, indent=2) + "\n",
            encoding="utf-8",
        )
    return text
