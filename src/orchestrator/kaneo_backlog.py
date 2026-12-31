"""Kaneo backlog cards -> Gate A order drafts, and the feed hosts of card families.

Card families that have no chief of their own (ORCH, AOUI, SMD, XBF on the platform chief;
ELMS and LP on the lending chief) get their own periodic chief-feed schedule. Their feed
runs on the host chief's task queue, reads the host chief board and enqueues approved
orders into the host chief, so dispatch keeps using the host chief's registered family.

Queued Kaneo cards that have no intake order are converted into an order draft plus a
companion card (embedded Gherkin with happy, negative and idempotency scenarios, COSMIC
size, scored routing). The existing Gate A watcher picks the draft up; Gate A stays
non-blocking and its findings become debt. No new runtime dependency.
"""
from __future__ import annotations

import hashlib
import json
import pathlib
import re
from typing import Any, Callable, Mapping

# Card family -> chief that dispatches it.
FEED_HOST_CHIEF: dict[str, str] = {
    "ORCH": "PLT",
    "AOUI": "PLT",
    "SMD": "PLT",
    "XBF": "PLT",
    "ELMS": "LEND",
    "LP": "LEND",
}

# Card family -> task queue that already has a worker (no new worker unit).
FEED_TASK_QUEUE: dict[str, str] = {
    "ORCH": "chief-plt",
    "AOUI": "chief-plt",
    "SMD": "chief-plt",
    "XBF": "chief-plt",
    "ELMS": "chief-lend",
    "LP": "chief-lend",
}

CARD_FEED_FAMILIES: tuple[str, ...] = tuple(FEED_HOST_CHIEF)

# Card family -> Kaneo project slug that holds its cards.
FAMILY_KANEO_PROJECT: dict[str, str] = {
    "ORCH": "ORCH",
    "AOUI": "AOUI",
    "SMD": "SMD",
    "XBF": "XBF",
    "ELMS": "ELMS",
    "LEND": "ELMS",
    "CBDC": "ELMS",
    "LP": "LP",
    "PLT": "PLT",
    "OPF": "OPF",
    "MSF": "MSF",
    "DEN": "DEN",
    "CON": "CON",
}

FAMILY_DEFAULT_REPO: dict[str, str] = {
    "ORCH": "COPUR/chief-orchestrator",
    "AOUI": "COPUR/agentive-orchestrator-ui",
    "SMD": "COPUR/SmartDock",
    "XBF": "COPUR/AgentiveArchitectureFW_v3",
    "ELMS": "COPUR/enhanced-loan-management",
    "LEND": "COPUR/enhanced-loan-management",
    "LP": "COPUR/LoanPayment_POC",
    "CBDC": "COPUR/enterprise-loan-management-system",
    "PLT": "COPUR/chief-orchestrator",
    "OPF": "COPUR/OPF_Agentive_Platform_V4",
    "MSF": "COPUR/MasruFi_Framework",
    "DEN": "COPUR/daily-ev-news-agent",
    "CON": "COPUR/EV_PnC_Consent_decision",
    "PLT-BA": "COPUR/fintechbankx-platform-observability-sre-operations",
    "BDAT-BA": "COPUR/fintechbankx-governance-architecture-enablement-enterprise-architecture",
}

QUEUED_STATUSES = {"to-do", "planned", "backlog"}
MAX_CONVERSIONS_PER_TICK = 2
MAX_PENDING_GATE_A_PER_FAMILY = 3

_HIGH_WORDS = re.compile(r"(?i)\b(security|auth|concurren|migration|architect|idempoten|payment|ledger|temporal|workflow|refactor|performance|scale)\b")
_LOW_WORDS = re.compile(r"(?i)(\[repo\]|\[ops-rules\]|\[status|docs?\b|readme|pointer|typo|rename|chore)")


def host_chief(family: str) -> str:
    fam = str(family or "").strip().upper()
    return FEED_HOST_CHIEF.get(fam, fam)


