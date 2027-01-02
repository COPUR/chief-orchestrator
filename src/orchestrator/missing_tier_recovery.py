"""Re-score cards that reach dispatch without a usable capability tier, or send them for order re-authoring.

Fail-closed routing stays intact: this module never invents a band. A band is taken only from an explicit
scored source (card band, scored routing_decision, card capability tier / effort label, or the order's own
Band / CapabilityTier / Tier / Effort header). When no such source exists the card is sent for order
re-authoring exactly once, and the same refusal is never retried.
"""

from __future__ import annotations

import datetime
import hashlib
import json
import os
import pathlib
import re
from typing import Any, Iterable, Mapping

from temporalio import activity

from . import model_routing as _mr

_BANDS = ("S1", "S2", "S3", "S4")
_REFUSAL_MARK = "missing or unknown routed capability_tier"


def _tier_band(value: Any) -> str | None:
    v = str(value or "").strip().lower()
    return _mr._CAPABILITY_TIER_TO_BAND.get(v) if v else None


def card_needs_routing(card: Mapping[str, Any], tier_effort_map: Mapping[str, str]) -> bool:
    """True when dispatch would refuse this card for a missing/unknown capability tier."""
    if isinstance(card.get("routing_decision"), Mapping):
        return False
    tier = str(card.get("capability_tier") or "").strip().lower()
    return not (tier and tier in tier_effort_map)


def _order_text(order_path: Any) -> str:
    p = pathlib.Path(os.path.expanduser(str(order_path or "")))
    if not order_path or not p.is_file():
        return ""
    return p.read_text(encoding="utf-8", errors="replace")


def resolve_scored_band(card: Mapping[str, Any], order_text: str = "") -> tuple[str | None, str]:
    """Return (band, source) from explicit scored sources only; (None, "") when the card cannot be scored."""
    band = str(card.get("band") or "").strip().upper()
    if band in _BANDS:
        return band, "card_band"
    rd = card.get("routing_decision")
    if isinstance(rd, Mapping):
        rb = str(rd.get("band") or "").strip().upper()
        if rb in _BANDS:
            return rb, "routing_decision"
    m = re.search(r"(?im)^Band:\s*(\S+)", order_text or "")
    if m and m.group(1).strip().upper() in _BANDS:
        return m.group(1).strip().upper(), "order_band"
    for key in ("capability_tier", "effort"):
        b = _tier_band(card.get(key))
        if b:
            return b, f"card_{key}"
    for label in ("CapabilityTier", "Tier", "Effort"):
        m = re.search(rf"(?im)^{label}:\s*(\S+)", order_text or "")
        if m:
            b = _tier_band(m.group(1))
            if b:
                return b, "order_capability_tier"
    return None, ""


def default_reauthor_dir() -> pathlib.Path:
    from . import config as _cfg

    return pathlib.Path(os.path.expanduser(str(_cfg.chief_feed_env()["orders_dir"]))) / ".reauthor"


def _write_reauthor_request(card: Mapping[str, Any], family: str, reauthor_dir: pathlib.Path) -> tuple[pathlib.Path, bool]:
    ck = str(card.get("card_key") or "").strip().upper()
    ak = str(card.get("attempt_key") or ck)
    digest = hashlib.sha256(ak.encode("utf-8")).hexdigest()[:10]
    reauthor_dir.mkdir(parents=True, exist_ok=True)
    path = reauthor_dir / f"reauthor-{ck.lower()}-{digest}.md"
    if path.exists():
        return path, True
    body = (
        "REAUTHOR REQUEST\n"
        f"Card: {ck}\n"
        f"Family: {str(family or '').strip().upper()}\n"
        f"AttemptKey: {ak}\n"
        f"SourceOrder: {pathlib.Path(str(card.get('order_path') or '')).name}\n"
        "Reason: routing refused - the order has no scored Band, CapabilityTier, Effort or routing_decision.\n"
        "Action: re-author this order at a refined scope and add a scored band line, e.g. `Band: S1|S2|S3|S4` "
        "(or `CapabilityTier:`), then route it through Gate A again.\n"
        "Band: <required>\n"
    )
    tmp = path.with_suffix(".tmp")
    tmp.write_text(body, encoding="utf-8")
    os.replace(tmp, path)
    return path, False


