-- RED pace keeper state and exclusion marks for leaked test rows.
create table if not exists agent_economics.quota_pace_bucket (
  id int primary key default 1 check (id = 1),
  tokens double precision not null,
  updated_at timestamptz not null default now()
);
create table if not exists agent_economics.quota_pace_turns (
  family text primary key,
  requested_at timestamptz not null default now(),
  admitted_at timestamptz
);
create table if not exists agent_economics.quota_pace_events (
  id bigserial primary key,
  ts timestamptz not null default now(),
  family text not null,
  card_key text,
  tier text,
  cost_pct double precision,
  tokens double precision,
  burn double precision,
  pace double precision,
  admitted boolean not null,
  reason text
);
create table if not exists agent_economics.ledger_exclusions (
  source_table text not null,
  row_id bigint not null,
  reason text not null,
  marked_at timestamptz not null default now(),
  primary key (source_table, row_id)
);
grant select, insert, update on agent_economics.quota_pace_bucket, agent_economics.quota_pace_turns to agent_economics_writer;
grant select, insert on agent_economics.quota_pace_events to agent_economics_writer;
grant usage, select on sequence agent_economics.quota_pace_events_id_seq to agent_economics_writer;
grant select on agent_economics.ledger_exclusions to agent_economics_writer;
