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
        self._cid(chief_id)
        validated_models = _validate_ai_models(ai_models) if ai_models is not None else None
        changed = False
        with self._tx() as d:
            rec = d["chiefs"].get(chief_id)
            if not rec or rec["status"] != "live":
                raise RegistryError(f"chief {chief_id} is not registered (register_chief first)")
            rec["last_heartbeat"] = self.clock()
            if validated_models is not None and list(rec.get("ai_models", [])) != validated_models:
                rec["ai_models"] = validated_models
                changed = True
        self._audit("heartbeat", by, chief_id=chief_id)
        if changed:
            self._audit("ai_models_updated", by, chief_id=chief_id, count=len(validated_models))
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

    def ai_inventory(self, family=None, include_deregistered=False) -> dict:
        recs = [r for r in self.list(family) if include_deregistered or r["status"] == "live"]
        entries = []
        providers_summary: dict[str, int] = {}
        with_models = 0
        for r in recs:
            models = list(r.get("ai_models", []))
            providers = sorted({m["provider"] for m in models})
            if models:
                with_models += 1
            for p in providers:
                providers_summary[p] = providers_summary.get(p, 0) + 1
            entries.append({
                "chief_id": r["chief_id"],
                "family": r["family"],
                "entity_type": r.get("entity_type", "chief"),
                "status": r["status"],
                "healthy": r["healthy"],
                "ai_models": models,
                "providers": providers,
                "last_heartbeat_at": r["last_heartbeat_at"],
            })
        total = len(entries)
        pct = round((with_models / total) * 100.0, 2) if total else 100.0
        return {
            "entries": entries,
            "providers_summary": dict(sorted(providers_summary.items())),
            "total_registered": total,
            "with_ai_models": with_models,
            "agents_with_ai_provider_and_model_listed_pct": pct,
            "generated_at": _iso(self.clock()),
        }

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


def from_config(c, clock=time.time) -> ChiefRegistry:
    ch = c["chiefs"]
    return ChiefRegistry(pathlib.Path(os.path.expanduser(ch["store_dir"])), ttl_s=ch["heartbeat_ttl_s"], clock=clock)


def main(argv=None, env=None, out=None) -> int:
    import argparse
    import sys
    from .. import config as C

    ap = argparse.ArgumentParser(description="Generate live AI provider and model inventory per agent and chief")
    ap.add_argument("--family", default=None)
    ap.add_argument("--include-deregistered", action="store_true")
    ns = ap.parse_args(argv)
    e = dict(os.environ) if env is None else env
    c = C.load(env=e)
    inv = from_config(c).ai_inventory(family=ns.family, include_deregistered=ns.include_deregistered)
    dest = out or sys.stdout
    dest.write(json.dumps(inv, indent=2, sort_keys=True) + "\n")
    return 0


if __name__ == "__main__":
    import sys

    sys.exit(main())
