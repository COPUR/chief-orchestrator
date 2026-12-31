#!/usr/bin/env bash
# Idempotent migration: dedicated `agent_economics` database in the VM Postgres container,
# schema agent_economics, append-only routing_ledger, least-privilege writer role.
# Runs as the container superuser. The writer password is read from the VM secret file and is never printed.
# Usage: migrate.sh            (production database + role)
#        migrate.sh --print-sql (show DDL only)
set -euo pipefail

CONTAINER="${AGENT_ECONOMICS_PG_CONTAINER:-ah-postgres}"
ADMIN_USER="${AGENT_ECONOMICS_PG_ADMIN_USER:-kaneo}"
DB="agent_economics"
ROLE="agent_economics_writer"
SECRET_FILE="${AGENT_ECONOMICS_SECRET_FILE:-/etc/agent-host/postgres.env}"

DDL=$(cat <<'SQL'
create schema if not exists agent_economics;
create table if not exists agent_economics.routing_ledger (
  id bigserial primary key,
  dispatch_key text not null unique,
  dispatched_at timestamptz,
  family text,
  card_key text,
  workflow_id text,
  run_id text,
  attempt_key text,
  role text,
  band text,
  model text,
  resolved_model text,
  provider text,
  effort text,
  thinking_mode text,
  thinking_budget bigint,
  tier text,
  capability_tier text,
  rework_round bigint,
  escalated boolean,
  debt_escalation boolean,
  debt_ids jsonb,
  units double precision,
  tokens bigint,
  estimated_cost double precision,
  cost_basis text,
  rationale text,
  prompt_sha256 text,
  status text,
  event text,
  reason text,
  backfilled boolean default false,
  backfill_source text,
  recorded_at timestamptz not null default now()
);
alter table agent_economics.routing_ledger alter column backfilled set default false;
create or replace function agent_economics.no_mutation() returns trigger language plpgsql as
  $f$ begin raise exception 'append-only: % is not allowed on routing_ledger', tg_op; end $f$;
drop trigger if exists routing_ledger_append_only on agent_economics.routing_ledger;
create trigger routing_ledger_append_only before update or delete on agent_economics.routing_ledger
  for each row execute function agent_economics.no_mutation();
drop trigger if exists routing_ledger_no_truncate on agent_economics.routing_ledger;
create trigger routing_ledger_no_truncate before truncate on agent_economics.routing_ledger
  for each statement execute function agent_economics.no_mutation();
revoke all on schema agent_economics from public;
revoke all on agent_economics.routing_ledger from public;
grant usage on schema agent_economics to agent_economics_writer;
grant select, insert on agent_economics.routing_ledger to agent_economics_writer;
grant usage, select on sequence agent_economics.routing_ledger_id_seq to agent_economics_writer;
revoke update, delete, truncate on agent_economics.routing_ledger from agent_economics_writer;

alter table agent_economics.routing_ledger drop constraint if exists routing_ledger_live_complete;
alter table agent_economics.routing_ledger add constraint routing_ledger_live_complete check (coalesce(backfilled, false) = true or (coalesce(btrim(model), '') <> '' and lower(btrim(model)) not in ('unknown','null','none','bilinmiyor','?') and coalesce(btrim(resolved_model), '') <> '' and lower(btrim(resolved_model)) not in ('unknown','null','none','bilinmiyor','?') and escalated is not null and debt_escalation is not null and (event = 'routing_refused' or (resolved_model <> 'not_dispatched' and model <> 'not_dispatched'))));
create or replace view agent_economics.routing_ledger_labeled with (security_invoker = true) as
select l.*,
  case
    when coalesce(l.backfilled, false) and l.event = 'routing_unrecorded' then 'historical_backfill_no_routing_record'
    when coalesce(l.backfilled, false) and (coalesce(l.resolved_model, '') = '' or l.escalated is null or l.debt_escalation is null)
      then 'historical_backfill_legacy_partial_routing'
    when coalesce(l.backfilled, false) then 'historical_backfill'
    when l.event = 'routing_refused' then 'live_refused_not_dispatched'
    else 'live'
  end as record_label
from agent_economics.routing_ledger l;
revoke all on agent_economics.routing_ledger_labeled from public;
grant select on agent_economics.routing_ledger_labeled to agent_economics_writer;

create table if not exists agent_economics.quota_snapshots (
  id bigserial primary key,
  ts timestamptz not null default now(),
  pool text not null,
  "window" text not null,
  remaining_pct double precision not null,
  reset_at timestamptz
);

create index if not exists quota_snapshots_pool_win_ts_idx
  on agent_economics.quota_snapshots (pool, "window", ts desc);

alter table agent_economics.quota_snapshots
  add column if not exists source text not null default 'live';

create table if not exists agent_economics.quota_floor_waits (
  id bigserial primary key,
  ts timestamptz not null default now(),
  family text not null,
  card_key text not null,
  tier text,
  band text,
  reason text
);
grant select, insert on agent_economics.quota_floor_waits to agent_economics_writer;
grant usage, select on sequence agent_economics.quota_floor_waits_id_seq to agent_economics_writer;

drop trigger if exists quota_snapshots_append_only on agent_economics.quota_snapshots;
create trigger quota_snapshots_append_only
  before update or delete on agent_economics.quota_snapshots
  for each row execute function agent_economics.no_mutation();

drop trigger if exists quota_snapshots_no_truncate on agent_economics.quota_snapshots;
create trigger quota_snapshots_no_truncate
  before truncate on agent_economics.quota_snapshots
  for each statement execute function agent_economics.no_mutation();

create table if not exists agent_economics.quota_band_history (
  id bigserial primary key,
  ts timestamptz not null default now(),
  band text not null,
  prev_band text,
  raw_band text,
  weekly_remaining_pct double precision,
  five_hour_remaining_pct double precision,
  burn_rate_pct_per_hr double precision not null default 0,
  pace_target_pct_per_hr double precision not null default 0,
  hours_to_reset double precision,
  reason text,
  alerted boolean not null default false
);

create index if not exists quota_band_history_ts_idx
  on agent_economics.quota_band_history (ts desc);

drop trigger if exists quota_band_history_append_only on agent_economics.quota_band_history;
create trigger quota_band_history_append_only
  before update or delete on agent_economics.quota_band_history
  for each row execute function agent_economics.no_mutation();

drop trigger if exists quota_band_history_no_truncate on agent_economics.quota_band_history;
create trigger quota_band_history_no_truncate
  before truncate on agent_economics.quota_band_history
  for each statement execute function agent_economics.no_mutation();

grant select, insert on agent_economics.quota_snapshots to agent_economics_writer;
grant usage, select on sequence agent_economics.quota_snapshots_id_seq to agent_economics_writer;
grant select, insert on agent_economics.quota_band_history to agent_economics_writer;
grant usage, select on sequence agent_economics.quota_band_history_id_seq to agent_economics_writer;
SQL
)

