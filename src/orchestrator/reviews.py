import re
ROLES = ["cicd-devsecops", "business", "data", "application", "technology", "security"]
_HDR = re.compile(r"\[(cicd-devsecops|business|data|application|technology|security)[-\w]*\]\**\s*\**\s*VERDICT:\s*\**\s*(APPROVED?|REQUEST_CHANGES|REJECT(?:ED)?|COMMENT)", re.I)
# The strict, head-pinned verdict line shared with the CI check `architect-approval-on-head`
# (COPUR/fintechbankx-platform-delivery-iac-cicd-templates tools/architect-approval). Valid in reviews AND comments.
_STRICT = re.compile(r"^\[(business-architect|data-architect|application-architect|technology-architect|security-architect|cicd-devsecops)\]"
                     r" VERDICT: (APPROVE|REQUEST_CHANGES|REJECT) head=([0-9a-f]{40})$")


def verdict(body: str):
    m = _HDR.search((body or "")[:400])
    if not m:
        return None, None
    v = m.group(2).upper()
    return m.group(1).lower(), ("APPROVE" if v.startswith("APPROVE") else "REJECT" if v.startswith("REJECT") else v)


def strict_verdict(body: str):
    """(role, verdict, head_sha) for exactly one strict verdict line, else (None, None, None) (none or ambiguous)."""
    found = [m for m in (_STRICT.match(line.strip()) for line in (body or "").splitlines()) if m]
    if len(found) != 1:
        return None, None, None
    m = found[0]
    return m.group(1).replace("-architect", ""), m.group(2), m.group(3)
