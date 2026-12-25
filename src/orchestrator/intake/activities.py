"""Intake activities: every side effect of the intake workflows (store, Kaneo link, hand-off record, sink writes, polls).
Phase 0 semantics: anything that would send to a chief, merge or move/create a card is RECORDED, never executed; sink
writes to external systems happen only when intake.dry_run is false (local-only sinks always write locally)."""
from __future__ import annotations
from temporalio import activity
from temporalio.exceptions import ApplicationError
from .. import config as C
from . import gherkin_lint, model as M, ports
from .core import context

SYSTEM = {"user": "system:intake", "roles": [], "via": "workflow"}
_S = {}


def configure(ctx=None, adapters=None, card_starter=None):
    """Tests and the worker entrypoint inject a context/adapters/card starter; otherwise built lazily from the config loader."""
    _S.clear()
    if ctx is not None:
        _S["ctx"] = ctx
    if adapters is not None:
        _S["adapters"] = adapters
    if card_starter is not None:
        _S["card_starter"] = card_starter


def kaneo_client(c):
    from ..kaneo_assign import KaneoClient
    return KaneoClient(c)


def _kaneo_writes_live(c) -> bool:
    return c["intake"]["dry_run"] is False and c["kaneo"].get("writes_enabled") is True


class CardStarter:
    """Starts ONE CardWorkflow per card key (workflow id card-<KEY>) on the family's chief queue; when that card's workflow
    is already running (a changed card), it is signalled `card_changed` instead of starting a second one."""
    def __init__(self, connect):
        self.connect = connect

    def __call__(self, wid, queue, inp):
        import asyncio
        from temporalio.exceptions import WorkflowAlreadyStartedError

        async def go():
            cl = await self.connect()
            try:
                await cl.start_workflow("CardWorkflow", inp, id=wid, task_queue=queue)
                return "started"
            except WorkflowAlreadyStartedError:
                await cl.get_workflow_handle(wid).signal("card_changed", {"card_key": inp.get("card_key"), "source": "intake"})
                return "signalled_existing"
        return asyncio.run(go())


def card_starter():
    if "card_starter" not in _S:
        from ..client import connect
        _S["card_starter"] = CardStarter(connect)
    return _S["card_starter"]


def ctx():
    if "ctx" not in _S:
        _S["ctx"] = context()
    return _S["ctx"]


def adapters():
    if "adapters" not in _S:
        _S["adapters"] = ports.build(ctx())
    return _S["adapters"]


def _fail(e):
    raise ApplicationError(f"{type(e).__name__}: {e}", type=type(e).__name__, non_retryable=True)


@activity.defn
def intake_normalize(item: dict) -> dict:
    try:
        wi = M.WorkItem.from_dict(item)
    except M.ValidationError as e:
        _fail(e)
    return M.resolve_family(wi, ctx().intake["families"]).to_dict()


@activity.defn
def intake_dedupe(item: dict, actor: dict) -> dict:
    st = ctx().store
    rec, outcome = st.upsert(item, owner=actor.get("user") or "unknown")
    if rec.get("processed_key") == item["idempotency_key"]:
        return {"outcome": "duplicate", "status": rec["status"], "card": rec.get("card"), "revision": rec["revision"]}
    st.update(item["id"], processed_key=item["idempotency_key"])
    # Stored but not yet processed (chat/MCP/webhook entry points store the item before starting this workflow): proceed.
    outcome = "accepted" if outcome == "duplicate" else outcome
    return {"outcome": outcome, "status": rec["status"], "card": rec.get("card"), "revision": rec["revision"]}


@activity.defn
def intake_lint_gherkin(text: str) -> dict:
    return gherkin_lint.lint(text)


@activity.defn
def intake_check_kpis(kpis: list) -> dict:
    return M.check_kpis(kpis)


@activity.defn
def intake_validate(item: dict) -> dict:
    v = M.validate(M.WorkItem.from_dict(item), ctx().intake["families"])
    return {"status": v["status"], "problems": v["problems"]}


@activity.defn
def intake_record_status(wid: str, status: str, problems: list) -> dict:
    r = ctx().store.update(wid, status=status, problems=problems)
    return {"id": wid, "status": r["status"]}


@activity.defn
def intake_link_card(item: dict) -> dict:
    """Kaneo stays the internal hub. A Kaneo-sourced item IS its card; another source reuses an earlier link; otherwise the
    card creation is recorded (would_create_card): creating cards is not on the orchestrator's assign-only allowlist."""
    st = ctx().store
    if item["source"] == "kaneo":
        card, action = item["metadata"].get("card_key") or item["source_id"], "linked"
    else:
        card = st.find_card(item["source"], item["source_id"])
        action = "existing_link" if card else "would_create_card"
        if action == "would_create_card" and _kaneo_writes_live(ctx().config) and item.get("kaneo_project"):
            r = kaneo_client(ctx().config).create_task(item["kaneo_project"], item["title"], item.get("description", ""))
            if r["result"] == "created":
                card, action = r["card"], "created"
    rec = {"card_key": card, "action": action, "kaneo_project": item.get("kaneo_project"), "dry_run": action == "would_create_card"}
    if action == "would_create_card":
        st.audit("would_create_card", id=item["id"], project=item.get("kaneo_project"), title=item["title"][:120])
    else:
        st.update(item["id"], card=card, status="card_linked")
    return rec


