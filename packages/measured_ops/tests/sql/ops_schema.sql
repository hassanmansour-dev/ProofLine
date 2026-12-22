-- Measured Ops: jobs, runs, approvals, decisions, tool calls, agents, posts, kill switch.
-- Safe to run again: every statement is idempotent.
-- Needs public.is_waitlist_admin() from 0007.
--
-- Who can do what after this file:
--   anon            nothing.
--   authenticated   nothing on the tables. Only the public.ops_* functions, and each one
--                   checks is_waitlist_admin() itself.
--   ops_worker      the worker's own login. Reads and writes the tables it needs. It can READ
--                   ops.decisions and can never write there: no agent can record an approval.

create schema if not exists ops;        -- what /admin shows
create schema if not exists ops_graph;  -- LangGraph's checkpoint tables, owned by the worker
revoke all on schema ops, ops_graph from public;

do $$ begin
  if not exists (select 1 from pg_roles where rolname = 'ops_worker') then
    create role ops_worker login noinherit;  -- Hassan sets the password by hand
  end if;
end $$;
alter role ops_worker set search_path = ops_graph, ops;
grant usage on schema ops to ops_worker;
grant usage, create on schema ops_graph to ops_worker;

create table if not exists ops.agents (
  id          text primary key check (id ~ '^[a-z0-9_]{1,40}$'),
  name        text not null,
  kind        text not null check (kind in ('agent', 'node', 'executor')),
  model       text,
  status      text not null default 'off' check (status in ('off', 'review', 'on')),
  tools       text[] not null default '{}',
  min_score   numeric(4,2),
  updated_at  timestamptz not null default now()
);

create table if not exists ops.jobs (
  id          uuid primary key default gen_random_uuid(),   -- the contract's Task.id
  parent_id   uuid references ops.jobs (id),
  agent_id    text not null references ops.agents (id),
  goal        text not null check (char_length(goal) between 1 and 2000),
  inputs      jsonb not null default '{}' check (jsonb_typeof(inputs) = 'object'),
  source      text not null check (source in ('admin', 'schedule', 'orchestrator')),
  jira_key    text check (jira_key ~ '^[A-Z][A-Z0-9_]{1,9}-[1-9][0-9]{0,8}$'),
  state       text not null default 'queued'
              check (state in ('queued', 'running', 'waiting', 'done', 'failed', 'cancelled')),
  created_at  timestamptz not null default now(),
  updated_at  timestamptz not null default now()
);
create index if not exists jobs_open_idx on ops.jobs (created_at) where state in ('queued', 'running', 'waiting');

create table if not exists ops.runs (
  id          uuid primary key default gen_random_uuid(),
  job_id      uuid not null references ops.jobs (id),
  thread_id   text not null unique,                          -- the LangGraph thread to resume
  agent_id    text not null references ops.agents (id),
  revision    smallint not null default 0 check (revision between 0 and 3),
  attempts    smallint not null default 0,                   -- starts in a row without progress
  status      text not null default 'running'
              check (status in ('running', 'waiting', 'succeeded', 'failed', 'stopped')),
  calls       integer not null default 0,
  tokens      bigint not null default 0,
  cost_usd    numeric(10,4),                                 -- null means unknown, never zero
  trace_url   text,
  error       text,
  started_at  timestamptz not null default now(),
  finished_at timestamptz
);
create index if not exists runs_job_idx on ops.runs (job_id);

create table if not exists ops.approvals (
  id           uuid primary key,                             -- the contract's PendingAction.id
  run_id       uuid not null references ops.runs (id),
  interrupt_id text not null,
  type         text not null,
  target       text not null,
  preview      text not null check (char_length(preview) <= 20000),
  params       jsonb not null default '{}',
  payload_hash text not null check (payload_hash ~ '^[0-9a-f]{64}$'),
  risk_level   text not null check (risk_level in ('low', 'medium', 'high')),
  checks       jsonb not null default '[]',                  -- [{id, level: ok|warn|hold, note}]
  eval         jsonb,
  state        text not null default 'waiting'
               check (state in ('waiting', 'resumed', 'applied', 'manual', 'rejected', 'failed', 'withdrawn')),
  outcome      jsonb,
  created_at   timestamptz not null default now(),
  updated_at   timestamptz not null default now()
);
create index if not exists approvals_waiting_idx on ops.approvals (created_at) where state = 'waiting';

