import re
ROLES = ["cicd-devsecops", "business", "data", "application", "technology"]
_HDR = re.compile(r"\[(cicd-devsecops|business|data|application|technology)[-\w]*\]\**\s*\**\s*VERDICT:\s*\**\s*(APPROVED?|REQUEST_CHANGES|REJECT(?:ED)?|COMMENT)", re.I)


def verdict(body: str):
    m = _HDR.search((body or "")[:400])
    if not m:
        return None, None
    v = m.group(2).upper()
    return m.group(1).lower(), ("APPROVE" if v.startswith("APPROVE") else "REJECT" if v.startswith("REJECT") else v)