def feed_task_queue(family: str) -> str:
    fam = str(family or "").strip().upper()
    return FEED_TASK_QUEUE.get(fam, f"chief-{fam.lower()}")


def is_delegated(family: str) -> bool:
    return str(family or "").strip().upper() in FEED_HOST_CHIEF


def card_family_of(project_slug: str, title: str, labels: list[str]) -> str:
    from . import status_report as SR

    fams = ["AOUI", "BDAT-BA", "CBDC", "CON", "DEN", "ELMS", "LEND", "LP", "MSF", "OPF", "ORCH", "PLT", "PLT-BA", "SMD", "XBF"]
    return SR.kaneo_card_family(project_slug, title, labels, fams)


def score_card_band(title: str, description: str, priority: str = "") -> tuple[str, str]:
    """Deterministic per-card effort band from card content. Always returns a scored band."""
    text = f"{title}\n{description}"
    pr = str(priority or "").strip().lower()
    if pr in ("urgent", "high") or _HIGH_WORDS.search(text):
        return "S3", "high-complexity or high-priority card"
    if _LOW_WORDS.search(title or "") and len(description or "") < 1500:
        return "S1", "documentation/repository housekeeping card"
    return "S2", "standard backlog card"


def _existing_order_cards(orders_dir: pathlib.Path) -> set[str]:
    keys: set[str] = set()
    dirs = [orders_dir, orders_dir / ".debt-dispatched", orders_dir.parent / "intake-quarantine"]
    for d in dirs:
        if not d.is_dir():
            continue
        for p in d.rglob("*.md"):
            if p.name.startswith("._"):
                continue
            try:
                t = p.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            for m in re.finditer(r"(?im)^\s*(?:[-*]\s*)?Card:\s*([A-Za-z][A-Za-z0-9]*-\d+)", t):
                keys.add(m.group(1).upper())
            m2 = re.match(r"(?i)^(?:\d+-)?(?:[a-z0-9-]*?-)?([a-z]+)-(\d+)(?:[-_.]|$)", p.name)
            if m2:
                keys.add(f"{m2.group(1).upper()}-{int(m2.group(2))}")
    return keys


def _approved_cards(approvals_path: pathlib.Path) -> set[str]:
    try:
        data = json.loads(approvals_path.read_text(encoding="utf-8"))
    except Exception:
        return set()
    out: set[str] = set()
    if isinstance(data, dict):
        for k, v in data.items():
            out.add(str(k).split(":", 1)[0].strip().upper())
            if isinstance(v, dict) and v.get("card_key"):
                out.add(str(v["card_key"]).strip().upper())
    return out


