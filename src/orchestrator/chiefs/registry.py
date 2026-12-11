"""Chief registry (Ali, 9 Dec 2026 15:34 Dubai): chiefs register themselves (family, task queue, capabilities, Kaneo user,
identity reference), keep themselves live with heartbeats and pull their dispatched work from a per-chief outbox.
A chief is healthy while its last heartbeat is younger than the configured TTL. One JSON document under an fcntl lock
(shared by the gateway processes and the workers) plus an append-only, hash-chained audit. Deregistered chiefs stay on
record; finished work keeps the last 200 entries per chief in the document and every event forever in the audit."""
from __future__ import annotations
import contextlib, datetime as dt, fcntl, json, os, pathlib, re, threading, time
from ..kaneo_assign import append_audit

CHIEF_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_.-]{0,40}$")
FAMILY_RE = re.compile(r"^[A-Z][A-Z0-9]{1,15}$")
KANEO_USER_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
IDENTITY_REF_RE = re.compile(r"^(keychain|vault|file|env):[a-z0-9A-Z][A-Za-z0-9._-]{0,80}$")
CAP_RE = re.compile(r"^[a-z0-9][a-z0-9_.:-]{0,79}$")
CARD_RE = re.compile(r"^[A-Za-z0-9]{1,16}-[0-9]{1,7}$")
HISTORY_MAX = 200


class RegistryError(ValueError):
    pass


def _iso(t):
    return dt.datetime.fromtimestamp(t, dt.timezone.utc).isoformat(timespec="seconds")


