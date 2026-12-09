import re
_PATTERNS = [
    re.compile(r"github_pat_[A-Za-z0-9_]{20,}"),
    re.compile(r"gh[pousr]_[A-Za-z0-9]{20,}"),
    re.compile(r"(?i)(bearer\s+)[A-Za-z0-9._\-]{12,}"),
    re.compile(r"(?i)((?:password|passwd|pwd|secret|token|api[_-]?key)\s*[=:]\s*)\S+"),
    re.compile(r"AKIA[0-9A-Z]{16}"),
    re.compile(r"cio_[A-Za-z0-9_-]{20,}"),            # intake MCP agent tokens
    re.compile(r"cgw_[A-Za-z0-9_-]{20,}"),            # chief gateway tokens
    re.compile(r"ATATT[A-Za-z0-9_=-]{20,}"),           # Atlassian API tokens
    re.compile(r"figd_[A-Za-z0-9_-]{20,}"),            # Figma personal access tokens
    re.compile(r"(?i)(basic\s+)[A-Za-z0-9+/=]{12,}"),
    re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z ]*PRIVATE KEY-----"),
]


def mask(text: str) -> str:
    if not isinstance(text, str):
        text = str(text)
    for p in _PATTERNS:
        text = p.sub(lambda m: (m.group(1) if m.lastindex else "") + "***MASKED***", text)
    return text
