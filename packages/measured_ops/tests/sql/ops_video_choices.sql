-- Measured Ops: a video starts from a Jira ticket or without one, a finished video can be sent back
-- for changes, and "no" can simply end it. Apply after 0019, in the SQL editor of the portal's
-- project. Safe to run twice. Deletes nothing.
--
-- Without a ticket: the idea and its script stay here. The worker opens a ticket only after his yes
-- to the script, when the video starts being made. From a ticket: that ticket is used, and its text
-- is never rewritten.
--
-- Who gains what:
--   his session   ops_video_ask() can name a ticket; ops_open_tickets() lists the ones to choose from;
--                 ops_video_answer() sends a finished video back for changes, or ends it. Both are a
--                 "no" to the posts that wait: nothing here can approve one.
--   ops_worker    writes the list of open tickets, and moves a video sent back to "making". It still
--                 cannot write a decision, a caption or a version.

create table if not exists ops.open_tickets (                -- what he can start a video from
  jira_key   text primary key check (jira_key ~ '^[A-Z][A-Z0-9_]{1,9}-[1-9][0-9]{0,8}$'),
  summary    text not null check (char_length(summary) <= 300),
  place      integer not null default 0,                     -- the order Jira gave, newest change first
  updated_at timestamptz not null default now()
);
alter table ops.open_tickets enable row level security;
drop policy if exists worker_all on ops.open_tickets;
create policy worker_all on ops.open_tickets to ops_worker using (true) with check (true);
grant select, insert, update, delete on ops.open_tickets to ops_worker;

alter table ops.video_asks add column if not exists source_key text check (source_key ~ '^[A-Z][A-Z0-9_]{1,9}-[1-9][0-9]{0,8}$');
alter table ops.video_asks add column if not exists version integer not null default 1 check (version between 1 and 99);
alter table ops.video_asks add column if not exists redo text[];  -- the platforms a new version goes to
alter table ops.video_asks add column if not exists round integer not null default 0;  -- how often he sent it back
alter table ops.video_asks drop constraint if exists video_asks_state_check;
alter table ops.video_asks add constraint video_asks_state_check check (state in
  ('asked', 'writing', 'script', 'approved', 'changes', 'making', 'made', 'redo', 'stopping', 'stopped'));

create or replace function ops.guard_video_ask() returns trigger
  language plpgsql set search_path = '' as $$
begin
  new.updated_at := now();
  if current_user <> 'ops_worker' or new.state = old.state then return new; end if;
  if (old.state, new.state) in (('asked', 'writing'), ('writing', 'script'), ('approved', 'making'),
      ('changes', 'writing'), ('making', 'made'), ('redo', 'making'), ('stopping', 'stopped'), ('asked', 'stopped')) then
    return new;
  end if;
  raise exception 'the worker cannot move a video from % to %', old.state, new.state;
end $$;

drop function if exists public.ops_video_ask(text, text[], text, text, timestamptz, text, boolean);  -- the one without a ticket
create or replace function public.ops_video_ask(p_topic text, p_channels text[], p_caption text, p_title text, p_post_at timestamptz,
                                                p_sources text, p_sources_only boolean, p_ticket text default null)
  returns text language plpgsql security definer set search_path = '' as $$
declare v_channels text[]; v_sources text := nullif(btrim(coalesce(p_sources, '')), '');
        v_topic text := nullif(btrim(coalesce(p_topic, '')), ''); v_version integer := 1;
begin
  if not public.is_waitlist_admin() then raise exception 'denied' using errcode = '42501'; end if;
  select array_agg(distinct c) into v_channels from unnest(p_channels) c;
  if p_post_at is not null and not (p_post_at > now() and p_post_at < now() + interval '28 days') then return 'bad_time'; end if;
  if (select count(*) from ops.video_asks where state not in ('made', 'stopped')) >= 10 then return 'too_many'; end if;
  if p_ticket is not null then
    perform pg_advisory_xact_lock(hashtext('ops_video/' || p_ticket));
    -- One video a ticket: its posts, its script and its file all go by the ticket's key.
    if exists (select 1 from ops.video_asks v where p_ticket in (v.source_key, v.jira_key) and v.state <> 'stopped') then return 'taken'; end if;
    -- After one that was stopped, a new file name, so the old video is never picked up for the new idea.
    select least(99, coalesce(max(v.version), 0) + 1) into v_version from ops.video_asks v where p_ticket in (v.source_key, v.jira_key);
    v_topic := coalesce(v_topic, (select nullif(btrim(t.summary), '') from ops.open_tickets t where t.jira_key = p_ticket), p_ticket);
    if char_length(v_topic) < 3 then v_topic := p_ticket; end if;
  end if;
  insert into ops.video_asks (topic, channels, caption, title, post_at, sources, sources_only, source_key, version)
  values (v_topic, v_channels, nullif(btrim(coalesce(p_caption, '')), ''), nullif(btrim(coalesce(p_title, '')), ''), p_post_at,
          v_sources, v_sources is not null and coalesce(p_sources_only, false), p_ticket, v_version);
  return 'recorded';