create table if not exists ops.decisions (                   -- his taps, append only
  id           uuid primary key default gen_random_uuid(),
  approval_id  uuid not null unique references ops.approvals (id),
  approved     boolean not null,
  feedback     text check (char_length(feedback) <= 4000),
  payload_hash text not null,                                -- what was on his screen
  decided_by   uuid not null,                                -- auth.uid()
  decided_at   timestamptz not null default now()
);

create table if not exists ops.tool_calls (
  id              uuid primary key default gen_random_uuid(),
  run_id          uuid not null references ops.runs (id),
  approval_id     uuid references ops.approvals (id),
  server          text not null,
  tool            text not null,
  mode            text not null check (mode in ('read', 'write')),
  idempotency_key text,
  args_summary    text,                                      -- names and sizes, no personal data
  status          text not null check (status in ('started', 'ok', 'error', 'already_applied')),
  ref             text,
  error           text,
  duration_ms     integer,
  created_at      timestamptz not null default now(),
  check (mode = 'read' or idempotency_key is not null)
);
create index if not exists tool_calls_run_idx on ops.tool_calls (run_id, created_at);
create unique index if not exists tool_calls_once_idx on ops.tool_calls (idempotency_key) where mode = 'write' and status = 'ok';

create table if not exists ops.posts (
  id           uuid primary key default gen_random_uuid(),
  approval_id  uuid not null unique references ops.approvals (id),
  channel      text not null,                                -- linkedin_personal, linkedin_page, ...
  connector    text not null check (connector in ('buffer', 'manual')),
  external_id  text,
  url          text,
  jira_key     text,
  posted_at    timestamptz,
  created_at   timestamptz not null default now()
);

create table if not exists ops.post_metrics (                -- totals per post, no person
  post_id      uuid not null references ops.posts (id),
  captured_at  timestamptz not null default now(),
  source       text not null check (source in ('connector', 'typed')),
  impressions  integer, reactions integer, comments integer, shares integer, clicks integer,
  primary key (post_id, captured_at)
);

create table if not exists ops.digests (                     -- 7 AM and 9 PM, written by the worker
  id         uuid primary key default gen_random_uuid(),
  created_at timestamptz not null default now(),
  markdown   text not null check (char_length(markdown) <= 100000),
  waiting    integer not null default 0,
  stopped    integer not null default 0
);

create table if not exists ops.worker (                      -- one row: is anyone there?
  id         boolean primary key default true check (id),
  seen_at    timestamptz not null default now(),
  version    text,
  note       text
);

create table if not exists ops.controls (                    -- one row
  id         boolean primary key default true check (id),
  killed     boolean not null default false,
  reason     text,
  changed_at timestamptz not null default now()
);
insert into ops.controls (id) values (true) on conflict do nothing;

-- Decisions never change, whoever asks.
create or replace function ops.no_change() returns trigger language plpgsql set search_path = '' as $$
begin
  if tg_op = 'DELETE' and current_setting('ops.purging', true) = 'on' then return old; end if;
  raise exception 'ops.decisions is append only';
end $$;

-- Retention: finished work older than 13 months, the same period as the portal's email records.
-- The period is fixed here so no caller can shorten it.
create or replace function ops.purge() returns integer
  language plpgsql security definer set search_path = '' as $$