def rescore_unrouted_card(payload: Mapping[str, Any]) -> dict[str, Any]:
    """Score the card from explicit sources, else record a one-time re-authoring request."""
    card = dict(payload.get("card") or {})
    family = str(payload.get("family") or "PLT").strip().upper()
    ck = str(card.get("card_key") or family).strip().upper()
    rdir = pathlib.Path(str(payload["reauthor_dir"])) if payload.get("reauthor_dir") else default_reauthor_dir()
    band, source = resolve_scored_band(card, _order_text(card.get("order_path")))
    if band:
        routed = _mr.compute_routing_decision(
            card_key=ck,
            family=family,
            role=str(card.get("role") or "implementer"),
            band=band,
            risk_flags=list(card.get("risk_flags") or []),
            debt_ids=list(card.get("debt_ids") or []),
        )
        model = str(routed.get("concrete_model") or routed.get("model") or "")
        if not (model.startswith("gemini-4-carbon-") or model.startswith("gemini-4-neon-")):
            path, existed = _write_reauthor_request(card, family, rdir)
            return {"action": "reauthor", "card_key": ck, "reason": "routed model outside allowed families",
                    "reauthor_request_path": str(path), "already_requested": existed, "routing_decision": None}
        return {"action": "scored", "card_key": ck, "band": band, "band_source": source, "routing_decision": routed}
    if payload.get("record_reauthor") is False:
        return {"action": "reauthor", "card_key": ck, "routing_decision": None,
                "reason": "no scored band, capability_tier, or routing_decision on card or order"}
    path, existed = _write_reauthor_request(card, family, rdir)
    return {
        "action": "reauthor",
        "card_key": ck,
        "reason": "no scored band, capability_tier, or routing_decision on card or order",
        "reauthor_request_path": str(path),
        "already_requested": existed,
        "routing_decision": None,
    }


@activity.defn(name="rescore_unrouted_card")
def rescore_unrouted_card_activity(payload: dict[str, Any]) -> dict[str, Any]:
    return rescore_unrouted_card(payload)


def refusals_from_history_events(events: Iterable[Mapping[str, Any]], *, family: str) -> list[dict[str, Any]]:
    """Pair failed dispatch_vm_chief_order activities refused for a missing tier with their card input."""
    sched: dict[int, list[Any]] = {}
    out: list[dict[str, Any]] = []
    for e in events:
        if e.get("kind") == "scheduled" and e.get("activity") == "dispatch_vm_chief_order":
            sched[int(e["id"])] = list(e.get("args") or [])
        elif e.get("kind") == "failed" and _REFUSAL_MARK in str(e.get("message") or ""):
            args = sched.get(int(e.get("scheduled_id") or -1))
            if not args or len(args) < 4:
                continue
            out.append(
                {
                    "family": str(args[1] or family),
                    "order_path": str(args[2] or ""),
                    "card_key": str(args[3] or "").strip().upper(),
                    "attempt_key": str(args[4] or "") if len(args) > 4 else "",
                    "capability_tier": str(args[7] or "") if len(args) > 7 else "",
                    **({"refused_at": str(e["time"])} if e.get("time") else {}),
                }
            )
    return out


def _canonical_order(order_path: Any) -> pathlib.Path:
    p = pathlib.Path(os.path.expanduser(str(order_path or "")))
    if p.parent.name == ".debt-dispatched":
        m = re.fullmatch(r"(.+)-[0-9a-f]{10}\.md", p.name)
        if m:
            original = p.parent.parent / f"{m.group(1)}.md"
            if original.is_file():
                return original
    return p


def _order_targets(text: str) -> set[str]:
    """PR and feature-branch identifiers named by an order's own instructions (excluding attached debt)."""
    head = re.split(r"(?im)^#*\s*Debt to clear\b", text or "", maxsplit=1)[0]
    targets = {f"pr:{n}" for n in re.findall(r"(?:\bPR\s*#|\b[\w.-]+/[\w.-]+#|\bpull/)(\d+)\b", head, flags=re.I)}
    branches = re.findall(r"(?im)^Branch:\s*([^\s,;()]+)", head)
    branches += re.findall(r"(?i)\bbranch\s*[:(]?\s*([\w.-]+/[\w./-]+)", head)
    branches += re.findall(r"\b((?:feat|fix|feature|chore)/[\w./-]*[\w])", head)
    for b in branches:
        b = b.strip().rstrip(".,")
        if b and b not in ("main", "master"):
            targets.add(f"branch:{b}")
    return targets


