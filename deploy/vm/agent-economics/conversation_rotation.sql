-- Durable handoff state for bounded chief conversations: one row per dispatch family.
create table if not exists agent_economics.chief_conversation_handoffs (
  family text primary key,
  old_conversation text not null,
  context_tokens bigint not null,
  summary text not null check (char_length(summary) <= 4000),
  delivered boolean not null default false,
  new_conversation text not null default '',
  workflow_id text not null default '',
  run_id text not null default '',
  updated_at timestamptz not null default now()
);
grant select, insert, update on agent_economics.chief_conversation_handoffs to agent_economics_writer;