class ChiefRegistry:
    def __init__(self, root, ttl_s: int, clock=time.time):
        self.root, self.ttl_s, self.clock = pathlib.Path(root), int(ttl_s), clock
        self.doc_path = self.root / "chiefs.json"
        self.audit_path = self.root / "audit.jsonl"
        self._tl = threading.Lock()

    # ------------------------------------------------------------------ storage
    @contextlib.contextmanager
    def _tx(self, write=True):
        self.root.mkdir(parents=True, exist_ok=True)
        with self._tl, open(self.root / ".lock", "a+") as fh:
            fcntl.flock(fh, fcntl.LOCK_EX)
            try:
                doc = self._read()
                yield doc
                if write:
                    tmp = self.doc_path.with_suffix(".tmp")
                    tmp.write_text(json.dumps(doc, indent=1, sort_keys=True))
                    os.replace(tmp, self.doc_path)
            finally:
                fcntl.flock(fh, fcntl.LOCK_UN)

    def _read(self):
        if not self.doc_path.exists():
            return {"chiefs": {}, "outbox": {}, "history": {}}
        try:
            d = json.loads(self.doc_path.read_text())
        except ValueError as e:
            raise RegistryError(f"chief registry store is corrupt: {e}")   # never silently reset
        for k in ("chiefs", "outbox", "history"):
            d.setdefault(k, {})
        return d

    def _audit(self, event, by, **kw):
        append_audit(self.audit_path, {"event": event, "by": by, "at": _iso(self.clock()), **kw})

    def _view(self, rec):
        age = self.clock() - rec["last_heartbeat"]
        is_healthy = rec["status"] == "live" and age <= self.ttl_s
        eff = "deregistered" if rec["status"] == "deregistered" else ("live" if is_healthy else "stale")
        return {**rec, "healthy": is_healthy, "effective_status": eff, "heartbeat_age_s": round(age, 1),
                "last_heartbeat_at": _iso(rec["last_heartbeat"])}

    @staticmethod
    def _cid(chief_id):
        if not isinstance(chief_id, str) or not CHIEF_ID_RE.match(chief_id):
            raise RegistryError(f"bad chief id {chief_id!r}")
        return chief_id

    # ------------------------------------------------------------------ chiefs
    def register(self, chief_id, family, task_queue, capabilities, kaneo_user, identity_ref, by) -> dict:
        self._cid(chief_id)
        if not isinstance(family, str) or not FAMILY_RE.match(family):
            raise RegistryError("family must be an upper-case family code such as DEN")
        if task_queue != f"chief-{family.lower()}":
            raise RegistryError(f"task_queue must be chief-{family.lower()} for family {family}")
        if not isinstance(capabilities, list) or len(capabilities) > 50 or not all(isinstance(x, str) and CAP_RE.match(x) for x in capabilities):
            raise RegistryError("capabilities must be a list of at most 50 short lower-case names")
        if not isinstance(kaneo_user, str) or not KANEO_USER_RE.match(kaneo_user):
            raise RegistryError("kaneo_user must be a Kaneo user id")
        if not isinstance(identity_ref, str) or not IDENTITY_REF_RE.match(identity_ref):
            raise RegistryError("identity_ref must reference a vault entry (keychain:<name>, vault:<name>, file:<name> or env:<name>), never a token")
        now = self.clock()
        with self._tx() as d:
            old = d["chiefs"].get(chief_id) or {}
            rec = {"chief_id": chief_id, "family": family, "task_queue": task_queue, "capabilities": sorted(set(capabilities)),
                   "kaneo_user": kaneo_user, "identity_ref": identity_ref, "status": "live", "registered_at": old.get("registered_at", _iso(now)),
                   "last_heartbeat": now, "registrations": int(old.get("registrations", 0)) + 1}
            d["chiefs"][chief_id] = rec
        self._audit("register", by, chief_id=chief_id, family=family, task_queue=task_queue)
        return self._view(rec)

    def heartbeat(self, chief_id, by) -> dict:
        self._cid(chief_id)
        with self._tx() as d:
            rec = d["chiefs"].get(chief_id)
            if not rec or rec["status"] != "live":
                raise RegistryError(f"chief {chief_id} is not registered (register_chief first)")
            rec["last_heartbeat"] = self.clock()
        self._audit("heartbeat", by, chief_id=chief_id)
        return self._view(rec)

    def deregister(self, chief_id, by) -> dict:
        self._cid(chief_id)
        with self._tx() as d:
            rec = d["chiefs"].get(chief_id)
            if not rec:
                raise RegistryError(f"chief {chief_id} is not registered")
            rec["status"] = "deregistered"
        self._audit("deregister", by, chief_id=chief_id)
        return self._view(rec)

    def get(self, chief_id) -> dict | None:
        with self._tx(write=False) as d:
            rec = d["chiefs"].get(chief_id)
        return self._view(rec) if rec else None

    def list(self, family=None) -> list:
        with self._tx(write=False) as d:
            recs = list(d["chiefs"].values())
        return [self._view(r) for r in sorted(recs, key=lambda r: r["chief_id"]) if family is None or r["family"] == family]

    def healthy(self, chief_id) -> bool:
        r = self.get(chief_id)
        return bool(r and r["healthy"])

    def select(self, family) -> dict | None:
        live = [r for r in self.list(family) if r["healthy"]]
        return max(live, key=lambda r: r["last_heartbeat"]) if live else None

    # ------------------------------------------------------------------ outbox (pull-based work)
    def enqueue_work(self, chief_id, work: dict) -> dict:
        self._cid(chief_id)
        if not isinstance(work, dict) or not CARD_RE.match(str(work.get("card_key", ""))) or not work.get("workflow_id"):
            raise RegistryError("work needs a card_key and a workflow_id")
        with self._tx() as d:
            if chief_id not in d["chiefs"]:
                raise RegistryError(f"chief {chief_id} is not registered")
            box = [w for w in d["outbox"].get(chief_id, []) if w["card_key"] != work["card_key"]]
            rec = {**work, "state": "dispatched", "dispatched_at": _iso(self.clock())}
            box.append(rec)
            d["outbox"][chief_id] = box
        self._audit("dispatch", "orchestrator", chief_id=chief_id, card=work["card_key"], workflow_id=work["workflow_id"])
        return rec

    def next_work(self, chief_id) -> dict | None:
        with self._tx() as d:
            for w in d["outbox"].get(chief_id, []):
                if w["state"] == "dispatched":
                    w["state"], w["taken_at"] = "taken", _iso(self.clock())
                    picked = dict(w)
                    break
            else:
                return None
        self._audit("next_work", f"chief:{chief_id}", chief_id=chief_id, card=picked["card_key"])
        return picked

    def work_for(self, chief_id, card_key) -> dict | None:
        with self._tx(write=False) as d:
            return next((dict(w) for w in d["outbox"].get(chief_id, []) if w["card_key"] == card_key), None)

    def finish_work(self, chief_id, card_key, state) -> dict:
        with self._tx() as d:
            box = d["outbox"].get(chief_id, [])
            w = next((x for x in box if x["card_key"] == card_key), None)
            if w is None:
                raise RegistryError(f"no work {card_key} for chief {chief_id}")
            d["outbox"][chief_id] = [x for x in box if x is not w]
            w = {**w, "state": state, "finished_at": _iso(self.clock())}
            d["history"][chief_id] = (d["history"].get(chief_id, []) + [w])[-HISTORY_MAX:]
        self._audit("finish_work", "orchestrator", chief_id=chief_id, card=card_key, state=state)
        return w

    def history(self, chief_id) -> list:
        with self._tx(write=False) as d:
            return list(d["history"].get(chief_id, []))

    def sweep_stale(self, requeue_wait_s: int = 300) -> dict:
        """Detect live chiefs whose heartbeat exceeded TTL and requeue stalled outbox items past requeue_wait_s."""
        now = self.clock()
        stale_chiefs: list[str] = []
        requeued: list[dict] = []
        with self._tx() as d:
            for cid, rec in sorted(d["chiefs"].items()):
                if rec.get("status") != "live":
                    continue
                if (now - float(rec["last_heartbeat"])) <= self.ttl_s:
                    continue
                stale_chiefs.append(cid)
                for item in d["outbox"].get(cid, []):
                    if item.get("state") not in ("dispatched", "taken"):
                        continue
                    ts_raw = item.get("taken_at") or item.get("dispatched_at")
                    elapsed = requeue_wait_s
                    if ts_raw:
                        try:
                            elapsed = now - dt.datetime.fromisoformat(str(ts_raw)).timestamp()
                        except ValueError:
                            elapsed = requeue_wait_s
                    if elapsed >= requeue_wait_s:
                        item["state"] = "requeued"
                        item["requeued_at"] = _iso(now)
                        item["requeue_reason"] = "chief_heartbeat_stale"
                        requeued.append({"chief_id": cid, "card_key": item["card_key"], "workflow_id": item["workflow_id"]})
        for cid in stale_chiefs:
            self._audit("stale_detected", "orchestrator", chief_id=cid)
        for rq in requeued:
            self._audit("work_requeued", "orchestrator", chief_id=rq["chief_id"], card=rq["card_key"], workflow_id=rq["workflow_id"])
        return {"stale_chiefs": stale_chiefs, "requeued": requeued}


def from_config(c, clock=time.time) -> ChiefRegistry:
    ch = c["chiefs"]
    return ChiefRegistry(pathlib.Path(os.path.expanduser(ch["store_dir"])), ttl_s=ch["heartbeat_ttl_s"], clock=clock)