declare n integer; old_jobs uuid[];
begin
  -- A job goes with its whole family, and only when all of it is finished and old. His
  -- decisions date themselves: the worker can write the jobs' dates and not those.
  with recursive tree as (
    select id, id as root from ops.jobs where parent_id is null
    union all select j.id, t.root from ops.jobs j join tree t on j.parent_id = t.id)
  select coalesce(array_agg(t.id), '{}') into old_jobs from tree t
  where not exists (select 1 from tree x join ops.jobs j on j.id = x.id where x.root = t.root
    and (j.state in ('queued', 'running', 'waiting') or j.updated_at > now() - interval '13 months'
      or exists (select 1 from ops.runs r join ops.approvals a on a.run_id = r.id join ops.decisions d on d.approval_id = a.id
                 where r.job_id = j.id and d.decided_at > now() - interval '13 months')));
  perform set_config('ops.purging', 'on', true);
  delete from ops.post_metrics where post_id in (select p.id from ops.posts p join ops.approvals a on a.id = p.approval_id
    join ops.runs r on r.id = a.run_id where r.job_id = any (old_jobs));
  delete from ops.posts where approval_id in (select a.id from ops.approvals a join ops.runs r on r.id = a.run_id where r.job_id = any (old_jobs));
  delete from ops.tool_calls where run_id in (select id from ops.runs where job_id = any (old_jobs));
  delete from ops.decisions where approval_id in (select a.id from ops.approvals a join ops.runs r on r.id = a.run_id where r.job_id = any (old_jobs));
  delete from ops.approvals where run_id in (select id from ops.runs where job_id = any (old_jobs));
  delete from ops.runs where job_id = any (old_jobs);
  delete from ops.jobs where id = any (old_jobs);
  get diagnostics n = row_count;
  delete from ops.digests where created_at < now() - interval '13 months';
  perform set_config('ops.purging', '', true);
  return n;
end $$;
revoke all on function ops.purge() from public;
grant execute on function ops.purge() to ops_worker;
drop trigger if exists decisions_append_only on ops.decisions;
create trigger decisions_append_only before update or delete on ops.decisions
  for each row execute function ops.no_change();

-- An approval's content is frozen, and it can only become "applied" behind a matching yes.
create or replace function ops.guard_approval() returns trigger
  language plpgsql security definer set search_path = '' as $$
begin
  if tg_op = 'INSERT' then
    if new.state <> 'waiting' then raise exception 'an approval starts as waiting'; end if;
    return new;
  end if;
  if (new.id, new.run_id, new.interrupt_id, new.type, new.target, new.preview, new.params, new.payload_hash, new.risk_level, new.checks, new.eval)
     is distinct from (old.id, old.run_id, old.interrupt_id, old.type, old.target, old.preview, old.params, old.payload_hash, old.risk_level, old.checks, old.eval) then
    raise exception 'approval content is frozen: propose a new action instead';
  end if;
  if new.state in ('applied', 'manual') and not exists (
    select 1 from ops.decisions d
    where d.approval_id = new.id and d.approved and d.payload_hash = new.payload_hash) then
    raise exception 'no approval recorded for %', new.id;
  end if;
  new.updated_at := now();
  return new;
end $$;
drop trigger if exists approvals_guard on ops.approvals;
create trigger approvals_guard before insert or update on ops.approvals
  for each row execute function ops.guard_approval();

-- Grants and row-level security.
grant select, insert, update on ops.jobs, ops.runs, ops.tool_calls, ops.posts to ops_worker;
grant select, insert, update (state, outcome) on ops.approvals to ops_worker;  -- never the content or the id
grant select, insert, update on ops.agents to ops_worker;
grant select, insert, update on ops.worker to ops_worker;
grant select, insert on ops.post_metrics, ops.digests to ops_worker;
grant select on ops.decisions, ops.controls to ops_worker;
do $$ declare t text; begin
  foreach t in array array['agents','jobs','runs','approvals','decisions','tool_calls','posts','post_metrics','controls','digests','worker'] loop
    execute format('alter table ops.%I enable row level security', t);
    execute format('drop policy if exists worker_all on ops.%I', t);
    execute format('create policy worker_all on ops.%I to ops_worker using (true) with check (true)', t);
  end loop;