end $$;

-- As before, but a stop is told wherever the request was already passed on, ticket or not.
create or replace function public.ops_video_decide(p_ask uuid, p_verdict text, p_seen text, p_feedback text)
  returns text language plpgsql security definer set search_path = '' as $$
declare v ops.video_asks%rowtype;
begin
  if not public.is_waitlist_admin() then raise exception 'denied' using errcode = '42501'; end if;
  select * into v from ops.video_asks where id = p_ask for update;
  if not found then return 'gone'; end if;
  if p_verdict = 'stop' then
    if v.state in ('made', 'stopping', 'stopped') then return 'gone'; end if;
    update ops.video_asks set state = case when v.state = 'asked' then 'stopped' else 'stopping' end where id = p_ask;
    return 'recorded';
  end if;
  if v.state <> 'script' then return 'gone'; end if;
  if v.script_seen is distinct from p_seen then return 'changed'; end if;
  if p_verdict = 'approve' then
    update ops.video_asks set state = 'approved', decided_at = now(), feedback = null where id = p_ask;
  elsif p_verdict = 'changes' then
    if btrim(coalesce(p_feedback, '')) = '' then return 'no_feedback'; end if;
    update ops.video_asks set state = 'changes', feedback = left(btrim(p_feedback), 4000) where id = p_ask;
  else
    raise exception 'unknown verdict';
  end if;
  return 'recorded';
end $$;

-- His answer to a finished video that is not a yes. The posts named are the ones on his screen, each
-- with the hash of what he saw. Every one gets a "no" without a note, so no agent tries it again.
--   changes   every post of the video that still waits is taken back; a new version (p_feedback)
--             or only new words (p_caption) comes back for his yes.
--   end       these platforms are over. With none left, the ticket is closed off as well.
create or replace function public.ops_video_answer(p_approvals uuid[], p_hashes text[], p_verdict text, p_feedback text, p_caption text)
  returns text language plpgsql security definer set search_path = '' as $$
declare v ops.video_asks%rowtype; v_key text; v_keys integer; v_found integer; v_same boolean; v_targets text[]; v_left text[];
        v_feedback text := nullif(btrim(coalesce(p_feedback, '')), ''); v_caption text := nullif(btrim(coalesce(p_caption, '')), '');