if [[ "${1:-}" == "--print-sql" ]]; then printf '%s\n' "$DDL"; exit 0; fi

psql_admin() { docker exec -i "$CONTAINER" psql -X -q -v ON_ERROR_STOP=1 -U "$ADMIN_USER" "$@"; }

# 1. role (login, no superuser, no createdb, no createrole)
if [[ "$(psql_admin -d postgres -Atc "select 1 from pg_roles where rolname='${ROLE}'")" != "1" ]]; then
  psql_admin -d postgres -c "create role ${ROLE} login nosuperuser nocreatedb nocreaterole noinherit;" >/dev/null
  echo "role ${ROLE}: created"
else
  psql_admin -d postgres -c "alter role ${ROLE} login nosuperuser nocreatedb nocreaterole noinherit;" >/dev/null
  echo "role ${ROLE}: exists"
fi

# 2. credential in the VM secret file (generated once, never printed)
if ! sudo -n grep -q '^AGENT_ECONOMICS_PG_PASSWORD=' "$SECRET_FILE" 2>/dev/null; then
  PW="$(python3 -c 'import secrets; print(secrets.token_urlsafe(32))')"
  printf 'AGENT_ECONOMICS_PG_PASSWORD=%s\nAGENT_ECONOMICS_PG_USER=%s\nAGENT_ECONOMICS_PG_DB=%s\n' "$PW" "$ROLE" "$DB" | sudo -n tee -a "$SECRET_FILE" >/dev/null
  echo "credential: stored in secret file"
else
  echo "credential: already in secret file"
fi
PW="$(sudo -n sed -n 's/^AGENT_ECONOMICS_PG_PASSWORD=//p' "$SECRET_FILE" | tail -1)"
printf "alter role %s password '%s';\n" "$ROLE" "${PW//\'/\'\'}" | psql_admin -d postgres >/dev/null
unset PW

# 3. database owned by the admin, connect only for the writer
if [[ "$(psql_admin -d postgres -Atc "select 1 from pg_database where datname='${DB}'")" != "1" ]]; then
  psql_admin -d postgres -c "create database ${DB};" >/dev/null
  echo "database ${DB}: created"
else
  echo "database ${DB}: exists"
fi
psql_admin -d postgres -c "revoke all on database ${DB} from public; grant connect, temp on database ${DB} to ${ROLE};" >/dev/null

# 4. schema, table, triggers, grants
printf '%s\n' "$DDL" | psql_admin -d "$DB" >/dev/null
echo "schema agent_economics.routing_ledger: migrated"

# Bounded chief conversation handoffs.
psql_admin -d "$DB" < "$(dirname "$0")/conversation_rotation.sql" >/dev/null
echo "schema agent_economics.chief_conversation_handoffs: migrated"