end $$;

-- What /admin calls, with his own session token.
create or replace function public.ops_queue() returns jsonb
  language plpgsql stable security definer set search_path = '' as $$
begin
  if not public.is_waitlist_admin() then raise exception 'denied' using errcode = '42501'; end if;
  return coalesce((select jsonb_agg(to_jsonb(q) order by q.created_at) from (
    select a.id, a.type, a.target, a.preview, a.params, a.payload_hash, a.risk_level, a.checks, a.eval,
           a.created_at, r.id as run_id, r.revision, r.cost_usd, j.goal, j.jira_key, j.agent_id
    from ops.approvals a join ops.runs r on r.id = a.run_id join ops.jobs j on j.id = r.job_id
    where a.state = 'waiting' and not exists (select 1 from ops.decisions d where d.approval_id = a.id)
  ) q), '[]'::jsonb);
end $$;

create or replace function public.ops_decide(p_approval uuid, p_approved boolean, p_hash text, p_feedback text default null)
  returns text language plpgsql security definer set search_path = '' as $$
declare a ops.approvals; n integer;
begin
  if not public.is_waitlist_admin() then raise exception 'denied' using errcode = '42501'; end if;
  select * into a from ops.approvals where id = p_approval for update;
  if not found or a.state <> 'waiting' then return 'gone'; end if;
  if a.payload_hash is distinct from p_hash then return 'changed'; end if;
  if p_approved and a.checks @> '[{"level":"hold"}]' then return 'held'; end if;
  insert into ops.decisions (approval_id, approved, feedback, payload_hash, decided_by)
  values (p_approval, p_approved, nullif(btrim(p_feedback), ''), p_hash,
          (nullif(current_setting('request.jwt.claims', true), '')::jsonb ->> 'sub')::uuid)
  on conflict (approval_id) do nothing;
  get diagnostics n = row_count;
  return case when n = 1 then 'recorded' else 'already_decided' end;
end $$;

create or replace function public.ops_enqueue(p_agent text, p_goal text, p_inputs jsonb default '{}', p_jira text default null)
  returns uuid language plpgsql security definer set search_path = '' as $$
declare new_id uuid;
begin
  if not public.is_waitlist_admin() then raise exception 'denied' using errcode = '42501'; end if;
  insert into ops.jobs (agent_id, goal, inputs, source, jira_key)
  values (p_agent, p_goal, p_inputs, 'admin', p_jira) returning id into new_id;
  return new_id;
end $$;

create or replace function public.ops_run(p_run uuid) returns jsonb
  language plpgsql stable security definer set search_path = '' as $$
begin
  if not public.is_waitlist_admin() then raise exception 'denied' using errcode = '42501'; end if;
  return (select jsonb_build_object('run', to_jsonb(r), 'job', to_jsonb(j),
    'approvals', (select coalesce(jsonb_agg(to_jsonb(a) || jsonb_build_object('decision', to_jsonb(d)) order by a.created_at), '[]')
                  from ops.approvals a left join ops.decisions d on d.approval_id = a.id where a.run_id = r.id),
    'tool_calls', (select coalesce(jsonb_agg(to_jsonb(t) order by t.created_at), '[]') from ops.tool_calls t where t.run_id = r.id))
    from ops.runs r join ops.jobs j on j.id = r.job_id where r.id = p_run);
end $$;

create or replace function public.ops_kill(p_on boolean, p_reason text default null) returns boolean
  language plpgsql security definer set search_path = '' as $$
begin
  if not public.is_waitlist_admin() then raise exception 'denied' using errcode = '42501'; end if;
  update ops.controls set killed = p_on, reason = p_reason, changed_at = now() where id;
  return p_on;
end $$;

