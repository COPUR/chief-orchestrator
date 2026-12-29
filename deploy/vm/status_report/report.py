"""Truthful status report renderer sourced from Temporal visibility/memo + Postgres ledger (PLT-276).

Reads Gate B merge mode strictly from config (never filename).
Evaluates Sorunlar deterministically (idle>30m, 0 merges 6h, stale in-progress>24h, failing WF)
and NEVER reports 'Sorunlar: yok' when any problem trigger is tripped.
"""

from __future__ import annotations

import re
from typing import Any, Mapping

_REDACT_RE = (
    re.compile(r"(?:/[A-Za-z0-9_.-]+){2,}"),
    re.compile(r"~/[^\s'\",;:]+"),
    re.compile(r"\b(?:ali|[c\u00e7]opur)\b", re.I),
    re.compile(r"\b(?:istanbul|ankara|dubai|t[u\u00fc]rkiye|turkey)\b", re.I),
)


def _sanitize(text: str) -> str:
    out = str(text or "")
    for pat in _REDACT_RE:
        out = pat.sub("[REDACTED]", out)
    return out


def evaluate_sorunlar(snapshot: Mapping[str, Any]) -> list[str]:
    """Evaluate all mandatory Sorunlar triggers deterministically."""
    problems: list[str] = []
    families = list(snapshot.get("families") or [])
    idle_over_30 = [
        f"{f.get('family')}({int(f.get('idle_minutes') or 0)}dk)"
        for f in families
        if int(f.get("idle_minutes") or 0) > 30
    ]
    if idle_over_30:
        problems.append(f"boşta>30dk: {', '.join(idle_over_30)}")
    if int(snapshot.get("merges_6h") or 0) == 0:
        problems.append("6s birleştirme yok")
    stale_24 = int(snapshot.get("stale_in_progress_24h") or 0)
    if stale_24 > 0:
        problems.append(f"24s+ takılı in-progress: {stale_24}")
    failing_wf = int(snapshot.get("failing_workflows") or 0)
    if failing_wf > 0:
        problems.append(f"başarısız workflow: {failing_wf}")
    return problems


def render_truthful_status_report(snapshot: Mapping[str, Any]) -> str:
    """Render anonymized Turkish status report from Temporal visibility/memo + ledger snapshot."""
    mode = str(snapshot.get("config_merge_mode") or "production").strip().lower()
    families = list(snapshot.get("families") or [])
    problems = evaluate_sorunlar(snapshot)

    lines = [f"Durum Raporu | Gate B mod={mode}"]
    for f in families:
        fam = str(f.get("family") or "?")
        model = str(f.get("model") or "unset")
        effort = str(f.get("effort") or "unset")
        thinking = str(f.get("thinking") or "unset")
        tier = str(f.get("tier") or "unset")
        prs_open = int(f.get("prs_open") or 0)
        prs_merged = int(f.get("prs_merged") or 0)
        done = int(f.get("done") or 0)
        idle_s = f"boşta:{int(f.get('idle_minutes') or 0)}dk" if f.get("idle") else f"aktif({int(f.get('idle_minutes') or 0)}dk)"
        debt_n = int(f.get("debt_count") or 0)
        debt_age = int(f.get("debt_max_age_h") or 0)
        ga_f = int(f.get("gate_a_fails") or 0)
        gb_f = int(f.get("gate_b_fails") or 0)
        lines.append(
            f"- {fam}: {model} | effort={effort} | think={thinking} | tier={tier} | "
            f"PR(açık:{prs_open},birleşen:{prs_merged}) | done:{done} | {idle_s} | "
            f"borç:{debt_n}({debt_age}s) | GateA_hata:{ga_f} GateB_hata:{gb_f}"
        )

    sorun_line = "Sorunlar: yok" if not problems else f"Sorunlar: {'; '.join(problems)}"
    lines.append(sorun_line)
    return _sanitize("\n".join(lines))