@activity.defn
def intake_handoff(item: dict, card: dict, mode: str) -> dict:
    fam = ctx().intake["families"].get(item.get("family") or "", {})
    rec = {"id": item["id"], "card_key": card.get("card_key"), "chief": item.get("chief"), "repo": fam.get("repo"),
           "target_queue": f"chief-{fam.get('slug')}" if fam.get("slug") else None, "mode": mode,
           "action": "would_start_card_workflow" if mode == "record" else "child_card_workflow", "dry_run": True}
    ctx().store.audit("handoff", **rec)
    ctx().store.update(item["id"], status="handed_off", handoff=rec)
    return rec


@activity.defn
def intake_start_card(item: dict, card: dict) -> dict:
    """Hand-off mode `start` (Ali, 9 Dec 2026 15:31 Dubai): a ready card of a LIVE family starts (or signals) its one
    CardWorkflow on the family's chief queue; a dry family is recorded exactly like mode `record`."""
    c = ctx().config
    fam = ctx().intake["families"].get(item.get("family") or "", {})
    key = card.get("card_key")
    queue = fam.get("queue")                                      # the family's worker queue, from the config loader
    wid = f"card-{key}"
    rec = {"id": item["id"], "card_key": key, "chief": item.get("chief") or fam.get("chief"), "repo": fam.get("repo"), "target_queue": queue,
           "workflow_id": wid, "mode": "start"}
    if not (key and queue and C.is_live(c, fam.get("chief"))):
        rec.update(action="would_start_card_workflow", dry_run=True)
    else:
        ch = c["chiefs"]
        inp = {"card_key": key, "chief": fam.get("chief"), "repo": fam.get("repo"), "live": True, "mvp": item.get("metadata", {}).get("mvp", "veri-yok"),
               "intention": ctx().intake["handoff"]["intention"], "health_check_s": ch["health_check_s"], "requeue_wait_s": ch["requeue_wait_s"]}
        rec.update(action=card_starter()(wid, queue, inp), dry_run=False)
    ctx().store.audit("handoff", **rec)
    ctx().store.update(item["id"], status="handed_off", handoff=rec)
    return rec


@activity.defn
def intake_mirror_status(item: dict, status: str, detail: dict) -> list:
    c = ctx().config
    out = []
    for name, sink in adapters()["sinks"].items():
        if "status" not in sink.accepts or sink.options.get("source") != item["source"]:
            continue
        try:
            r = ports.emit(sink, {"type": "status", "item": item, "status": status, "detail": detail}, SYSTEM, c["intake"]["dry_run"], c)
        except Exception as e:   # one failing sink must not stop the others; recorded, masked
            r = {"sink": name, "action": "error", "error": f"{type(e).__name__}: {e}"[:300]}
        out.append(r)
        if r.get("action") != "recorded":
            ctx().store.update(item["id"], sink={k: v for k, v in r.items() if k != "preview"})
    return out


@activity.defn
def intake_poll(source: str) -> dict:
    src = adapters()["sources"].get(source)
    if src is None:
        src_cfg = (ctx().intake.get("sources") or {}).get(source)
        if isinstance(src_cfg, dict) and not src_cfg.get("enabled", False):
            return {"items": [], "cursor": None, "truncated": False, "skipped": True, "reason": f"source {source!r} disabled"}
        _fail(KeyError(f"source {source!r} is not enabled"))
    res = src.poll(ctx().store.cursor(source))
    cap = int(ctx().intake["poll"]["max_items"])
    return {"items": [i.to_dict() for i in res.items[:cap]], "cursor": res.cursor, "truncated": len(res.items) > cap}


@activity.defn
def intake_commit_cursor(source: str, cursor) -> dict:
    ctx().store.set_cursor(source, cursor)
    return {"source": source}


@activity.defn
def report_build(audience: str, identity: dict) -> dict:
    from ..reports import model as R
    try:
        return R.build(ctx().config, audience, identity, store=ctx().store, run=ctx().run)
    except R.ReportForbidden as e:
        _fail(e)


@activity.defn
def report_deliver(report: dict, sinks: list, identity: dict) -> list:
    c = ctx().config
    out = []
    for name in sinks:
        sink = adapters()["sinks"].get(name)
        if sink is None:
            out.append({"sink": name, "action": "error", "error": "sink not enabled"}); continue
        try:
            out.append(ports.emit(sink, {"type": "report", "audience": report["audience"], "report": report}, identity, c["intake"]["dry_run"], c))
        except Exception as e:
            out.append({"sink": name, "action": "refused" if isinstance(e, ports.SinkRefused) else "error", "error": f"{type(e).__name__}: {e}"[:300]})
    ctx().store.audit("report", audience=report["audience"], by=identity.get("user"), sinks=[(o["sink"], o["action"]) for o in out])
    return out


ACTIVITIES = [intake_normalize, intake_dedupe, intake_lint_gherkin, intake_check_kpis, intake_validate, intake_record_status,
              intake_link_card, intake_handoff, intake_start_card, intake_mirror_status, intake_poll, intake_commit_cursor, report_build, report_deliver]
