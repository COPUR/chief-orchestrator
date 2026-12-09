"""Redaction for everything that reaches the audit store or logs. Extends orchestrator.mask with JWTs and
other token shapes, and masks values under secret-looking keys."""
import re
from orchestrator.mask import mask

M = "***MASKED***"
_EXTRA = [
    re.compile(r"eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}"),   # JWT / JWS
    re.compile(r"xox[abposr]-[A-Za-z0-9-]{10,}"),                                 # Slack
    re.compile(r"glpat-[A-Za-z0-9_-]{20,}"),                                      # GitLab
    re.compile(r"sk-[A-Za-z0-9_-]{20,}"),                                         # vendor API keys
]
SECRET_KEYS = re.compile(r"(?i)(secret|token|password|passwd|authorization|assertion|private|credential_value|api[_-]?key|cookie|representation)")


def redact(text) -> str:
    s = mask(text if isinstance(text, str) else str(text))
    for p in _EXTRA:
        s = p.sub(M, s)
    return s


def redact_obj(o, key=None):
    if key is not None and SECRET_KEYS.search(str(key)):
        return M
    if isinstance(o, dict):
        return {str(k): redact_obj(v, k) for k, v in o.items()}
    if isinstance(o, (list, tuple)):
        return [redact_obj(v) for v in o]
    if o is None or isinstance(o, bool) or isinstance(o, int):
        return o
    if isinstance(o, float):
        return str(o)
    return redact(o)
