"""Renderers for the canonical Report: markdown, HTML (escaped), plain text, e-mail subject, and the design-status text the
Figma sink may post. Renderers only format recorded numbers; a None value prints as "no data" with its reason."""
from __future__ import annotations
import html

TITLES = {"engineering_daily": "Engineering daily", "po_weekly": "Product owner weekly", "stakeholder_weekly": "Stakeholder weekly"}


def fmt(n):
    if not isinstance(n, dict):
        return "no data"
    v = n.get("value")
    if v is None:
        return f"no data ({n.get('reason', 'no record')})"
    if isinstance(v, dict):
        return ", ".join(f"{k}: {x}" for k, x in sorted(v.items())) or "0"
    return str(v)


def subject(rep):
    return f"[chief-orchestrator] {TITLES[rep['audience']]} report, {rep['window']['from'][:10]} to {rep['window']['to'][:10]}"


def _lines(rep):
    out = [f"# {TITLES[rep['audience']]} report", "", f"Window: {rep['window']['from']} to {rep['window']['to']}", "", "## Numbers"]
    for g, grp in rep["numbers"].items():
        for k, n in grp.items():
            out.append(f"- {g}.{k}: {fmt(n)} (source: {n.get('source', '?') if isinstance(n, dict) else '?'})")
    for sec in ("wins", "risks", "asks"):
        out += ["", f"## {sec.capitalize()}"] + ([f"- {x}" for x in rep[sec]] or ["- none recorded"])
    if "dora" in rep:
        out += ["", "## DORA"] + [f"- {k}: {fmt(v)}" + (f" ({v['note']})" if v.get("note") else "") for k, v in rep["dora"].items()]
    return out


def to_markdown(rep):
    return "\n".join(_lines(rep)) + "\n"


def to_text(rep):
    return "\n".join(l.lstrip("# ") for l in _lines(rep)) + "\n"


def to_html(rep):
    body = []
    for l in _lines(rep):
        if l.startswith("## "):
            body.append(f"<h2>{html.escape(l[3:])}</h2>")
        elif l.startswith("# "):
            body.append(f"<h1>{html.escape(l[2:])}</h1>")
        elif l.startswith("- "):
            body.append(f"<li>{html.escape(l[2:])}</li>")
        elif l:
            body.append(f"<p>{html.escape(l)}</p>")
    return "<!doctype html><meta charset=\"utf-8\"><title>" + html.escape(subject(rep)) + "</title>" + "\n".join(body) + "\n"


def design_status_text(rep):
    return f"[chief-orchestrator] design status ({rep['window']['from'][:10]} to {rep['window']['to'][:10]}): design work items: {fmt(rep.get('design_status'))}"