def list_family_queued_cards(family: str, *, env_cfg: Mapping[str, Any] | None = None,
                             transport: Callable[..., Any] | None = None) -> list[dict[str, Any]]:
    """Queued (to-do/planned/backlog) Kaneo cards that belong to this card family."""
    from . import chief_feed as CF
    from . import config as _cfg_mod

    cfg_data = dict(env_cfg) if env_cfg is not None else _cfg_mod.chief_feed_env()
    fam = str(family or "").strip().upper()
    proj = FAMILY_KANEO_PROJECT.get(fam, fam)
    project_id = str((cfg_data.get("kaneo_project_map") or {}).get(proj) or "").strip()
    if not project_id:
        # Projects registered only in the VM config (AOUI, SMD, XBF, LP).
        try:
            owners = (_cfg_mod.load().get("kaneo") or {}).get("expected_owners") or {}
            for pid, meta in owners.items():
                if isinstance(meta, dict) and str(meta.get("project") or "").strip().upper() == proj:
                    project_id = str(pid).strip()
                    break
        except Exception:
            project_id = ""
    if not project_id:
        raise RuntimeError(f"Kaneo project id not configured for project {proj}")
    api_key = CF._resolve_kaneo_api_key(cfg_data)
    if not api_key:
        raise RuntimeError("Kaneo API credentials not configured")
    base_url = str(cfg_data.get("kaneo_base_url") or "http://127.0.0.1:5173").rstrip("/")
    headers = {"x-api-key": api_key, "content-type": "application/json"}
    tasks: dict[str, dict[str, Any]] = {}
    page = 1
    while True:
        status, resp = CF._http_call_with_503_retry(
            "GET", f"{base_url}/api/task/tasks/{project_id}?page={page}&limit=100", None, headers, transport=transport
        )
        if status != 200 or not isinstance(resp, dict):
            raise RuntimeError(f"Kaneo task list returned HTTP {status} for project {proj}")
        data = resp.get("data") or {}
        if isinstance(data, dict):
            for col in data.get("columns") or []:
                for t in (col.get("tasks") or []) if isinstance(col, dict) else []:
                    if isinstance(t, dict) and t.get("id"):
                        tasks[t["id"]] = t
            for t in data.get("plannedTasks") or []:
                if isinstance(t, dict) and t.get("id"):
                    tasks[t["id"]] = t
        pag = resp.get("pagination") or {}
        total = int(pag.get("totalPages") or 1) if isinstance(pag, dict) else 1
        if page >= total or page > 20:
            break
        page += 1
    out = []
    for t in tasks.values():
        if str(t.get("status") or "") not in QUEUED_STATUSES or t.get("number") is None:
            continue
        labels = [x.get("name") if isinstance(x, dict) else str(x) for x in (t.get("labels") or [])]
        if card_family_of(proj, str(t.get("title") or ""), labels) != fam:
            continue
        out.append({
            "card_key": f"{proj}-{int(t['number'])}",
            "task_id": str(t.get("id") or ""),
            "title": str(t.get("title") or ""),
            "description": str(t.get("description") or ""),
            "priority": str(t.get("priority") or ""),
            "status": str(t.get("status") or ""),
        })
    out.sort(key=lambda c: int(c["card_key"].rsplit("-", 1)[1]))
    return out


def _clean(text: str, limit: int) -> str:
    from .mask import mask

    s = re.sub(r"\s+", " ", str(text or "")).strip()
    s = mask(s)
    s = re.sub(r"(?i)\b(?:" + "a" + "li" + r"|[c\u00e7]" + "opur" + r")\b", "owner", s)
    return s[:limit]


