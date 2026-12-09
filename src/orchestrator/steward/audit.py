"""Artifact Steward audit store: append-only and hash-chained (same pattern as iam_audit and the release log).
row_hash = sha256(prev_hash || body); body = canonical JSON. Postgres rejects UPDATE/DELETE with a trigger.
Every plan, delete, refusal, failure, unknown flag and needs-Ali record lands here."""
from __future__ import annotations
import datetime as dt, fcntl, hashlib, json, pathlib, re, subprocess
from ..mask import mask

ACTIONS = ("plan", "delete", "refuse", "fail", "flag_unknown", "needs_ali", "approve", "run")
FIELDS = ("ts", "action", "module", "kind", "artifact", "size", "owner", "event", "rule", "outcome", "detail")
SCHEMA_RE = re.compile(r"^[a-z_][a-z0-9_]{0,62}$")


class AuditError(RuntimeError):
    pass


def now():
    return dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def build(action, *, module=None, kind=None, artifact=None, size=0, owner=None, event=None, rule=None, outcome="ok", detail=None, ts=None):
    if action not in ACTIONS:
        raise AuditError(f"bad audit action {action!r}")
    return {"ts": ts or now(), "action": action, "module": module, "kind": kind, "artifact": mask(str(artifact)) if artifact is not None else None,
            "size": int(size or 0), "owner": owner or {}, "event": event, "rule": rule, "outcome": outcome,
            "detail": _mask_obj(detail or {})}


def _mask_obj(o):
    if isinstance(o, dict):
        return {k: _mask_obj(v) for k, v in o.items()}
    if isinstance(o, (list, tuple)):
        return [_mask_obj(v) for v in o]
    return mask(o) if isinstance(o, str) else o


def canonical(r):
    return json.dumps({k: r.get(k) for k in FIELDS}, sort_keys=True, separators=(",", ":"), ensure_ascii=True, default=str)


def chain_hash(prev, body):
    return hashlib.sha256((prev + body).encode()).hexdigest()


def verify(rows):
    prev = ""
    for n, r in enumerate(rows, 1):
        if r["prev_hash"] != prev:
            return {"ok": False, "broken_at": n, "reason": "prev_hash does not link"}
        if chain_hash(prev, r["body"]) != r["row_hash"]:
            return {"ok": False, "broken_at": n, "reason": "row_hash mismatch (body altered)"}
        prev = r["row_hash"]
    return {"ok": True, "count": len(rows), "head": prev}


def records(rows):
    return [json.loads(r["body"]) for r in rows]


def reclaimed_since(rows, since_iso):
    return sum(r["size"] for r in records(rows) if r["action"] == "delete" and r["outcome"] == "ok" and r["ts"] >= since_iso)


def weekly_reclaimed(rows, today=None):
    t = today or dt.datetime.now(dt.timezone.utc)
    return reclaimed_since(rows, (t - dt.timedelta(days=7)).strftime("%Y-%m-%dT%H:%M:%S"))


class FileAudit:
    """JSONL backend (tests, offline). The API has append and read only: no update, no delete."""

    def __init__(self, path):
        self.path = pathlib.Path(path)

    def rows(self):
        if not self.path.exists():
            return []
        return [json.loads(l) for l in self.path.read_text().splitlines() if l.strip()]

    def append(self, rec):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with open(self.path, "a+") as f:
            fcntl.flock(f, fcntl.LOCK_EX)
            f.seek(0)
            lines = [l for l in f.read().splitlines() if l.strip()]
            prev = json.loads(lines[-1])["row_hash"] if lines else ""
            body = canonical(rec)
            row = {"seq": len(lines) + 1, "prev_hash": prev, "row_hash": chain_hash(prev, body), "body": body}
            f.write(json.dumps(row) + "\n")
        return row


class PgAudit:
    """Postgres backend in the orchestrator's database (same access path as the release event store)."""

    def __init__(self, container, db, user, schema, runner=None):
        if not SCHEMA_RE.match(schema):
            raise AuditError("unsafe schema name")
        self.container, self.db, self.user, self.schema = container, db, user, schema
        self._run = runner or (lambda cmd, sql: subprocess.run(cmd, input=sql, text=True, capture_output=True, timeout=60))

    def _psql(self, args, sql):
        cmd = ["docker", "exec", "-i", self.container, "psql", "-X", "-q", "-v", "ON_ERROR_STOP=1", "-U", self.user, "-d", self.db,
               "-At", "-F", "\x1f", *args]
        p = self._run(cmd, sql)
        if p.returncode != 0:
            raise AuditError(("append-only: " if "append-only" in p.stderr else "psql failed: ") + mask(p.stderr.strip()[-300:]))
        return p.stdout

    def ensure_schema(self):
        s = self.schema
        self._psql([], f"""
create schema if not exists {s};
create table if not exists {s}.audit (seq bigserial primary key, prev_hash text not null, row_hash text not null unique,
  body text not null, body_json jsonb not null, created_at timestamptz not null default now());
create or replace function {s}.no_mutation() returns trigger language plpgsql as
  $f$ begin raise exception 'append-only: % is not allowed on steward audit', tg_op; end $f$;
drop trigger if exists audit_append_only on {s}.audit;
create trigger audit_append_only before update or delete on {s}.audit for each row execute function {s}.no_mutation();
""")

    def append(self, rec):
        s, body = self.schema, canonical(rec)
        sql = f"""begin;
select pg_advisory_xact_lock(hashtext('{s}.audit'));
with last as (select row_hash from {s}.audit order by seq desc limit 1)
insert into {s}.audit(prev_hash, row_hash, body, body_json)
select coalesce((select row_hash from last), ''),
       encode(sha256(convert_to(coalesce((select row_hash from last), '') || :'body', 'UTF8')), 'hex'), :'body', (:'body')::jsonb
returning seq, prev_hash, row_hash;
commit;"""
        out = self._psql(["-v", f"body={body}"], sql)
        seq, prev, h = [l for l in out.splitlines() if "\x1f" in l][-1].split("\x1f")
        return {"seq": int(seq), "prev_hash": prev, "row_hash": h, "body": body}

    def rows(self):
        out = self._psql([], f"select seq, prev_hash, row_hash, body from {self.schema}.audit order by seq;")
        rows = []
        for line in out.splitlines():
            if line:
                seq, prev, h, body = line.split("\x1f", 3)
                rows.append({"seq": int(seq), "prev_hash": prev, "row_hash": h, "body": body})
        return rows


def store(c):
    st = c["steward"]
    if st["audit_store"] == "file":
        return FileAudit(pathlib.Path(st["var_dir"]) / "audit.jsonl")
    r = c["release"]
    return PgAudit(r["pg_container"], r["pg_db"], r["pg_user"], st["schema"])
