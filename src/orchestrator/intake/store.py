"""Intake store: one JSON document per work item (atomic replace) plus an append-only, hash-chained audit log. Shared by
the worker, the web GUI, the MCP server and the webhook receiver (fcntl lock across processes). Nothing is ever deleted."""
from __future__ import annotations
import contextlib, datetime as dt, fcntl, hashlib, json, os, pathlib, re, threading
from ..mask import mask

ID_RE = re.compile(r"^wi-[0-9a-f]{16}$")
STATUSES = ("received", "needs_refinement", "ready", "card_linked", "handed_off", "duplicate", "rejected")


def now():
    return dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")


def mask_obj(o):
    """Mask every string inside a JSON-able structure (masking the dumped JSON could swallow quotes)."""
    if isinstance(o, str):
        return mask(o)
    if isinstance(o, dict):
        return {str(k): mask_obj(v) for k, v in o.items()}
    if isinstance(o, (list, tuple)):
        return [mask_obj(v) for v in o]
    return o if isinstance(o, (int, float, bool)) or o is None else mask(str(o))


class StoreError(KeyError):
    pass


class IntakeStore:
    def __init__(self, root):
        self.root = pathlib.Path(root)
        self.items = self.root / "items"
        self._tl = threading.Lock()

    @contextlib.contextmanager
    def _lock(self):
        self.items.mkdir(parents=True, exist_ok=True)
        with self._tl, open(self.root / ".lock", "a+") as fh:
            fcntl.flock(fh, fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(fh, fcntl.LOCK_UN)

    def _path(self, wid):
        if not ID_RE.match(str(wid)):
            raise StoreError(f"bad work item id {wid!r}")
        return self.items / f"{wid}.json"

    def _write(self, rec):
        p = self._path(rec["id"]); tmp = p.with_suffix(".tmp")
        tmp.write_text(json.dumps(rec, indent=1, sort_keys=True, default=str))
        os.replace(tmp, p)

    def _last_hash(self, f):
        last = "0" * 64
        if f.exists():
            for line in f.read_text().splitlines():
                if line.strip():
                    last = json.loads(line)["hash"]
        return last

    def audit(self, event: str, **kw):
        f = self.root / "audit.jsonl"
        self.root.mkdir(parents=True, exist_ok=True)
        rec = {"ts": now(), "event": event, **mask_obj(kw)}
        rec["prev"] = self._last_hash(f)
        rec["hash"] = hashlib.sha256((rec["prev"] + json.dumps({k: v for k, v in rec.items() if k != "hash"}, sort_keys=True)).encode()).hexdigest()
        with open(f, "a") as fh:
            fh.write(json.dumps(rec, sort_keys=True) + "\n")
        return rec

    def verify_audit(self) -> bool:
        f = self.root / "audit.jsonl"; prev = "0" * 64
        if not f.exists():
            return True
        for line in f.read_text().splitlines():
            if not line.strip():
                continue
            r = json.loads(line)
            if r["prev"] != prev:
                return False
            h = hashlib.sha256((prev + json.dumps({k: v for k, v in r.items() if k != "hash"}, sort_keys=True)).encode()).hexdigest()
            if h != r["hash"]:
                return False
            prev = r["hash"]
        return True

    def get(self, wid):
        p = self._path(wid)
        if not p.exists():
            raise StoreError(wid)
        return json.loads(p.read_text())

    def upsert(self, item: dict, owner: str, status="received") -> tuple:
        """created | updated | duplicate (same idempotency key: nothing changes)."""
        with self._lock():
            p = self._path(item["id"])
            if p.exists():
                rec = json.loads(p.read_text())
                if rec["idempotency_key"] == item["idempotency_key"]:
                    self.audit("duplicate", id=item["id"], key=item["idempotency_key"][:16], actor=owner)
                    return rec, "duplicate"
                rec["history"].append({"ts": now(), "revision": rec["revision"], "key": rec["idempotency_key"], "status": rec["status"]})
                rec.update(item=item, idempotency_key=item["idempotency_key"], revision=rec["revision"] + 1, status=status, updated=now())
                outcome = "updated"
            else:
                rec = {"id": item["id"], "item": item, "idempotency_key": item["idempotency_key"], "revision": 1, "status": status,
                       "owner": owner, "card": None, "problems": [], "history": [], "created": now(), "updated": now(), "sinks": []}
                outcome = "created"
            self._write(rec)
            self.audit(outcome, id=item["id"], key=item["idempotency_key"][:16], source=item["source"], actor=owner)
            return rec, outcome

    def update(self, wid, **fields):
        if "status" in fields and fields["status"] not in STATUSES:
            raise StoreError(f"unknown status {fields['status']}")
        with self._lock():
            rec = self.get(wid)
            if "status" in fields and fields["status"] != rec["status"]:
                rec["history"].append({"ts": now(), "revision": rec["revision"], "status": rec["status"]})
            sink = fields.pop("sink", None)
            if sink:
                rec.setdefault("sinks", []).append({"ts": now(), **sink})
            rec.update(fields); rec["updated"] = now()
            self._write(rec)
            self.audit("update", id=wid, fields=sorted(fields) + (["sink"] if sink else []), status=rec["status"])
            return rec

    def all(self):
        if not self.items.exists():
            return []
        return [json.loads(p.read_text()) for p in sorted(self.items.glob("wi-*.json"))]

    def list(self, owner=None, source=None, status=None, limit=50):
        rows = [r for r in self.all() if (owner is None or r["owner"] == owner) and (source is None or r["item"]["source"] == source)
                and (status is None or r["status"] == status)]
        rows.sort(key=lambda r: r["updated"], reverse=True)
        return rows[:max(1, min(int(limit), 500))]

    def find_card(self, source, source_id):
        for r in self.all():
            if r["item"]["source"] == source and r["item"]["source_id"] == source_id and r.get("card"):
                return r["card"]
        return None

    def cursor(self, source):
        f = self.root / "cursors.json"
        return json.loads(f.read_text()).get(source) if f.exists() else None

    def set_cursor(self, source, value):
        with self._lock():
            f = self.root / "cursors.json"
            d = json.loads(f.read_text()) if f.exists() else {}
            d[source] = value
            tmp = f.with_suffix(".tmp"); tmp.write_text(json.dumps(d, sort_keys=True)); os.replace(tmp, f)
            self.audit("cursor", source=source)
