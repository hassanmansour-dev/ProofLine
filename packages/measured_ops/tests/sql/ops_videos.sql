-- Measured Ops: a video he asks for in Ops. Apply after 0018, in the SQL editor of the portal's
-- project. Safe to run twice. Deletes nothing.
--
-- He gives a topic and ticks the platforms, and may name sources to work from. The worker opens a Jira ticket for it, the video maker
-- writes a script there, and the script waits here for his yes. Only then is the video made. The
-- finished video comes back as ordinary posts, each with its own approval: nothing here posts.
--
-- Who gains what:
--   his session   ops_video_ask() asks for one, ops_videos() reads them, ops_video_decide() says
--                 yes to a script, asks for changes, or stops the video.
--   ops_worker    reads the asks and moves them along. It cannot add one, and it cannot move one
--                 past a script without his yes (the trigger below).

create table if not exists ops.video_asks (
  id             uuid primary key default gen_random_uuid(),
  topic          text not null check (char_length(topic) between 3 and 1000),
  caption        text check (char_length(caption) between 1 and 3000),     -- null: written with the script
  title          text check (char_length(title) between 1 and 100 and title !~ '[<>\r\n]'),
  channels       text[] not null check (cardinality(channels) between 1 and 5
                   and channels <@ array['linkedin_personal', 'linkedin_page', 'tiktok', 'reels', 'youtube']),
  post_at        timestamptz,
  state          text not null default 'asked' check (state in
                   ('asked', 'writing', 'script', 'approved', 'changes', 'making', 'made', 'stopping', 'stopped')),
  jira_key       text check (jira_key ~ '^[A-Z][A-Z0-9_]{1,9}-[1-9][0-9]{0,8}$'),
  script         text check (char_length(script) <= 20000),
  script_caption text check (char_length(script_caption) <= 3000),
  script_seen    text check (char_length(script_seen) <= 40),               -- the Jira comment it came from
  feedback       text check (char_length(feedback) <= 4000),
  note           text check (char_length(note) <= 500),
  decided_at     timestamptz,                                               -- his yes to the script
  created_at     timestamptz not null default now(),
  updated_at     timestamptz not null default now()
);
-- What to work from, one link or name a line. sources_only: nothing else may be used.
alter table ops.video_asks add column if not exists sources text check (char_length(sources) between 1 and 2000);
alter table ops.video_asks add column if not exists sources_only boolean not null default false;
alter table ops.video_asks enable row level security;
drop policy if exists worker_reads on ops.video_asks;
create policy worker_reads on ops.video_asks for select to ops_worker using (true);
drop policy if exists worker_moves on ops.video_asks;
create policy worker_moves on ops.video_asks for update to ops_worker using (true) with check (true);
grant select on ops.video_asks to ops_worker;
grant update (state, jira_key, script, script_caption, script_seen, note) on ops.video_asks to ops_worker;

-- What the worker may do with the state: forward along the line, and never past a script by itself.
-- "approved", "changes" and "stopping" are his: only the functions below write them.
create or replace function ops.guard_video_ask() returns trigger
  language plpgsql set search_path = '' as $$
begin
  new.updated_at := now();
  if current_user <> 'ops_worker' or new.state = old.state then return new; end if;
  if (old.state, new.state) in (('asked', 'writing'), ('writing', 'script'), ('approved', 'making'),
      ('changes', 'writing'), ('making', 'made'), ('stopping', 'stopped'), ('asked', 'stopped')) then
    return new;
  end if;
  raise exception 'the worker cannot move a video from % to %', old.state, new.state;
end $$;
drop trigger if exists video_asks_guard on ops.video_asks;
create trigger video_asks_guard before update on ops.video_asks
  for each row execute function ops.guard_video_ask();

drop function if exists public.ops_video_ask(text, text[], text, text, timestamptz);  -- the first version, without sources
create or replace function public.ops_video_ask(p_topic text, p_channels text[], p_caption text, p_title text, p_post_at timestamptz,
                                                p_sources text, p_sources_only boolean)
  returns text language plpgsql security definer set search_path = '' as $$
declare v_channels text[]; v_sources text := nullif(btrim(coalesce(p_sources, '')), '');
begin
  if not public.is_waitlist_admin() then raise exception 'denied' using errcode = '42501'; end if;
  select array_agg(distinct c) into v_channels from unnest(p_channels) c;
  if p_post_at is not null and not (p_post_at > now() and p_post_at < now() + interval '28 days') then return 'bad_time'; end if;
  if (select count(*) from ops.video_asks where state not in ('made', 'stopped')) >= 10 then return 'too_many'; end if;
  insert into ops.video_asks (topic, channels, caption, title, post_at, sources, sources_only)
  values (btrim(p_topic), v_channels, nullif(btrim(coalesce(p_caption, '')), ''), nullif(btrim(coalesce(p_title, '')), ''), p_post_at,
          v_sources, v_sources is not null and coalesce(p_sources_only, false));
  return 'recorded';
end $$;

-- The ones under way, and the ones that ended in the last three days.
create or replace function public.ops_videos() returns jsonb
  language plpgsql stable security definer set search_path = '' as $$
begin
  if not public.is_waitlist_admin() then raise exception 'denied' using errcode = '42501'; end if;
  return (select coalesce(jsonb_agg(to_jsonb(v) order by v.created_at desc), '[]') from ops.video_asks v
          where v.state not in ('made', 'stopped') or v.updated_at > now() - interval '3 days');
end $$;

-- p_verdict: approve (the script on his screen, named by p_seen), changes (with what to change), stop.
create or replace function public.ops_video_decide(p_ask uuid, p_verdict text, p_seen text, p_feedback text)
  returns text language plpgsql security definer set search_path = '' as $$
declare v ops.video_asks%rowtype;
begin
  if not public.is_waitlist_admin() then raise exception 'denied' using errcode = '42501'; end if;
  select * into v from ops.video_asks where id = p_ask for update;
  if not found then return 'gone'; end if;
  if p_verdict = 'stop' then
    if v.state in ('made', 'stopping', 'stopped') then return 'gone'; end if;
    update ops.video_asks set state = case when v.jira_key is null then 'stopped' else 'stopping' end where id = p_ask;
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

revoke all on function public.ops_video_ask(text, text[], text, text, timestamptz, text, boolean), public.ops_videos(), public.ops_video_decide(uuid, text, text, text) from public, anon;
grant execute on function public.ops_video_ask(text, text[], text, text, timestamptz, text, boolean), public.ops_videos(), public.ops_video_decide(uuid, text, text, text) to authenticated;
