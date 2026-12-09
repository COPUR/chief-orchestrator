"""Append-only, hash-chained feature/package events per repo, and the featureset projection.

Event store backends: PgStore (canonical, proposed: Postgres `temporal` DB, schema from the config loader, role
temporal_orch, per-repo advisory lock, hash computed in SQL, UPDATE/DELETE rejected by trigger) and FileStore
(jsonl with the same chain; tests and the `.release/events.jsonl` export)."""
from __future__ import annotations
import datetime as dt, hashlib, json, os, pathlib, re, subprocess

FEATURE_TYPES = {"FeatureAdded", "FeatureChanged", "FeatureRemoved", "FeaturePaused", "FeatureReplayed", "FeatureRolledBack"}
PACKAGE_TYPES = {"PackagePlanned", "PackageBuilt", "PackageVerified", "PackageRejected"}
TYPES = FEATURE_TYPES | PACKAGE_TYPES | {"AuditAction"}


class EventError(ValueError):
    pass


def now():
    return dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def make_event(type, repo, feature=None, version=None, actor="", commit=None, pr=None, mvp=None, tests=(), paths=(),
               data=None, ts=None) -> dict:
    e = {"type": type, "repo": repo, "feature": feature, "version": version, "actor": actor, "ts": ts or now(),
         "commit": commit, "pr": pr, "mvp": mvp, "tests": list(tests or []), "paths": list(paths or []), "data": dict(data or {})}
    validate(e)
    return e


def validate(e):
    if e["type"] not in TYPES:
        raise EventError(f"unknown event type {e['type']}")
    if not e.get("actor"):
        raise EventError("actor is required")
    if e["type"] in FEATURE_TYPES:
        if not e.get("feature"):
            raise EventError("feature id is required")
        if not isinstance(e.get("version"), int) or e["version"] < 1:
            raise EventError("version must be an integer >= 1")
    if e["type"] in PACKAGE_TYPES and not (e["data"].get("package_id") or e["data"].get("plan_id")):
        raise EventError("package events need data.package_id or data.plan_id")


