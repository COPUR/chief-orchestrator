"""DEN sweep helpers (pure)."""
from __future__ import annotations
import re

CARD = re.compile(r"\bDEN-(\d+)\b", re.I)


def card_key(title: str | None, body: str | None):
    for text in (title or "", body or ""):
        m = CARD.search(text)
        if m:
            return f"DEN-{m.group(1)}"
    return None


def select_prs(prs: list, only=None, cap: int = 10) -> list:
    out = [p for p in prs if only is None or p["number"] in set(only)]
    return out[:cap]


def is_report_only(pr: int, report_only) -> bool:
    return pr in set(report_only or [])


def merge_report_only(*lists) -> list:
    return sorted({n for l in lists for n in (l or [])})


def findings_summary(sec_metrics) -> dict:
    """Security findings for the dashboard (the owner, 9 Dec 2026): CRITICAL blocks; HIGH is recorded and shown, never blocks."""
    zs = (sec_metrics or {}).get("zerosec", {})
    fox, sbom, ac = zs.get("foxguard", {}), zs.get("sbom", {}), zs.get("agent_config", {})
    cve = (sec_metrics or {}).get("cve", {})
    details = [{"source": "foxguard", "id": f.get("rule"), "where": f"{f.get('file')}:{f.get('line')}"} for f in fox.get("review", [])
               if f.get("kind", "foxguard") == "foxguard"]
    details += [{"source": "trivy", "id": i, "where": ""} for i in cve.get("new_review", [])]
    return {"critical": (fox.get("new_critical") or 0) + (sbom.get("new_critical") or 0) + (cve.get("new_count") or 0),
            "high": (fox.get("new_high") or 0) + (sbom.get("new_high") or 0) + (ac.get("new_high") or 0) + (cve.get("new_review_count") or 0),
            "blocking_severity": "critical", "details": details[:20]}
