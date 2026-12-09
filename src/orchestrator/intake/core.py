"""IntakeService: the one entry every push source (chat, MCP, webhooks) goes through. It validates the WorkItem strictly,
stores it idempotently, enforces ownership (RBAC is checked by the caller, ownership here) and starts the IntakeWorkflow
on the `intake` queue. It never dispatches to a chief itself: the workflow does, in Phase 0 dry-run semantics."""
from __future__ import annotations
import asyncio, subprocess, threading, time
from .. import config as C
from . import model as M
from .httpclient import JsonClient
from .ports import AdapterContext
from .vault import SecretReader
from .store import IntakeStore

REFINABLE = ("title", "description", "family", "acceptance", "kpis", "design_refs", "links", "priority")


class Forbidden(PermissionError):
    pass


def context(c=None, env=None, run=subprocess.run, opener=None, sleep=time.sleep) -> AdapterContext:
    c = c or C.cfg()
    i = C.intake(c)
    hc = i["http_client"]

    def http(base, headers):
        return JsonClient(base, headers, hc, **({"opener": opener} if opener else {}), sleep=sleep)
    return AdapterContext(config=c, intake=i, secrets=SecretReader(i, env=env), http=http, run=run, store=IntakeStore(i["store_dir"]))


def workflow_id(item: dict) -> str:
    return f"intake-{item['id']}-{item['idempotency_key'][:12]}"


class TemporalStarter:
    """Starts IntakeWorkflow by type name on the guarded intake queue (no workflow import in web/MCP processes)."""
    def __init__(self, c, connect):
        self.q = C.check_intake_queue(c["intake"]["queue"], c)
        h = c["intake"]["handoff"]
        self.extra = {"handoff_mode": h["mode"], "stall_seconds": h["stall_seconds"], "max_nudges": h["max_nudges"], "intention": h["intention"]}
        self.connect, self._loop, self._lock = connect, None, threading.Lock()

    def _lp(self):
        with self._lock:
            if self._loop is None:
                self._loop = asyncio.new_event_loop()
                threading.Thread(target=self._loop.run_forever, daemon=True, name="intake-temporal").start()
            return self._loop

    def __call__(self, item: dict, actor: dict) -> str:
        from temporalio.exceptions import WorkflowAlreadyStartedError

        async def go():
            cl = await self.connect()
            try:
                h = await cl.start_workflow("IntakeWorkflow", {"item": item, "actor": actor, **self.extra}, id=workflow_id(item), task_queue=self.q)
                return h.id
            except WorkflowAlreadyStartedError:
                return workflow_id(item)
        return asyncio.run_coroutine_threadsafe(go(), self._lp()).result(timeout=30)


def actor_of(identity: dict) -> dict:
    return {"user": str((identity or {}).get("user") or ""), "via": str((identity or {}).get("via") or ""),
            "roles": sorted((identity or {}).get("roles") or [])}


class IntakeService:
    def __init__(self, c, store: IntakeStore, starter=None):
        self.c, self.store, self.starter = c, store, starter
        self.families = C.intake(c)["families"]

    def is_admin(self, identity):
        return "intake.admin" in set((identity or {}).get("roles") or [])

    def _own(self, rec, identity):
        if not (self.is_admin(identity) or rec["owner"] == (identity or {}).get("user")):
            raise Forbidden("only the requester or an intake.admin may change this work item")

    def submit(self, item, identity) -> dict:
        wi = item if isinstance(item, M.WorkItem) else M.WorkItem.from_dict(item)
        M.resolve_family(wi, self.families)
        v = M.validate(wi, self.families)
        d = wi.to_dict()
        rec, outcome = self.store.upsert(d, owner=(identity or {}).get("user") or "unknown")
        wf = None
        if outcome != "duplicate":
            rec = self.store.update(d["id"], status=v["status"], problems=v["problems"])
            if self.starter is not None:
                wf = self.starter(d, actor_of(identity))
        return {"id": d["id"], "status": rec["status"], "outcome": outcome, "problems": rec.get("problems", []),
                "revision": rec["revision"], "workflow_id": wf, "dispatchable": rec["status"] == "ready"}

    def refine(self, wid, patch: dict, identity) -> dict:
        rec = self.store.get(wid)
        self._own(rec, identity)
        bad = set(patch) - set(REFINABLE)
        if bad:
            raise M.ValidationError(f"fields not refinable: {sorted(bad)}")
        item = {k: v for k, v in rec["item"].items() if k not in ("schema", "id", "idempotency_key")}
        item.update(patch)
        return self.submit(item, {**identity, "user": rec["owner"]} if self.is_admin(identity) else identity)

    def attach_design_ref(self, wid, url, identity) -> dict:
        rec = self.store.get(wid)
        refs = [r["url"] for r in rec["item"].get("design_refs", [])]
        return self.refine(wid, {"design_refs": refs + [url] if url not in refs else refs}, identity)

    def status(self, wid) -> dict:
        r = self.store.get(wid)
        return {"id": r["id"], "status": r["status"], "source": r["item"]["source"], "source_id": r["item"]["source_id"],
                "title": r["item"]["title"], "family": r["item"]["family"], "card": r.get("card"), "problems": r.get("problems", []),
                "revision": r["revision"], "updated": r["updated"], "sinks": r.get("sinks", [])[-5:]}

    def list(self, owner=None, source=None, status=None, limit=50) -> list:
        return [{"id": r["id"], "status": r["status"], "source": r["item"]["source"], "title": r["item"]["title"],
                 "family": r["item"]["family"], "updated": r["updated"]} for r in self.store.list(owner, source, status, limit)]
