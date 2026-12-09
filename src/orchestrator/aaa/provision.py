"""Provisioning + retention for iam_audit (ops path, runs as the configured admin user; the app never does).
Creates database, NOLOGIN owner, INSERT/SELECT writer, SELECT reader, the append-only events table with
chain-checking and mutation-blocking triggers, the chain anchor and a SECURITY DEFINER purge function."""
import subprocess
from orchestrator.aaa.audit import AuditError
from orchestrator.aaa.redact import redact


def _psql(c, sql, db=None, timeout=120):
    a = c["audit"]
    p = subprocess.run(["docker", "exec", "-i", a["container"], "psql", "-X", "-q", "-v", "ON_ERROR_STOP=1", "-At",
                        "-U", a["admin_user"], "-d", db or a["database"]], input=sql, text=True, capture_output=True,
                       timeout=timeout)
    if p.returncode != 0:
        raise AuditError("provision failed: " + redact(p.stderr.strip()[-400:]))
    return p.stdout


def ddl(c):
    a = c["audit"]
    s, o, w, r, db = a["schema"], a["owner_role"], a["writer_role"], a["reader_role"], a["database"]
    return f"""
revoke all on database {db} from public;
grant connect on database {db} to {w}, {r};
create schema if not exists {s} authorization {o};
revoke all on schema {s} from public;
grant usage on schema {s} to {w}, {r};
set role {o};
create table if not exists {s}.events (
  seq bigint primary key,
  event_id uuid not null unique,
  ts timestamptz not null,
  actor_type text not null check (actor_type in ('human','agent','worker','ci','service')),
  actor_id text not null,
  on_behalf_of text,
  credential_id text,
  credential_fingerprint text check (credential_fingerprint is null or credential_fingerprint ~ '^sha256:[0-9a-f]{{64}}$'),
  auth_method text,
  action text not null,
  resource text not null,
  decision text not null check (decision in ('allow','deny')),
  reason text,
  source text not null check (source in ('keycloak','keychain','github','temporal','dashboard')),
  trace_id text,
  client_ip text,
  host text,
  metadata jsonb not null default '{{}}'::jsonb,
  prev_hash text not null,
  row_hash text not null unique,
  body text not null,
  inserted_at timestamptz not null default now());
create index if not exists events_ts_idx on {s}.events (ts);
create index if not exists events_actor_idx on {s}.events (actor_id, ts);
create table if not exists {s}.chain_anchor (id smallint primary key check (id = 1), anchor_hash text not null,
  purged_through_seq bigint not null, updated_at timestamptz not null default now());

create or replace function {s}.chain_guard() returns trigger language plpgsql as $f$
declare last_hash text; last_seq bigint;
begin
  perform pg_advisory_xact_lock(hashtext('iam_audit.' || tg_table_schema));
  select row_hash, seq into last_hash, last_seq from {s}.events order by seq desc limit 1;
  if last_hash is null then
    select anchor_hash, purged_through_seq into last_hash, last_seq from {s}.chain_anchor where id = 1;
  end if;
  last_hash := coalesce(last_hash, ''); last_seq := coalesce(last_seq, 0);
  if new.prev_hash <> last_hash then raise exception 'chain: prev_hash does not link to head'; end if;
  if new.row_hash <> encode(sha256(convert_to(new.prev_hash || new.body, 'UTF8')), 'hex') then
    raise exception 'chain: row_hash does not match body'; end if;
  new.seq := last_seq + 1;
  return new;
end $f$;
create or replace function {s}.no_mutation() returns trigger language plpgsql as $f$
begin
  if tg_op = 'DELETE' and coalesce(current_setting('iam_audit.purge', true), '') = 'on' then
    if old.ts < now() - make_interval(days => coalesce(nullif(current_setting('iam_audit.retention_days', true), ''), '36500')::int) then
      return old;
    end if;
  end if;
  raise exception 'append-only: % is not allowed on iam_audit events', tg_op;
end $f$;
create or replace function {s}.no_truncate() returns trigger language plpgsql as $f$
begin raise exception 'append-only: TRUNCATE is not allowed on iam_audit events'; end $f$;
drop trigger if exists events_chain on {s}.events;
create trigger events_chain before insert on {s}.events for each row execute function {s}.chain_guard();
drop trigger if exists events_append_only on {s}.events;
create trigger events_append_only before update or delete on {s}.events for each row execute function {s}.no_mutation();
drop trigger if exists events_no_truncate on {s}.events;
create trigger events_no_truncate before truncate on {s}.events for each statement execute function {s}.no_truncate();

create or replace function {s}.purge_expired(days int) returns bigint language plpgsql security definer
set search_path = pg_catalog as $f$
declare cutoff_seq bigint; h text; n bigint;
begin
  if days < 1 then raise exception 'retention must be >= 1 day'; end if;
  perform pg_advisory_xact_lock(hashtext('iam_audit.' || '{s}'));
  select coalesce((select min(seq) from {s}.events where ts >= now() - make_interval(days => days)) - 1,
                  (select max(seq) from {s}.events)) into cutoff_seq;
  if cutoff_seq is null or cutoff_seq < coalesce((select min(seq) from {s}.events), 0) then return 0; end if;
  select row_hash into h from {s}.events where seq = cutoff_seq;
  if h is null then return 0; end if;
  insert into {s}.chain_anchor(id, anchor_hash, purged_through_seq) values (1, h, cutoff_seq)
    on conflict (id) do update set anchor_hash = excluded.anchor_hash, purged_through_seq = excluded.purged_through_seq,
    updated_at = now();
  perform set_config('iam_audit.purge', 'on', true);
  perform set_config('iam_audit.retention_days', days::text, true);
  delete from {s}.events where seq <= cutoff_seq;
  get diagnostics n = row_count;
  perform set_config('iam_audit.purge', 'off', true);
  return n;
end $f$;
reset role;
revoke all on all tables in schema {s} from public;
revoke all on function {s}.purge_expired(int) from public;
grant select, insert on {s}.events to {w};
grant select on {s}.chain_anchor to {w};
grant select on {s}.events, {s}.chain_anchor to {r};
"""


def provision(c):
    a = c["audit"]
    roles = f"""
do $r$ begin
  if not exists (select 1 from pg_roles where rolname = '{a['owner_role']}') then
    create role {a['owner_role']} nologin; end if;
  if not exists (select 1 from pg_roles where rolname = '{a['writer_role']}') then
    create role {a['writer_role']} login nosuperuser nocreatedb nocreaterole noinherit nobypassrls; end if;
  if not exists (select 1 from pg_roles where rolname = '{a['reader_role']}') then
    create role {a['reader_role']} login nosuperuser nocreatedb nocreaterole noinherit nobypassrls; end if;
end $r$;
select 'create database {a['database']} owner {a['owner_role']}'
 where not exists (select 1 from pg_database where datname = '{a['database']}')\\gexec
"""
    _psql(c, roles, db="postgres")
    _psql(c, ddl(c))
    return {"database": a["database"], "schema": a["schema"], "writer": a["writer_role"]}


def drop_schema(c):
    s = c["audit"]["schema"]
    if not s.startswith("iam_audit_t"):
        raise AuditError("refusing to drop a non-test audit schema")
    _psql(c, f"drop schema if exists {s} cascade;")


def purge(c, retention_days=None):
    days = int(retention_days or c["audit"]["retention_days"])
    return int(_psql(c, f"select {c['audit']['schema']}.purge_expired({days});").strip().splitlines()[-1])
