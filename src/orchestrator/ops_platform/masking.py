"""Config-driven text anonymizer for ops_platform (RULE-SEC-01).

Zero personal names, location names, user names, or host names are hardcoded here.
"""
from __future__ import annotations

import re
from typing import Any

_SECRET_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"\bgh[pousr]_[A-Za-z0-9_]{10,}\b"),
    re.compile(r"\bgithub_pat_[A-Za-z0-9_]{10,}\b"),
    re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._~+/=-]{8,}\b"),
    re.compile(r"\b\d{6,}:[A-Za-z0-9_-]{30,}\b"),
    re.compile(r"(?i)\b(password|passwd|secret|token|api_key)\s*[:=]\s*[^\s,;\"']+"),
)

_PATH_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"(?<!\w)(?:~/(?:[A-Za-z0-9._-]+/)*[A-Za-z0-9._-]+)"),
    re.compile(r"(?<!\w)(?:/(?:Users|home|etc|opt|var|tmp|root|srv|run)/[A-Za-z0-9._/-]+)"),
)


def _replace_terms(text: str, terms: list[str], replacement: str) -> str:
    out = text
    for term in sorted((str(t).strip() for t in (terms or []) if str(t).strip()), key=len, reverse=True):
        out = re.sub(re.escape(term), replacement, out, flags=re.I)
    return out


def anonymize_text(text: str | None, masking_cfg: dict[str, Any] | None = None) -> str | None:
    """Redact secrets, filesystem paths, and configured masking terms."""
    if text is None:
        return None
    out = str(text)
    for rx in _SECRET_PATTERNS:
        out = rx.sub("[REDACTED]", out)
    for rx in _PATH_PATTERNS:
        out = rx.sub("[path]", out)
    mc = masking_cfg or {}
    out = _replace_terms(out, list(mc.get("owner_aliases") or []), "owner")
    out = _replace_terms(out, list(mc.get("names") or []), "[owner-name]")
    out = _replace_terms(out, list(mc.get("locations") or []), "[location]")
    out = _replace_terms(out, list(mc.get("hosts") or []), "[host]")
    return out
