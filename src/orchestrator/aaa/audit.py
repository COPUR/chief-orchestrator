"""Append-only, hash-chained audit trail for authentication, authorisation and credential use.
row_hash = sha256(prev_hash || body), body = canonical JSON of the event (same formula in Postgres).
Secrets never enter: every string is redacted, credentials are stored only as SHA-256 fingerprints of their id."""
import datetime, fcntl, hashlib, json, pathlib, re, socket, subprocess, uuid
from orchestrator.aaa import identity as I
from orchestrator.aaa.redact import redact, redact_obj

SOURCES = ("keycloak", "keychain", "github", "temporal", "dashboard")
DECISIONS = ("allow", "deny")
FP = re.compile(r"^sha256:[0-9a-f]{64}$")
FIELDS = ("event_id", "ts", "actor_type", "actor_id", "on_behalf_of", "credential_id", "credential_fingerprint",
          "auth_method", "action", "resource", "decision", "reason", "source", "trace_id", "client_ip", "host", "metadata")


class AuditError(RuntimeError):
    pass


def fingerprint(value) -> str:
    return "sha256:" + hashlib.sha256(str(value).encode()).hexdigest()


def now():
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _s(v, n=512):
    return None if v is None else redact(v)[:n]


def build_event(*, actor_type, actor_id, action, resource, decision, source, on_behalf_of=None, credential_id=None,
                credential_fingerprint=None, auth_method=None, reason=None, trace_id=None, client_ip=None, host=None,
                metadata=None, ts=None, event_id=None, metadata_max_bytes=2048):
    if actor_type not in I.ACTOR_TYPES:
        raise AuditError(f"bad actor_type {actor_type!r}")
    if decision not in DECISIONS:
        raise AuditError(f"bad decision {decision!r}")
    if source not in SOURCES:
        raise AuditError(f"bad source {source!r}")
    if not actor_id or not action or not resource:
        raise AuditError("actor_id, action and resource are required")
    if credential_fingerprint is not None and not FP.match(credential_fingerprint):
        raise AuditError("credential_fingerprint must be sha256:<hex> (never a raw credential)")
    md = redact_obj(metadata or {})
    if len(json.dumps(md, sort_keys=True)) > metadata_max_bytes:
        md = {"truncated": True}
    return {"event_id": event_id or str(uuid.uuid4()), "ts": ts or now(), "actor_type": actor_type,
            "actor_id": _s(actor_id, 200), "on_behalf_of": _s(on_behalf_of, 200), "credential_id": _s(credential_id, 200),
            "credential_fingerprint": credential_fingerprint, "auth_method": _s(auth_method, 64), "action": _s(action, 200),
            "resource": _s(resource, 300), "decision": decision, "reason": _s(reason, 500), "source": source,
            "trace_id": _s(trace_id, 128), "client_ip": _s(client_ip, 64), "host": _s(host, 128), "metadata": md}


def canonical(e) -> str:
    return json.dumps({k: e.get(k) for k in FIELDS}, sort_keys=True, separators=(",", ":"), ensure_ascii=True)


def chain_hash(prev, body) -> str:
    return hashlib.sha256((prev + body).encode()).hexdigest()


def verify(rows, anchor="") -> dict:
    prev = anchor or ""
    for n, r in enumerate(rows, 1):
        if r["prev_hash"] != prev:
            return {"ok": False, "count": len(rows), "broken_at": n, "reason": "prev_hash does not link"}
        if chain_hash(prev, r["body"]) != r["row_hash"]:
            return {"ok": False, "count": len(rows), "broken_at": n, "reason": "row_hash mismatch (body altered)"}
        prev = r["row_hash"]
    return {"ok": True, "count": len(rows), "head": prev}


class FileStore:
    """JSONL store (tests / offline). Append-only API: there is no update or delete method."""

    def __init__(self, path):
        self.path = pathlib.Path(path)

    def rows(self):
        if not self.path.exists():
            return []
        return [json.loads(l) for l in self.path.read_text().splitlines() if l.strip()]

    def append(self, e):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        body = canonical(e)
        with open(self.path, "a+") as f:
            fcntl.flock(f, fcntl.LOCK_EX)
            f.seek(0)
            lines = [l for l in f.read().splitlines() if l.strip()]
            last = json.loads(lines[-1]) if lines else {"seq": 0, "row_hash": ""}
            row = {"seq": last["seq"] + 1, "prev_hash": last["row_hash"], "row_hash": chain_hash(last["row_hash"], body),
                   "body": body}
            f.write(json.dumps(row) + "\n")
        return {"seq": row["seq"], "row_hash": row["row_hash"]}

    def verify(self):
        return verify(self.rows())