def _repo(text: str) -> str:
    m = re.search(r"(?im)(?:^|\|)\s*Repository:\s*([^\s|]+)", text or "")
    return m.group(1).strip().lower() if m else ""


def _parse_time(value: Any) -> datetime.datetime | None:
    try:
        t = datetime.datetime.fromisoformat(str(value or "").replace("Z", "+00:00"))
    except ValueError:
        return None
    return t if t.tzinfo else t.replace(tzinfo=datetime.timezone.utc)


def find_superseding_dispatch(refusal: Mapping[str, Any], dispatch_records: Mapping[str, Any]) -> dict[str, str] | None:
    """Find a completed dispatch of the same card and target that completed this order or a newer revision."""
    ck = str(refusal.get("card_key") or "").strip().upper()
    fam = str(refusal.get("family") or "").strip().upper()
    if not ck or not refusal.get("order_path"):
        return None
    src = _canonical_order(refusal.get("order_path"))
    text = _order_text(src)
    if not text:
        return None
    targets = _order_targets(text)
    repo = _repo(text)
    refused_at = _parse_time(refusal.get("refused_at"))
    matches: list[tuple[str, str]] = []
    for key, rec in dispatch_records.items():
        if not isinstance(rec, Mapping):
            continue
        if str(rec.get("card_key") or "").strip().upper() != ck:
            continue
        if fam and str(rec.get("family") or fam).strip().upper() != fam:
            continue
        if str(rec.get("status") or "").lower() not in ("ok", "done"):
            continue
        result = rec.get("result")
        structured = result.get("structured_output") if isinstance(result, Mapping) else None
        if not isinstance(structured, Mapping) or str(structured.get("status") or "").lower() != "done":
            continue
        other = _canonical_order(rec.get("order"))
        if not rec.get("order") or not other.is_file():
            continue
        other_text = _order_text(other)
        other_repo = _repo(other_text)
        if repo and other_repo and repo != other_repo:
            continue
        same = src.resolve() == other.resolve()
        if not same:
            if not targets.intersection(_order_targets(other_text)):
                continue
            completed_at = _parse_time(rec.get("timestamp_tsi"))
            newer_order = other.stat().st_mtime > src.stat().st_mtime
            later_completion = bool(refused_at and completed_at and completed_at >= refused_at)
            if not (newer_order or later_completion):
                continue
        matches.append((str(rec.get("timestamp_tsi") or ""), str(key)))
    if not matches:
        return None
    return {"attempt_key": sorted(matches)[-1][1]}