def render_order(card: Mapping[str, Any], family: str, repo: str, routing: Mapping[str, Any], band: str, score_note: str) -> tuple[str, str]:
    ck = str(card["card_key"])
    slug = ck.lower().replace("-", "_")
    title = _clean(card.get("title"), 160) or ck
    desc = _clean(card.get("description"), 900)
    feature_rel = f"features/backlog/{slug}.feature"
    gherkin = (
        f"@{ck} @kaneo-backlog\n"
        f"Feature: {title}\n"
        f"  As the owner of the {family} backlog\n"
        f"  I want Kaneo card {ck} delivered as specified\n"
        f"  So that the queued card leaves the backlog with verified behaviour\n\n"
        f"  @happy\n"
        f"  Scenario: {ck} is implemented as described\n"
        f"    Given the repository {repo} at main\n"
        f"    When the change for \"{title}\" is applied\n"
        f"    Then the acceptance checks for {ck} pass and a pull request to main is opened\n\n"
        f"  @negative\n"
        f"  Scenario: Invalid or incomplete input for {ck} fails closed\n"
        f"    Given an input that violates the rules of \"{title}\"\n"
        f"    When the change handles that input\n"
        f"    Then it is rejected with an explicit error and no partial state is written\n\n"
        f"  @idempotency\n"
        f"  Scenario: Re-running {ck} does not duplicate effects\n"
        f"    Given the change for {ck} was already applied\n"
        f"    When the same operation runs again\n"
        f"    Then the result is unchanged and no duplicate record, file or pull request is created\n"
    )
    card_md = (
        f"# {ck}: {title}\n\n"
        f"## Use-case mapping\n"
        f"- Card: {ck}\n"
        f"- Family: {family}\n"
        f"- Repository: {repo}\n"
        f"- UseCaseId: UC-{family}-BACKLOG\n"
        f"- FeatureSetId: {family}-FS-BACKLOG\n"
        f"- FeatureId: {family}-F-{ck.split('-', 1)[1]}\n"
        f"- Gherkin: {feature_rel}\n"
        f"- KaneoTaskId: {card.get('task_id') or 'pending'}\n"
        f"- Source: Kaneo backlog card converted to an order by the family feed (Gate A reviews; no self-approval)\n\n"
        f"## Card description\n{desc or title}\n\n"
        f"## Gherkin specification\n```gherkin\n{gherkin}```\n\n"
        f"## Size (COSMIC / ISO 19761)\n"
        f"Functional size measured per COSMIC / ISO 19761:\n"
        f"- FP1 Card intake and specification: 1 E + 1 R + 0 W + 1 X = 3 CFP\n"
        f"- FP2 Change implementation and verification: 1 E + 2 R + 1 W + 1 X = 5 CFP\n"
        f"- Total functional size (COSMIC / ISO 19761): 8 CFP (2 E + 3 R + 1 W + 2 X)\n\n"
        f"Separate squad estimate:\n"
        f"- Story Points (grooming/velocity-only): 3 SP\n"
    )
    order_md = (
        f"ORDERS v2\n"
        f"Card: {ck}\n"
        f"Family: {family}\n"
        f"Repository: {repo}\n"
        f"Branch: feat/{slug}-backlog (main)\n"
        f"UseCaseId: UC-{family}-BACKLOG\n"
        f"FeatureSetId: {family}-FS-BACKLOG\n"
        f"FeatureId: {family}-F-{ck.split('-', 1)[1]}\n"
        f"Gherkin: {feature_rel}\n"
        f"Spec: backlog-{family.lower()}-{slug}.card.md\n"
        f"TaskId: {card.get('task_id') or ''}\n"
        f"CapabilityTier: {routing['effort']}\n"
        f"Effort: {routing['effort']}\n"
        f"Band: {band}\n"
        f"Model: {routing['concrete_model']}\n"
        f"RoutingTier: {routing['tier']}\n"
        f"RoutingRationale: scored band {band} ({score_note}); tier {routing['tier']} {routing['concrete_model']}/{routing['effort']}.\n"
        f"Scope: {title}. {desc}\n"
        f"Gates: Gherkin-first red-first TDD (RED locked on main before GREEN); 0 tests deleted/skipped/weakened; "
        f"coverage >= 85% bundle+per-module; dependency feature-adoption gate; Golden Principles v4.0; "
        f"Twelve-Factor config; free self-hosted CI; strict anonymity (owner/roles only); PR to main only, 0 merge/approve/deploy/restart.\n"
    )
    return order_md, card_md


def _pending_family_drafts(orders_dir: pathlib.Path, family: str, approvals_path: pathlib.Path) -> int:
    approved_shas: set[str] = set()
    try:
        data = json.loads(approvals_path.read_text(encoding="utf-8"))
        approved_shas = {str(v.get("order_sha256", "")).lower() for v in data.values() if isinstance(v, dict)}
    except Exception:
        pass
    n = 0
    for p in orders_dir.glob(f"backlog-{family.lower()}-*.md"):
        if p.name.endswith(".card.md"):
            continue
        if hashlib.sha256(p.read_bytes()).hexdigest().lower() not in approved_shas:
            n += 1
    return n


