"""Re-score cards that reach dispatch without a usable capability tier, or send them for order re-authoring.

Fail-closed routing stays intact: this module never invents a band. A band is taken only from an explicit
scored source (card band, scored routing_decision, card capability tier / effort label, or the order's own
Band / CapabilityTier / Tier / Effort header). When no such source exists the card is sent for order
re-authoring exactly once, and the same refusal is never retried.
"""

from __future__ import annotations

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
                }
            )
    return out


def reconcile_refused_cards(
    refusals: Iterable[Mapping[str, Any]],
    *,
    state_path: pathlib.Path,
    reauthor_dir: pathlib.Path,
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
        card = {k: r.get(k) for k in ("card_key", "order_path", "attempt_key", "capability_tier", "band") if r.get(k)}
        res = rescore_unrouted_card({"family": r.get("family") or "PLT", "card": card, "reauthor_dir": str(reauthor_dir)})
        rec = {"card_key": res["card_key"], "attempt_key": key, "action": res["action"]}
        if res["action"] == "scored":
            rd = res["routing_decision"]
            rec.update({"band": rd.get("band"), "tier": rd.get("tier"), "effort": rd.get("effort"),
                        "model": rd.get("concrete_model") or rd.get("model"), "band_source": res.get("band_source")})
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
            events.append({"id": e.event_id, "kind": "failed", "scheduled_id": a.scheduled_event_id, "message": msg})
    del sched_ids
    return refusals_from_history_events(events, family=family)


@activity.defn(name="reconcile_missing_tier_refusals")
async def reconcile_missing_tier_refusals_activity(family: str) -> dict[str, Any]:
    """Read-only scan of the family's chief history for past missing-tier refusals; route each once."""
    from .client import connect

    fam = str(family or "").strip().upper()
    rdir = default_reauthor_dir()
    state_path = rdir / "missing-tier-reconcile.json"
    try:
        client = await connect()
        refusals = await _history_refusals(client, f"chief-{fam}", fam)
    except Exception as exc:  # history unreadable: report, never block the feed
        return {"family": fam, "status": "history_unreadable", "error": type(exc).__name__, "results": []}
    out = reconcile_refused_cards(refusals, state_path=state_path, reauthor_dir=rdir)
    return {"family": fam, "status": "ok", "refusals_seen": len(refusals), **out}
