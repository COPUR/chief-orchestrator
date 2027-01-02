"""Chief registry (the owner, 9 Dec 2026 15:34): chiefs register themselves (family, task queue, capabilities, Kaneo user,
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
PROVIDER_RE = re.compile(r"^[a-z0-9][a-z0-9_.-]{0,39}$")
MODEL_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/@-]{0,79}$")
VERSION_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/-]{0,39}$")
ENTITY_TYPES = ("chief", "agent")
AI_MODEL_MAX = 32
AI_MODEL_KEYS = frozenset({"provider", "model", "version"})
HISTORY_MAX = 200


class RegistryError(ValueError):
    pass


def _iso(t):
    return dt.datetime.fromtimestamp(t, dt.timezone.utc).isoformat(timespec="seconds")


def _validate_entity_type(entity_type) -> str:
    if not isinstance(entity_type, str) or entity_type not in ENTITY_TYPES:
        raise RegistryError(f"entity_type must be one of {ENTITY_TYPES}")
    return entity_type


def _validate_ai_models(ai_models) -> list[dict]:
    if not isinstance(ai_models, list) or len(ai_models) > AI_MODEL_MAX:
        raise RegistryError(f"ai_models must be a list of at most {AI_MODEL_MAX} entries")
    seen: set[tuple[str, str, str]] = set()
    cleaned: list[dict] = []
    for item in ai_models:
        if not isinstance(item, dict) or set(item.keys()) != AI_MODEL_KEYS:
            raise RegistryError("each ai_models entry must have exact keys provider, model, version")
        provider, model, version = item["provider"], item["model"], item["version"]
        if not isinstance(provider, str) or not PROVIDER_RE.match(provider):
            raise RegistryError(f"bad ai_models provider {provider!r}")
        if not isinstance(model, str) or not MODEL_RE.match(model):
            raise RegistryError(f"bad ai_models model {model!r}")
        if not isinstance(version, str) or not VERSION_RE.match(version):
            raise RegistryError(f"bad ai_models version {version!r}")
        key = (provider, model, version)
        if key not in seen:
            seen.add(key)
            cleaned.append({"provider": provider, "model": model, "version": version})
    return sorted(cleaned, key=lambda m: (m["provider"], m["model"], m["version"]))


class ChiefRegistry:
    def __init__(self, root, ttl_s: int, clock=time.time, *, default_limit: int = 100, max_limit: int = 500,
                 ai_inventory_enabled: bool = True, on_metric=None):
        self.root, self.ttl_s, self.clock = pathlib.Path(root), int(ttl_s), clock
        self.default_limit = int(default_limit)
        self.max_limit = int(max_limit)
        self.ai_inventory_enabled = bool(ai_inventory_enabled)
        self.on_metric = on_metric
        self.doc_path = self.root / "chiefs.json"
        self.audit_path = self.root / "audit.jsonl"
        self._tl = threading.Lock()
        self._metrics = {"calls": 0, "errors": 0, "io_reads": 0, "io_writes": 0, "audit_writes": 0,
                         "last_latency_ms": 0.0, "max_latency_ms": 0.0}

    def metrics_snapshot(self) -> dict:
        with self._tl:
            return dict(self._metrics)

    def _record_metric(self, op: str, t0: float, io_reads: int = 0, io_writes: int = 0,
                       audit_writes: int = 0, error: bool = False) -> None:
        latency_ms = round((time.perf_counter() - t0) * 1000.0, 3)
        with self._tl:
            self._metrics["calls"] += 1
            if error:
                self._metrics["errors"] += 1
            self._metrics["io_reads"] += io_reads
            self._metrics["io_writes"] += io_writes
            self._metrics["audit_writes"] += audit_writes
            self._metrics["last_latency_ms"] = latency_ms
            if latency_ms > self._metrics["max_latency_ms"]:
                self._metrics["max_latency_ms"] = latency_ms
        if self.on_metric is not None:
            self.on_metric({"op": op, "latency_ms": latency_ms, "io_reads": io_reads, "io_writes": io_writes,
                            "audit_writes": audit_writes, "error": error})

    def _validate_page(self, limit, offset) -> tuple[int, int]:
        eff_limit = self.default_limit if limit is None else limit
        if type(eff_limit) is not int or eff_limit < 1 or eff_limit > self.max_limit:
            raise RegistryError(f"limit must be an integer between 1 and {self.max_limit}")
        if type(offset) is not int or offset < 0:
            raise RegistryError("offset must be an integer >= 0")
        return eff_limit, offset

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
        return {**rec, "entity_type": rec.get("entity_type", "chief"), "ai_models": list(rec.get("ai_models", [])),
                "healthy": rec["status"] == "live" and age <= self.ttl_s, "heartbeat_age_s": round(age, 1),
                "last_heartbeat_at": _iso(rec["last_heartbeat"])}

    @staticmethod
    def _cid(chief_id):
        if not isinstance(chief_id, str) or not CHIEF_ID_RE.match(chief_id):
            raise RegistryError(f"bad chief id {chief_id!r}")
        return chief_id

    # ------------------------------------------------------------------ chiefs
    def register(self, chief_id, family, task_queue, capabilities, kaneo_user, identity_ref, by,
                 ai_models=None, entity_type="chief") -> dict:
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
        etype = _validate_entity_type(entity_type)
        validated_models = _validate_ai_models(ai_models) if ai_models is not None else None
        now = self.clock()
        with self._tx() as d:
            old = d["chiefs"].get(chief_id) or {}
            models = validated_models if validated_models is not None else list(old.get("ai_models", []))
            rec = {"chief_id": chief_id, "family": family, "task_queue": task_queue, "capabilities": sorted(set(capabilities)),
                   "kaneo_user": kaneo_user, "identity_ref": identity_ref, "entity_type": etype, "ai_models": models,
                   "status": "live", "registered_at": old.get("registered_at", _iso(now)),
                   "last_heartbeat": now, "registrations": int(old.get("registrations", 0)) + 1}
            d["chiefs"][chief_id] = rec
        self._audit("register", by, chief_id=chief_id, family=family, task_queue=task_queue)
        return self._view(rec)

    def heartbeat(self, chief_id, by, ai_models=None) -> dict:
        t0 = time.perf_counter()
        reads = writes = audits = 0
        try:
            self._cid(chief_id)
            validated_models = _validate_ai_models(ai_models) if ai_models is not None else None
            changed = False
            with self._tx() as d:
                reads = 1
                rec = d["chiefs"].get(chief_id)
                if not rec or rec["status"] != "live":
                    raise RegistryError(f"chief {chief_id} is not registered (register_chief first)")
                rec["last_heartbeat"] = self.clock()
                if validated_models is not None and list(rec.get("ai_models", [])) != validated_models:
                    rec["ai_models"] = validated_models
                    changed = True
                writes = 1
            extra = {"ai_models_updated": True, "ai_models_count": len(validated_models)} if changed else {}
            self._audit("heartbeat", by, chief_id=chief_id, **extra)
            audits = 1
            self._record_metric("heartbeat", t0, io_reads=reads, io_writes=writes, audit_writes=audits)
            return self._view(rec)
        except Exception:
            self._record_metric("heartbeat", t0, io_reads=reads, io_writes=writes, audit_writes=audits, error=True)
            raise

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

    def list(self, family=None, limit=None, offset=0) -> list:
        t0 = time.perf_counter()
        reads = 0
        try:
            eff_limit, eff_offset = self._validate_page(limit, offset)
            with self._tx(write=False) as d:
                reads = 1
                recs = list(d["chiefs"].values())
            items = [self._view(r) for r in sorted(recs, key=lambda r: r["chief_id"]) if family is None or r["family"] == family]
            self._record_metric("list", t0, io_reads=reads)
            return items[eff_offset : eff_offset + eff_limit]
        except Exception:
            self._record_metric("list", t0, io_reads=reads, error=True)
            raise

    def healthy(self, chief_id) -> bool:
        r = self.get(chief_id)
        return bool(r and r["healthy"])

    def select(self, family) -> dict | None:
        live = [r for r in self.list(family) if r["healthy"]]
        return max(live, key=lambda r: r["last_heartbeat"]) if live else None

    def _disabled_inventory(self, eff_limit: int, eff_offset: int) -> dict:
        return {
            "enabled": False,
            "entries": [],
            "returned": 0,
            "limit": eff_limit,
            "offset": eff_offset,
            "has_more": False,
            "next_offset": None,
            "providers_summary": {},
            "total_registered": 0,
            "with_ai_models": 0,
            "agents_with_ai_provider_and_model_listed_pct": 100.0,
            "generated_at": _iso(self.clock()),
        }

    def _build_inventory(self, recs: list, *, eff_limit: int, eff_offset: int) -> dict:
        all_entries = []
        providers_summary: dict[str, int] = {}
        with_models = 0
        for r in recs:
            models = list(r.get("ai_models", []))
            providers = sorted({m["provider"] for m in models})
            if models:
                with_models += 1
            for p in providers:
                providers_summary[p] = providers_summary.get(p, 0) + 1
            all_entries.append({
                "chief_id": r["chief_id"],
                "family": r["family"],
                "entity_type": r.get("entity_type", "chief"),
                "status": r["status"],
                "healthy": r["healthy"],
                "ai_models": models,
                "providers": providers,
                "last_heartbeat_at": r["last_heartbeat_at"],
            })
        total = len(all_entries)
        pct = round((with_models / total) * 100.0, 2) if total else 100.0
        page = all_entries[eff_offset : eff_offset + eff_limit]
        has_more = (eff_offset + len(page)) < total
        return {
            "enabled": True,
            "entries": page,
            "returned": len(page),
            "limit": eff_limit,
            "offset": eff_offset,
            "has_more": has_more,
            "next_offset": (eff_offset + len(page)) if has_more else None,
            "providers_summary": dict(sorted(providers_summary.items())),
            "total_registered": total,
            "with_ai_models": with_models,
            "agents_with_ai_provider_and_model_listed_pct": pct,
            "generated_at": _iso(self.clock()),
        }

    def ai_inventory(self, family=None, include_deregistered=False, limit=None, offset=0) -> dict:
        t0 = time.perf_counter()
        reads = 0
        try:
            eff_limit, eff_offset = self._validate_page(limit, offset)
            if not self.ai_inventory_enabled:
                out = self._disabled_inventory(eff_limit, eff_offset)
                self._record_metric("ai_inventory", t0, io_reads=0)
                return out
            with self._tx(write=False) as d:
                reads = 1
                raw = list(d["chiefs"].values())
            recs = [self._view(r) for r in sorted(raw, key=lambda r: r["chief_id"])
                    if (family is None or r["family"] == family) and (include_deregistered or r["status"] == "live")]
            out = self._build_inventory(recs, eff_limit=eff_limit, eff_offset=eff_offset)
            self._record_metric("ai_inventory", t0, io_reads=reads)
            return out
        except Exception:
            self._record_metric("ai_inventory", t0, io_reads=reads, error=True)
            raise

    def list_and_inventory(self, family=None, include_deregistered=False, include_ai_inventory=False,
                           limit=None, offset=0, ai_enabled=None) -> tuple[list, dict | None, int, int]:
        t0 = time.perf_counter()
        reads = 0
        try:
            eff_limit, eff_offset = self._validate_page(limit, offset)
            with self._tx(write=False) as d:
                reads = 1
                raw = list(d["chiefs"].values())
            views = [self._view(r) for r in sorted(raw, key=lambda r: r["chief_id"])
                     if family is None or r["family"] == family]
            chiefs_page = views[eff_offset : eff_offset + eff_limit]
            inv = None
            if include_ai_inventory:
                inv_on = self.ai_inventory_enabled if ai_enabled is None else bool(ai_enabled)
                if not inv_on:
                    inv = self._disabled_inventory(eff_limit, eff_offset)
                else:
                    inv_recs = [r for r in views if include_deregistered or r["status"] == "live"]
                    inv = self._build_inventory(inv_recs, eff_limit=eff_limit, eff_offset=eff_offset)
            self._record_metric("list_and_inventory", t0, io_reads=reads)
            return chiefs_page, inv, len(views), eff_limit
        except Exception:
            self._record_metric("list_and_inventory", t0, io_reads=reads, error=True)
            raise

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


def from_config(c, clock=time.time, on_metric=None) -> ChiefRegistry:
    ch = c["chiefs"]
    ai = ch.get("ai_inventory") or {}
    return ChiefRegistry(
        pathlib.Path(os.path.expanduser(ch["store_dir"])),
        ttl_s=ch["heartbeat_ttl_s"],
        clock=clock,
        default_limit=ai.get("default_limit", 100),
        max_limit=ai.get("max_limit", 500),
        ai_inventory_enabled=ai.get("enabled", True),
        on_metric=on_metric,
    )


def main(argv=None, env=None, out=None) -> int:
    import argparse
    import sys
    from .. import config as C

    ap = argparse.ArgumentParser(description="Generate live AI provider and model inventory per agent and chief")
    ap.add_argument("--family", default=None)
    ap.add_argument("--include-deregistered", action="store_true")
    ap.add_argument("--limit", type=int, default=None)
    ap.add_argument("--offset", type=int, default=0)
    ns = ap.parse_args(argv)
    e = dict(os.environ) if env is None else env
    c = C.load(env=e)
    inv = from_config(c).ai_inventory(family=ns.family, include_deregistered=ns.include_deregistered,
                                       limit=ns.limit, offset=ns.offset)
    dest = out or sys.stdout
    dest.write(json.dumps(inv, indent=2, sort_keys=True) + "\n")
    return 0


if __name__ == "__main__":
    import sys

    sys.exit(main())