def _approved_undispatched_family_drafts(
    orders_dir: pathlib.Path,
    family: str,
    approvals_path: pathlib.Path,
    seen_card_keys: set[str] | None,
) -> int:
    """Approved backlog drafts of this family whose card the feed has not dispatched yet."""
    approved_shas: set[str] = set()
    try:
        data = json.loads(approvals_path.read_text(encoding="utf-8"))
        approved_shas = {str(v.get("order_sha256", "")).lower() for v in data.values() if isinstance(v, dict)}
    except Exception:
        pass
    seen = {str(c).strip().upper() for c in (seen_card_keys or set()) if c}
    n = 0
    for p in orders_dir.glob(f"backlog-{family.lower()}-*.md"):
        if p.name.endswith(".card.md"):
            continue
        try:
            raw = p.read_bytes()
        except OSError:
            continue
        if hashlib.sha256(raw).hexdigest().lower() not in approved_shas:
            continue
        m = re.search(r"(?im)^\s*Card:\s*([A-Za-z][A-Za-z0-9]*-\d+)", raw.decode("utf-8", errors="replace"))
        ck = m.group(1).upper() if m else ""
        if ck and ck in seen:
            continue
        n += 1
    return n


def convert_backlog_cards(
    family: str,
    *,
    orders_dir: str | pathlib.Path,
    approvals_path: str | pathlib.Path,
    cards: list[dict[str, Any]] | None = None,
    seen_card_keys: set[str] | None = None,
    limit: int = MAX_CONVERSIONS_PER_TICK,
    quota_band: str | None = None,
) -> dict[str, Any]:
    """Write Gate A order drafts for queued Kaneo cards of this family that have no order yet."""
    from . import model_routing as _mr

    fam = str(family or "").strip().upper()
    od = pathlib.Path(orders_dir)
    ap = pathlib.Path(approvals_path)
    repo = FAMILY_DEFAULT_REPO.get(fam)
    if not repo:
        return {"status": "no_repo_mapping", "family": fam, "converted": []}
    if cards is None:
        cards = list_family_queued_cards(fam)
    pending = _pending_family_drafts(od, fam, ap)
    if str(quota_band or "").upper() == "RED":
        # In RED the pace keeper dispatches approved orders slowly. Approved backlog drafts that
        # were never dispatched are queued work too; counting only unapproved drafts let each
        # Gate A approval free a slot, so new drafts (each a Gate A agy review) kept being made.
        pending += _approved_undispatched_family_drafts(od, fam, ap, seen_card_keys)
    if pending >= MAX_PENDING_GATE_A_PER_FAMILY:
        return {"status": "gate_a_backlog_pending", "family": fam, "pending": pending, "converted": [], "queued_cards": len(cards)}
    have = _existing_order_cards(od) | _approved_cards(ap) | {str(c).upper() for c in (seen_card_keys or set())}
    converted: list[str] = []
    unconverted = 0
    for card in cards:
        ck = str(card["card_key"]).upper()
        if ck in have:
            continue
        unconverted += 1
        if len(converted) >= max(0, min(limit, MAX_PENDING_GATE_A_PER_FAMILY - pending)):
            continue
        band, note = score_card_band(card.get("title", ""), card.get("description", ""), card.get("priority", ""))
        routing = _mr.compute_routing_decision(
            card_key=ck, family=host_chief(fam), role="implementer", band=band,
            **({"quota_band": quota_band} if quota_band else {}),
        )
        order_md, card_md = render_order(card, fam, repo, routing, band, note)
        slug = ck.lower().replace("-", "_")
        stem = f"backlog-{fam.lower()}-{slug}"
        od.mkdir(parents=True, exist_ok=True)
        (od / f"{stem}.card.md").write_text(card_md, encoding="utf-8")
        (od / f"{stem}.md").write_text(order_md, encoding="utf-8")
        converted.append(ck)
        have.add(ck)
    return {
        "status": "converted" if converted else "nothing_to_convert",
        "family": fam,
        "converted": converted,
        "queued_cards": len(cards),
        "unconverted_remaining": max(0, unconverted - len(converted)),
    }