def reconcile_refused_cards(
    refusals: Iterable[Mapping[str, Any]],
    *,
    state_path: pathlib.Path,
    reauthor_dir: pathlib.Path,
    dispatch_records: Mapping[str, Any] | None = None,
    redispatch: bool = False,
) -> dict[str, Any]:
    """Route each past refusal once: scored (decision recorded) or re-authoring request. Idempotent via state file."""
    state_path = pathlib.Path(state_path)
    state: dict[str, Any] = {"attempts": {}}
    if state_path.is_file():
        try:
            state = json.loads(state_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            state = {"attempts": {}}
    attempts: dict[str, Any] = dict(state.get("attempts") or {})
    results: list[dict[str, Any]] = []
    already = 0
    for r in refusals:
        key = str(r.get("attempt_key") or r.get("card_key") or "")
        if not key:
            continue
        if key in attempts:
            already += 1
            continue
        superseded = find_superseding_dispatch(r, dispatch_records) if dispatch_records else None
        if superseded:
            rec = {
                "card_key": str(r.get("card_key") or "").strip().upper(),
                "attempt_key": key,
                "action": "closed_superseded",
                "superseded_by": superseded["attempt_key"],
                "reason": "completed by another dispatch of the same card and target",
            }
            attempts[key] = rec
            results.append(rec)
            continue
        card = {k: r.get(k) for k in ("card_key", "order_path", "attempt_key", "capability_tier", "band") if r.get(k)}
        res = rescore_unrouted_card({"family": r.get("family") or "PLT", "card": card, "reauthor_dir": str(reauthor_dir)})
        rec = {"card_key": res["card_key"], "attempt_key": key, "action": res["action"]}
        if res["action"] == "scored":
            rd = res["routing_decision"]
            rec.update({"band": rd.get("band"), "tier": rd.get("tier"), "effort": rd.get("effort"),
                        "model": rd.get("concrete_model") or rd.get("model"), "band_source": res.get("band_source")})
            if redispatch:
                rec.update({"redispatched": False, "family": str(r.get("family") or "PLT").upper(),
                            "order_path": str(r.get("order_path") or ""), "routing_decision": dict(rd)})
        else:
            rec["reauthor_request"] = pathlib.Path(str(res["reauthor_request_path"])).name
        attempts[key] = rec
        results.append(rec)
    if results:
        state_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = state_path.with_suffix(".tmp")
        tmp.write_text(json.dumps({"attempts": attempts}, indent=2, sort_keys=True), encoding="utf-8")
        os.replace(tmp, state_path)
    return {"results": results, "already_reconciled": already}


async def _history_refusals(client: Any, workflow_id: str, family: str) -> list[dict[str, Any]]:
    from temporalio.api.enums.v1 import EventType

    handle = client.get_workflow_handle(workflow_id)
    conv = client.data_converter
    events: list[dict[str, Any]] = []
    sched_ids: dict[int, int] = {}
    async for e in handle.fetch_history_events():
        name = EventType.Name(e.event_type)
        if name == "EVENT_TYPE_ACTIVITY_TASK_SCHEDULED":
            a = e.activity_task_scheduled_event_attributes
            if a.activity_type.name == "dispatch_vm_chief_order":
                args = list(await conv.decode(a.input.payloads))
                events.append({"id": e.event_id, "kind": "scheduled", "activity": "dispatch_vm_chief_order", "args": args})
        elif name == "EVENT_TYPE_ACTIVITY_TASK_FAILED":
            a = e.activity_task_failed_event_attributes
            msg = a.failure.message or ""
            cause = a.failure.cause
            while cause is not None and _REFUSAL_MARK not in msg:
                msg = cause.message or msg
                cause = cause.cause if cause.HasField("cause") else None
            events.append({"id": e.event_id, "kind": "failed", "scheduled_id": a.scheduled_event_id, "message": msg,
                           "time": e.event_time.ToJsonString()})
    del sched_ids
    return refusals_from_history_events(events, family=family)


def _save_state(path: pathlib.Path, attempts: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps({"attempts": dict(attempts)}, indent=2, sort_keys=True), encoding="utf-8")
    os.replace(tmp, path)


async def _already_enqueued(client: Any, handle: Any, attempt_key: str) -> bool:
    async for e in handle.fetch_history_events():
        if e.HasField("workflow_execution_signaled_event_attributes"):
            a = e.workflow_execution_signaled_event_attributes
            if a.signal_name == "enqueue":
                for payload in await client.data_converter.decode(a.input.payloads):
                    if isinstance(payload, Mapping) and payload.get("attempt_key") == attempt_key:
                        return True
    return False


async def _dispatch_pending(client: Any, fam: str, state_path: pathlib.Path) -> dict[str, Any]:
    """Send each re-scored historical card to its chief once, through the normal chief workflow."""
    from . import chief_feed as _cf
    from . import config as _cfg

    if not state_path.is_file():
        return {}
    attempts = dict(json.loads(state_path.read_text(encoding="utf-8")).get("attempts") or {})
    env = _cfg.chief_feed_env()
    handle = client.get_workflow_handle(f"chief-{fam}")
    changed: dict[str, Any] = {}
    for key, rec in attempts.items():
        if rec.get("action") != "scored" or rec.get("redispatched") is not False:
            continue
        if str(rec.get("family") or "").upper() != fam:
            continue
        ck = str(rec.get("card_key") or "")
        released = tuple(env.get("released_cards") or ())
        if ck not in released:
            hold = pathlib.Path(os.path.expanduser(str(env.get("hold_dir") or "~/grok-handover/locks")))
            if _cf._is_family_held(hold, fam) or _cf._card_in_held_list(ck, tuple(env.get("held_cards") or ())):
                continue
            if _cf._order_text_is_held(_order_text(rec.get("order_path")), tuple(env.get("order_hold_prefixes") or ())):
                continue
        rd = _mr.validate_routing_decision(dict(rec.get("routing_decision") or {}))
        attempt = f"{key}:rescored"
        if not (rec.get("dispatch_sending") and await _already_enqueued(client, handle, attempt)):
            rec["dispatch_sending"] = True
            _save_state(state_path, attempts)
            await handle.signal(
                "enqueue",
                {
                    "card_key": ck,
                    "family": fam,
                    "order_path": str(rec.get("order_path") or ""),
                    "attempt_key": attempt,
                    "task_id": "",
                    "band": str(rd["band"]),
                    "capability_tier": str(rd["effort"]),
                    "routing_decision": dict(rd),
                },
            )
        rec["redispatched"] = True
        rec.pop("dispatch_sending", None)
        _save_state(state_path, attempts)
        changed[key] = rec
    return changed


_RECONCILE_LOCK_TIMEOUT_S = 40.0


async def _wait_for_reconcile_lock(fd: int, fam: str) -> None:
    import asyncio
    import fcntl
    import time

    from temporalio.exceptions import ApplicationError

    deadline = time.monotonic() + _RECONCILE_LOCK_TIMEOUT_S
    while True:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return
        except BlockingIOError:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                # A retryable failure, never a silent successful skip.
                raise ApplicationError(f"timed out waiting for refusal reconciliation lock for {fam}")
            await asyncio.sleep(min(0.05, remaining))


@activity.defn(name="reconcile_missing_tier_refusals")
async def reconcile_missing_tier_refusals_activity(family: str) -> dict[str, Any]:
    """Scan chief history for past missing-tier refusals; close, redispatch or send each for re-authoring once."""
    import fcntl

    from . import config as _cfg
    from . import vm_dispatch as _vmd
    from .client import connect

    fam = str(family or "").strip().upper()
    rdir = default_reauthor_dir()
    state_path = rdir / "missing-tier-reconcile.json"
    skipped = {"family": fam, "status": "skipped_no_live_chief", "results": []}
    try:
        from temporalio.client import WorkflowExecutionStatus
        from temporalio.service import RPCError, RPCStatusCode

        client = await connect()
        handle = client.get_workflow_handle(f"chief-{fam}")
        describe = getattr(handle, "describe", None)
        if callable(describe):
            desc = await describe()
            if desc.status not in (None, WorkflowExecutionStatus.RUNNING):
                return skipped
        refusals = await _history_refusals(client, f"chief-{fam}", fam)
    except RPCError as exc:
        if exc.status == RPCStatusCode.NOT_FOUND:
            return skipped
        return {"family": fam, "status": "history_unreadable", "error": type(exc).__name__, "results": []}
    except Exception as exc:  # history unreadable: report, never block the feed
        return {"family": fam, "status": "history_unreadable", "error": type(exc).__name__, "results": []}

    if not refusals and not state_path.is_file():
        return {"family": fam, "status": "ok", "refusals_seen": 0, "results": [], "already_reconciled": 0}
    vcfg = _cfg.cfg().get("vm_dispatch") or {}
    dispatch_state = pathlib.Path(os.path.expanduser(str(vcfg.get("state_file") or "var/vm_dispatch/idempotency.json")))
    try:
        records = _vmd._load_idempotency_store(dispatch_state)
    except (OSError, ValueError) as exc:
        # Without completion evidence, do not redispatch old work; the next scheduled tick tries again.
        return {"family": fam, "status": "dispatch_records_unreadable", "error": type(exc).__name__, "results": []}

    rdir.mkdir(parents=True, exist_ok=True)
    # All families write the same state file, so they serialize on one lock and wait their turn.
    with open(rdir / ".reconcile.lock", "a", encoding="utf-8") as lock:
        await _wait_for_reconcile_lock(lock.fileno(), fam)
        out = reconcile_refused_cards(
            refusals, state_path=state_path, reauthor_dir=rdir, dispatch_records=records, redispatch=True
        )
        sent = await _dispatch_pending(client, fam, state_path)
        for rec in out["results"]:
            key = str(rec.get("attempt_key") or "")
            if key in sent:
                rec.update({"redispatched": True})
    public = [{k: v for k, v in rec.items() if k not in ("order_path", "routing_decision")} for rec in out["results"]]
    return {"family": fam, "status": "ok", "refusals_seen": len(refusals), **out, "results": public}