class PgStore:
    """iam_audit on the existing Kaneo Postgres via `docker exec psql` as the INSERT/SELECT-only writer role.
    Values travel only as the psql variable :'body'; typed columns are derived from it inside SQL."""

    def __init__(self, c):
        a = c["audit"]
        self.container, self.db, self.user, self.schema = a["container"], a["database"], a["writer_role"], a["schema"]

    def _psql(self, args, sql, timeout=60):
        cmd = ["docker", "exec", "-i", self.container, "psql", "-X", "-q", "-v", "ON_ERROR_STOP=1", "-U", self.user,
               "-d", self.db, "-At", "-F", "\x1f", *args]
        try:
            p = subprocess.run(cmd, input=sql, text=True, capture_output=True, timeout=timeout)
        except (OSError, subprocess.TimeoutExpired) as ex:
            raise AuditError(f"psql unavailable: {type(ex).__name__}")
        if p.returncode != 0:
            raise AuditError("psql failed: " + redact(p.stderr.strip()[-300:]))
        return p.stdout

    def append(self, e):
        s = self.schema
        sql = f"""begin;
select pg_advisory_xact_lock(hashtext('iam_audit.' || '{s}'));
with b as (select (:'body')::jsonb j, :'body'::text t),
 prev as (select coalesce((select row_hash from {s}.events order by seq desc limit 1),
                          (select anchor_hash from {s}.chain_anchor where id = 1), '') h)
insert into {s}.events(event_id, ts, actor_type, actor_id, on_behalf_of, credential_id, credential_fingerprint, auth_method,
  action, resource, decision, reason, source, trace_id, client_ip, host, metadata, prev_hash, row_hash, body)
select (j->>'event_id')::uuid, (j->>'ts')::timestamptz, j->>'actor_type', j->>'actor_id', j->>'on_behalf_of',
  j->>'credential_id', j->>'credential_fingerprint', j->>'auth_method', j->>'action', j->>'resource', j->>'decision',
  j->>'reason', j->>'source', j->>'trace_id', j->>'client_ip', j->>'host', j->'metadata', prev.h,
  encode(sha256(convert_to(prev.h || b.t, 'UTF8')), 'hex'), b.t
from b, prev returning seq, row_hash;
commit;"""
        out = self._psql(["-v", f"body={canonical(e)}"], sql)
        seq, h = [l for l in out.splitlines() if "\x1f" in l][-1].split("\x1f")
        return {"seq": int(seq), "row_hash": h}

    def rows(self):
        out = self._psql([], f"select seq, prev_hash, row_hash, body from {self.schema}.events order by seq;")
        res = []
        for l in out.splitlines():
            if l:
                seq, p, h, b = l.split("\x1f", 3)
                res.append({"seq": int(seq), "prev_hash": p, "row_hash": h, "body": b})
        return res

    def verify(self):
        s = self.schema
        a = self._psql([], f"select coalesce(anchor_hash,''), coalesce(purged_through_seq,0) from {s}.chain_anchor where id=1;").strip()
        anchor, anchor_seq = (a.split("\x1f") if a else ("", "0"))
        v = verify(self.rows(), anchor=anchor)
        bad = self._psql([], f"""select count(*) from {s}.events where
          actor_id is distinct from body::jsonb->>'actor_id' or action is distinct from body::jsonb->>'action'
          or resource is distinct from body::jsonb->>'resource' or decision is distinct from body::jsonb->>'decision'
          or source is distinct from body::jsonb->>'source'
          or credential_fingerprint is distinct from body::jsonb->>'credential_fingerprint';""").strip()
        v["columns_consistent"] = bad == "0"
        v["anchor_seq"] = int(anchor_seq)
        if not v["columns_consistent"]:
            v["ok"] = False
        return v


def store(c):
    return FileStore(c["audit"]["file_path"]) if c["audit"]["store"] == "file" else PgStore(c)


def record(*, action, resource, decision, source, identity=None, actor_id=None, actor_type=None, on_behalf_of=None,
           credential_id=None, credential_fingerprint=None, auth_method=None, reason=None, trace_id=None,
           client_ip=None, host=None, metadata=None, ts=None, store=None):
    """THE audit entry point. Actor defaults to the explicit identity, else the current identity context."""
    from orchestrator.aaa import settings
    c = settings.cfg()
    ident = identity or I.current()
    if ident is not None:
        actor_id = actor_id or ident.client_id
        actor_type = actor_type or ident.actor_type
        on_behalf_of = on_behalf_of or ident.on_behalf_of
        credential_id = credential_id or ident.credential_id
        auth_method = auth_method or ident.auth_method
    if not actor_id or not actor_type:
        raise AuditError("no actor: pass identity= or run inside identity.acting_as(...)")
    if credential_fingerprint is None and credential_id is not None:
        credential_fingerprint = fingerprint(credential_id)
    e = build_event(actor_type=actor_type, actor_id=actor_id, action=action, resource=resource, decision=decision,
                    source=source, on_behalf_of=on_behalf_of, credential_id=credential_id,
                    credential_fingerprint=credential_fingerprint, auth_method=auth_method, reason=reason,
                    trace_id=trace_id, client_ip=client_ip, host=host or socket.gethostname(), metadata=metadata,
                    ts=ts, metadata_max_bytes=c["audit"]["metadata_max_bytes"])
    st = store if store is not None else globals()["store"](c)
    return st.append(e)