-- Everything the first screen shows besides the queue. No previews: the queue has those.
create or replace function public.ops_overview() returns jsonb
  language plpgsql stable security definer set search_path = '' as $$
begin
  if not public.is_waitlist_admin() then raise exception 'denied' using errcode = '42501'; end if;
  return jsonb_build_object(
    'worker', (select to_jsonb(w) - 'id' from ops.worker w where w.id),
    'controls', (select to_jsonb(c) - 'id' from ops.controls c where c.id),
    'agents', (select coalesce(jsonb_agg(to_jsonb(a) order by a.id), '[]') from ops.agents a),
    'digest', (select to_jsonb(d) from ops.digests d order by d.created_at desc limit 1),
    'jobs', (select coalesce(jsonb_agg(to_jsonb(x) order by x.created_at desc), '[]') from (
       select j.id, j.agent_id, j.goal, j.state, j.source, j.jira_key, j.created_at, j.updated_at,
              r.id as run_id, r.status as run_status, r.revision, r.cost_usd, r.tokens, r.error
       from ops.jobs j
       left join lateral (select * from ops.runs r where r.job_id = j.id order by r.started_at desc limit 1) r on true
       order by j.created_at desc limit 30) x),
    'posts', (select coalesce(jsonb_agg(to_jsonb(y) order by y.created_at desc), '[]') from (
       select p.id, p.approval_id, p.channel, p.connector, p.url, p.posted_at, p.created_at, a.type, a.preview, a.params,
              (select to_jsonb(m) - 'post_id' from ops.post_metrics m where m.post_id = p.id order by m.captured_at desc limit 1) as metrics
       from ops.posts p join ops.approvals a on a.id = p.approval_id
       order by (p.posted_at is null) desc, p.created_at desc limit 30) y));
end $$;

-- A post made by hand: he pasted it, and this is where it is.
create or replace function public.ops_mark_posted(p_post uuid, p_url text default null) returns text
  language plpgsql security definer set search_path = '' as $$
declare n integer;
begin
  if not public.is_waitlist_admin() then raise exception 'denied' using errcode = '42501'; end if;
  if p_url is not null and (char_length(p_url) > 2000 or p_url !~ '^https://[^[:space:]]+$') then return 'bad_url'; end if;
  update ops.posts set posted_at = coalesce(posted_at, now()), url = coalesce(p_url, url)
    where id = p_post and connector = 'manual';
  get diagnostics n = row_count;
  return case when n = 1 then 'recorded' else 'gone' end;
end $$;

-- Totals he typed from the platform, for a connector that gives none.
create or replace function public.ops_type_metrics(p_post uuid, p_impressions integer, p_reactions integer,
  p_comments integer, p_shares integer default null, p_clicks integer default null) returns text
  language plpgsql security definer set search_path = '' as $$
begin
  if not public.is_waitlist_admin() then raise exception 'denied' using errcode = '42501'; end if;
  if least(p_impressions, p_reactions, p_comments, p_shares, p_clicks) < 0 then return 'bad_number'; end if;
  if not exists (select 1 from ops.posts where id = p_post and posted_at is not null) then return 'gone'; end if;
  insert into ops.post_metrics (post_id, captured_at, source, impressions, reactions, comments, shares, clicks)
  values (p_post, clock_timestamp(), 'typed', p_impressions, p_reactions, p_comments, p_shares, p_clicks);
  return 'recorded';
end $$;

do $$ declare f text; begin
  foreach f in array array['ops_queue()', 'ops_decide(uuid, boolean, text, text)', 'ops_enqueue(text, text, jsonb, text)',
    'ops_run(uuid)', 'ops_kill(boolean, text)', 'ops_overview()', 'ops_mark_posted(uuid, text)',
    'ops_type_metrics(uuid, integer, integer, integer, integer, integer)'] loop
    execute format('revoke all on function public.%s from public, anon', f);
    execute format('grant execute on function public.%s to authenticated', f);
  end loop;
end $$;