def canonical(e) -> str:
    return json.dumps(e, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def chain_hash(prev: str, body: str) -> str:
    return hashlib.sha256((prev + body).encode()).hexdigest()


def verify_chain(rows) -> dict:
    prev = ""
    for i, r in enumerate(rows, 1):
        if r["prev_hash"] != prev or chain_hash(prev, r["body"]) != r["hash"]:
            return {"ok": False, "broken_at": i, "count": len(rows)}
        prev = r["hash"]
    return {"ok": True, "broken_at": None, "count": len(rows)}


class FileStore:
    def __init__(self, d):
        self.d = pathlib.Path(d)

    def _p(self, repo):
        return self.d / f"{repo}.jsonl"

    def read(self, repo):
        p = self._p(repo)
        if not p.exists():
            return []
        out = []
        for line in p.read_text().splitlines():
            r = json.loads(line); r["event"] = json.loads(r["body"]); out.append(r)
        return out

    def append(self, e):
        validate(e)
        self.d.mkdir(parents=True, exist_ok=True)
        rows = self.read(e["repo"])
        prev = rows[-1]["hash"] if rows else ""
        body = canonical(e); h = chain_hash(prev, body); seq = len(rows) + 1
        with self._p(e["repo"]).open("a") as f:
            f.write(json.dumps({"seq": seq, "prev_hash": prev, "hash": h, "body": body}) + "\n")
        return {"seq": seq, "hash": h}

    def repos(self):
        return sorted(p.stem for p in self.d.glob("*.jsonl")) if self.d.exists() else []


class PgStore:
    """Postgres. On the host: `docker exec psql` on the existing server (no host port, socket trust inside the container).
    As a service (release.pg_host set, e.g. in a container on the same network): psql over TCP, password from the platform's
    secret source (release.pg_secret) handed over in PGPASSWORD only. Values only travel as psql variables (:'name'),
    never interpolated into SQL text."""

    def __init__(self, c):
        r = c["release"]
        self.container, self.db, self.user, self.schema = r["pg_container"], r["pg_db"], r["pg_user"], r["schema"]
        self.host, self.port, self.pg_secret = r.get("pg_host"), r.get("pg_port", 5432), r.get("pg_secret")

    def _cmd_env(self, args):
        common = ["-X", "-q", "-v", "ON_ERROR_STOP=1", "-U", self.user, "-d", self.db, "-At", "-F", "\x1f", *args]
        if not self.host:
            return ["docker", "exec", "-i", self.container, "psql", *common], None
        from . import platforms
        pw = platforms.current().secret(self.pg_secret) if self.pg_secret else None
        env = {**os.environ, **({"PGPASSWORD": pw} if pw else {})}
        return ["psql", "-h", self.host, "-p", str(self.port), *common], env

    def _psql(self, args, sql, timeout=60):
        cmd, env = self._cmd_env(args)
        p = subprocess.run(cmd, input=sql, text=True, capture_output=True, timeout=timeout, env=env)
        if p.returncode != 0:
            msg = p.stderr.strip()[-300:]
            raise EventError(("append-only: " if "append-only" in msg else "psql failed: ") + msg)
        return p.stdout

    def ensure_schema(self):
        s = self.schema
        self._psql([], f"""
create schema if not exists {s};
create table if not exists {s}.events (
  repo text not null, seq bigint not null, prev_hash text not null, hash text not null,
  body text not null, body_json jsonb not null, created_at timestamptz not null default now(),
  primary key (repo, seq));
create or replace function {s}.no_mutation() returns trigger language plpgsql as
  $f$ begin raise exception 'append-only: % is not allowed on events', tg_op; end $f$;
drop trigger if exists events_append_only on {s}.events;
create trigger events_append_only before update or delete on {s}.events
  for each row execute function {s}.no_mutation();
""")

    def append(self, e):
        validate(e)
        s = self.schema
        sql = f"""begin;
select pg_advisory_xact_lock(hashtext(:'repo'));
with last as (select seq, hash from {s}.events where repo = :'repo' order by seq desc limit 1)
insert into {s}.events(repo, seq, prev_hash, hash, body, body_json)
select :'repo', coalesce((select seq from last), 0) + 1, coalesce((select hash from last), ''),
       encode(sha256(convert_to(coalesce((select hash from last), '') || :'body', 'UTF8')), 'hex'), :'body', (:'body')::jsonb
returning seq, hash;
commit;"""
        out = self._psql(["-v", f"repo={e['repo']}", "-v", f"body={canonical(e)}"], sql)
        line = [l for l in out.splitlines() if "\x1f" in l][-1]
        seq, h = line.split("\x1f")
        return {"seq": int(seq), "hash": h}

    def read(self, repo):
        out = self._psql(["-v", f"repo={repo}"],
                         f"select seq, prev_hash, hash, body from {self.schema}.events where repo = :'repo' order by seq;")
        rows = []
        for line in out.splitlines():
            if not line:
                continue
            seq, prev, h, body = line.split("\x1f", 3)
            rows.append({"seq": int(seq), "prev_hash": prev, "hash": h, "body": body, "event": json.loads(body)})
        return rows

    def repos(self):
        return [l for l in self._psql([], f"select distinct repo from {self.schema}.events order by 1;").splitlines() if l]

    def drop_test_schema(self):
        if not re.match(r"^chief_release_(t|acc)[a-z0-9]+$", self.schema):
            raise EventError(f"refuse to drop schema {self.schema}: only throwaway test schemas may be dropped")
        self._psql([], f"drop schema if exists {self.schema} cascade;")


def store(c):
    return FileStore(c["release"]["file_dir"]) if c["release"]["store"] == "file" else PgStore(c)


def mvp_num(m) -> int:
    if not m:
        return 0
    x = re.match(r"^MVP-(\d+)$", m)
    if not x:
        raise EventError(f"bad MVP label {m}")
    return int(x.group(1))


def project(evs) -> dict:
    p = {}
    for e in evs:
        f = e.get("feature")
        if e["type"] not in FEATURE_TYPES:
            continue
        st = p.setdefault(f, {"version": 0, "commit": None, "paths": [], "tests": [], "first_mvp": e.get("mvp"),
                              "status": "live", "paused": False, "pinned": False, "history": [], "data": {}})
        t = e["type"]
        if t in ("FeatureAdded", "FeatureChanged"):
            entry = {"version": e["version"], "commit": e["commit"], "paths": e["paths"], "tests": e["tests"],
                     "mvp": e["mvp"], "pr": e["pr"], "data": e["data"]}
            st["history"].append(entry)
            st.update(version=e["version"], commit=e["commit"], paths=e["paths"], tests=e["tests"], status="live",
                      pinned=False, data=e["data"])
        elif t == "FeatureRemoved":
            st["status"] = "removed"
        elif t == "FeaturePaused":
            st["paused"] = True
        elif t == "FeatureReplayed":
            st["paused"] = False
        elif t == "FeatureRolledBack":
            h = next((x for x in st["history"] if x["version"] == e["version"]), None)
            if h is None:
                raise EventError(f"rollback of {f} to unknown version {e['version']}")
            st.update(version=h["version"], commit=h["commit"], paths=h["paths"], tests=h["tests"], pinned=True, data=h["data"])
    return p


def featureset(evs, mvp) -> dict:
    """Cumulative featureset of an MVP: live features first introduced in MVP <= mvp, at the latest version whose
    MVP <= mvp (pins from FeatureRolledBack applied)."""
    n = mvp_num(mvp)
    upto = [e for e in evs if e["type"] not in FEATURE_TYPES or mvp_num(e.get("mvp")) <= n]
    return {k: v for k, v in project(upto).items() if v["status"] == "live" and v["version"] >= 1}