begin
  if not public.is_waitlist_admin() then raise exception 'denied' using errcode = '42501'; end if;
  if p_verdict is null or p_verdict not in ('changes', 'end') then raise exception 'unknown verdict'; end if;
  if coalesce(cardinality(p_approvals), 0) not between 1 and 5 or cardinality(p_hashes) is distinct from cardinality(p_approvals) then return 'gone'; end if;
  perform 1 from ops.approvals where id = any (p_approvals) order by id for update;
  select count(distinct a.id), coalesce(bool_and(a.payload_hash is not distinct from s.hash), false), array_agg(a.params ->> 'channel' order by s.id), min(j.jira_key), count(distinct coalesce(j.jira_key, ''))
    into v_found, v_same, v_targets, v_key, v_keys
    from unnest(p_approvals, p_hashes) s(id, hash) join ops.approvals a on a.id = s.id
    join ops.runs r on r.id = a.run_id join ops.jobs j on j.id = r.job_id
    where a.state = 'waiting' and a.type = 'publish_post' and not exists (select 1 from ops.decisions d where d.approval_id = a.id);
  if v_found <> cardinality(p_approvals) or v_keys <> 1 or v_key is null or array_position(v_targets, null) is not null then return 'gone'; end if;
  if not v_same then return 'changed'; end if;
  select * into v from ops.video_asks where jira_key = v_key and state in ('making', 'made') for update;
  if not found then return 'gone'; end if;
  if p_verdict = 'changes' then
    if v_caption = coalesce(v.caption, v.script_caption) then v_caption := null; end if;
    if v_feedback is null and v_caption is null then return 'no_feedback'; end if;
    if v_feedback is not null and v.version >= 99 then return 'too_many'; end if;
    -- One that is still on its way here would arrive with the version he sends back.
    if exists (select 1 from ops.jobs j where j.jira_key = v_key and j.state in ('queued', 'running')) then return 'arriving'; end if;
    -- All of them, or one would go out with the version he sent back.
    if exists (select 1 from ops.approvals a join ops.runs r on r.id = a.run_id join ops.jobs j on j.id = r.job_id
               where j.jira_key = v_key and a.state = 'waiting' and a.type = 'publish_post' and not a.id = any (p_approvals)
                 and not exists (select 1 from ops.decisions d where d.approval_id = a.id)) then return 'changed'; end if;
  end if;
  insert into ops.decisions (approval_id, approved, feedback, payload_hash, decided_by)
    select s.id, false, null, s.hash, (nullif(current_setting('request.jwt.claims', true), '')::jsonb ->> 'sub')::uuid
    from unnest(p_approvals, p_hashes) s(id, hash);
  if p_verdict = 'changes' then
    update ops.video_asks set state = 'redo', redo = v_targets, feedback = left(v_feedback, 4000), note = null,
      round = round + 1, version = version + (v_feedback is not null)::integer, caption = coalesce(v_caption, caption) where id = v.id;
  else
    select array_agg(c) into v_left from unnest(v.channels) c where not c = any (v_targets);
    if v_left is null then update ops.video_asks set state = 'stopping', note = null where id = v.id;
    else update ops.video_asks set channels = v_left where id = v.id; end if;
  end if;
  return 'recorded';
end $$;

create or replace function public.ops_open_tickets() returns jsonb
  language plpgsql stable security definer set search_path = '' as $$
begin
  if not public.is_waitlist_admin() then raise exception 'denied' using errcode = '42501'; end if;
  return (select coalesce(jsonb_agg(jsonb_build_object('jira_key', t.jira_key, 'summary', t.summary) order by t.place), '[]')
          from ops.open_tickets t
          where not exists (select 1 from ops.video_asks v where t.jira_key in (v.source_key, v.jira_key) and v.state <> 'stopped'));
end $$;

-- The queue also says whose words a post is (an agent only rewrites its own) and which video it is of.
create or replace function public.ops_queue() returns jsonb
  language plpgsql stable security definer set search_path = '' as $$
begin
  if not public.is_waitlist_admin() then raise exception 'denied' using errcode = '42501'; end if;
  return coalesce((select jsonb_agg(to_jsonb(q) order by q.created_at) from (
    select a.id, a.type, a.target, a.preview, a.params, a.payload_hash, a.risk_level, a.checks, a.eval,
           a.created_at, r.id as run_id, r.revision, r.cost_usd, j.goal, j.jira_key, j.agent_id,
           (j.inputs ? 'text') as own_words,
           (select v.id from ops.video_asks v where v.jira_key = j.jira_key and v.state in ('making', 'made') limit 1) as video_ask
    from ops.approvals a join ops.runs r on r.id = a.run_id join ops.jobs j on j.id = r.job_id
    where a.state = 'waiting' and not exists (select 1 from ops.decisions d where d.approval_id = a.id)
  ) q), '[]'::jsonb);
end $$;

revoke all on function public.ops_video_ask(text, text[], text, text, timestamptz, text, boolean, text),
  public.ops_video_answer(uuid[], text[], text, text, text), public.ops_open_tickets(), public.ops_queue(),
  public.ops_video_decide(uuid, text, text, text) from public, anon;
grant execute on function public.ops_video_ask(text, text[], text, text, timestamptz, text, boolean, text),
  public.ops_video_answer(uuid[], text[], text, text, text), public.ops_open_tickets(), public.ops_queue(),
  public.ops_video_decide(uuid, text, text, text) to authenticated;
