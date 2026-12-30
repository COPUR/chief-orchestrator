"""Field enrichment and draft-to-issue conversion for the Kaneo -> GitHub Projects sync.

Only values that can be derived from a recorded source are written:
Kaneo card (priority labels, title markers, description markers), the linked
GitHub issue/PR, and the board item that represents the card's parent epic.
Values that cannot be derived stay empty and are listed in the fill report.
"""
import re

BT = chr(96)

def _txt(card):
    return (card.get("title") or "") + "\n" + (card.get("description") or "")

def derive_priority(card):
    """Return 'P0'..'P3' or None, from explicit markers only."""
    labels = card.get("labels") or []
    for l in labels:
        m = re.fullmatch(r"(?:priority:)?(P[0-3])", l.strip())
        if m:
            return m.group(1)
    title = card.get("title") or ""
    m = re.search(r"\[(P[0-3])\]", title)
    if m:
        return m.group(1)
    d = card.get("description") or ""
    for pat in (r"Kaynak önceliği:\*\*\s*(P[0-3])", r"\*\*Priority:\*\*\s*" + BT + r"?(P[0-3])", r"(?m)^\s*Priority:\s*(P[0-3])\b",
                r"Source priority:\*\*\s*(P[0-3])"):
        m = re.search(pat, d)
        if m:
            return m.group(1)
    return None

def priority_option(p, options):
    if not p:
        return None
    for o in options:
        if o == p or o.startswith(p + " ") or o.startswith(p + "-"):
            return o
    return None

XBF_TAG_WORKSTREAM = {
    "ECA": "ECA", "Docs/CI": "Documentation", "Docs": "Documentation", "Runtime": "Runtime",
    "Governance": "Governance", "Quality": "Quality", "Data": "Data", "Integrations": "Integrations",
    "Security": "Security", "Platform": "Platform", "Economy": "Agent Economy",
}

def derive_marker(card, name):
    """Explicit 'Name: value' marker in the card description."""
    d = card.get("description") or ""
    m = re.search(r"(?im)^\s*\**" + re.escape(name) + r"\**:?\**\s*:?\s*([^\n|]+)", d)
    return m.group(1).strip().strip("*").strip() if m else None

def match_option(value, options):
    if not value:
        return None
    v = value.strip().lower()
    for o in options:
        if o.lower() == v:
            return o
    return None

def derive_workstream_xbf(card, options):
    title = card.get("title") or ""
    for tag in re.findall(r"\[([^\]]+)\]", title):
        if tag in XBF_TAG_WORKSTREAM and XBF_TAG_WORKSTREAM[tag] in options:
            return XBF_TAG_WORKSTREAM[tag]
    return match_option(derive_marker(card, "Workstream"), options)

def derive_wave(card, options):
    m = re.search(r"\bWave ([123])\b", _txt(card))
    if not m:
        return None
    for o in options:
        if o.startswith("Wave %s " % m.group(1)) or o == "Wave " + m.group(1):
            return o
    return None

def derive_delivery_stage(card, options):
    st = card.get("status")
    want = {"planned": "Backlog", "to-do": "Backlog", "in-progress": "In Progress", "in-review": "In Review",
            "decision-needed": "Blocked", "blocked": "Blocked", "done": "Done"}.get(st)
    return want if want in options else None

def repo_candidates(card, repo_names, owner="COPUR"):
    """Return (repo or None, linked PRs [(repo, number)], reason)."""
    links = card.get("links") or []
    prs, link_repos = [], set()
    for u in links:
        m = re.search(r"github\.com/[^/]+/([^/#?]+)/(issues|pull)/(\d+)", u or "")
        if m:
            link_repos.add(m.group(1))
            if m.group(2) == "pull":
                prs.append((m.group(1), int(m.group(3))))
    names = set(repo_names) - {owner}
    if len(link_repos & names) == 1:
        return next(iter(link_repos & names)), prs, "linked PR/issue"
    labels = card.get("labels") or []
    lab = set()
    for l in labels:
        m = re.match(r"(?:repo|product):(.+)$", l)
        if m and m.group(1) in names:
            lab.add(m.group(1))
    if not link_repos and len(lab) == 1:
        return next(iter(lab)), prs, "repo label"
    text = _txt(card)
    explicit = set()
    for m in re.finditer(r"(?:Hedef repo|Repository|Target repo|Repo)\s*:\**\s*" + BT + r"?(?:%s/)([\w.\-]+)" % re.escape(owner), text):
        if m.group(1) in names:
            explicit.add(m.group(1))
    if not link_repos and not lab and len(explicit) == 1:
        return next(iter(explicit)), prs, "repository field"
    if len(link_repos) > 1 or len(lab) > 1 or len(explicit) > 1:
        return None, prs, "multiple repos named"
    return None, prs, "no repo recorded"

def find_existing(key, repo, repo_items):
    """Existing issues/PRs in repo whose title or body names the Kaneo key."""
    k = re.escape(key)
    # OPF-18 must not match sub-task ids such as opf-18.9, but a sentence-ending dot is fine.
    pat = re.compile(r"(?<![\w-])" + k + r"(?!\d)(?!\.\d)", re.IGNORECASE)
    return [it for it in repo_items.get(repo, []) if pat.search(it["title"] or "")]  # title only: bodies mention related cards


NATIVE_PRIORITY = {"urgent": "P0", "high": "P1", "medium": "P2", "low": "P3"}

def derive_priority_native(card):
    """Kaneo's own priority field, mapped to the P-scale the boards use
    (urgent->P0, high->P1, medium->P2, low->P3; the mapping matches the imported
    backlog cards, where the Kaneo priority and the recorded source priority agree)."""
    return NATIVE_PRIORITY.get((card.get("priority") or "").strip().lower())

def repo_from_extra(card, repo_names, owner="COPUR"):
    """Repo from the card's 'Pull request' custom field or a single explicit owner/repo mention."""
    names = set(repo_names) - {owner}
    cf = set()
    for v in card.get("custom_pr") or []:
        cf |= set(re.findall(r"github\.com/%s/([\w.\-]+)" % re.escape(owner), v or "")) & names
    if len(cf) == 1:
        return next(iter(cf)), "Pull request custom field"
    text = _txt(card)
    named = set(re.findall(r"(?<![\w/.\-])%s/([\w.\-]+)" % re.escape(owner), text))
    named = {n.rstrip(".") for n in named} & names
    if len(named) == 1:
        return next(iter(named)), "single owner/repo mention"
    if len(named) > 1 or len(cf) > 1:
        return None, "multiple repos named"
    return None, "no repo recorded"

def derive_owner_marker(card):
    """Recorded '**Owner:** <role>' line on the card (agent or squad role), else None."""
    m = re.search(r"(?m)^\s*\*\*Owner:\*\*\s*([^\n|]+)", card.get("description") or "")
    if not m:
        return None
    v = m.group(1).strip().strip("*").strip()
    return v if v and len(v) <= 80 else None

def derive_epic_marker(card):
    """Recorded '**Epic:** <epic>' line on the card, else None."""
    m = re.search(r"(?m)^\s*\*\*Epic:\*\*\s*([^\n|]+)", card.get("description") or "")
    if not m:
        return None
    v = m.group(1).strip().strip("*").strip()
    return v if v and len(v) <= 120 else None

def is_epic_card(card):
    return bool(re.search(r"\bEPIC\b", card.get("title") or "", re.IGNORECASE))
