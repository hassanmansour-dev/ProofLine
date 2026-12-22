-- Measured Ops: posts with a date, posts from Jira tickets, and videos that are deleted when done.
-- Apply after 0017, in the SQL editor of the portal's project. Safe to run twice. Deletes nothing.
--
-- Who gains what:
--   his session   ops_plan() reads what is scheduled and the tickets; ops_cancel() stops one post
--                 he approved that has not gone out yet; ops_jira() turns reading tickets on or off.
--   ops_worker    writes ops.tickets, and adds and removes rows of ops.media (it still cannot
--                 change one). It still cannot write a decision.
--   the storage account ops-worker@example.com (Authentication > Users > Add user): adds, reads
--                 and deletes files in the ops-media bucket, and nothing else.

create table if not exists ops.tickets (                     -- the Jira tickets the worker sees now
  jira_key   text primary key check (jira_key ~ '^[A-Z][A-Z0-9_]{1,9}-[1-9][0-9]{0,8}$'),
  summary    text not null check (char_length(summary) <= 300),
  state      text not null check (state in ('waiting', 'problem', 'queued')),
  note       text check (char_length(note) <= 500),
  updated_at timestamptz not null default now()
);
alter table ops.tickets enable row level security;
drop policy if exists worker_all on ops.tickets;
create policy worker_all on ops.tickets to ops_worker using (true) with check (true);
grant select, insert, update, delete on ops.tickets to ops_worker;

alter table ops.controls add column if not exists jira_on boolean not null default true;
alter table ops.posts add column if not exists noted_at timestamptz;  -- when its ticket was told

drop policy if exists worker_adds on ops.media;
create policy worker_adds on ops.media for insert to ops_worker with check (true);
drop policy if exists worker_deletes on ops.media;
create policy worker_deletes on ops.media for delete to ops_worker using (true);
grant insert, delete on ops.media to ops_worker;

create or replace function public.is_ops_storage() returns boolean
  language sql stable set search_path = '' as $$
  select coalesce(c ->> 'email', '') = 'ops-worker@example.com' and not coalesce((c ->> 'is_anonymous')::boolean, false)
  from (select nullif(current_setting('request.jwt.claims', true), '')::jsonb) x(c);
$$;
drop policy if exists ops_media_worker_adds on storage.objects;
create policy ops_media_worker_adds on storage.objects for insert to authenticated
  with check (bucket_id = 'ops-media' and public.is_ops_storage());
drop policy if exists ops_media_worker_reads on storage.objects;
create policy ops_media_worker_reads on storage.objects for select to authenticated
  using (bucket_id = 'ops-media' and public.is_ops_storage());
drop policy if exists ops_media_worker_deletes on storage.objects;
create policy ops_media_worker_deletes on storage.objects for delete to authenticated
  using (bucket_id = 'ops-media' and public.is_ops_storage());

-- Approved and waiting for their time, and the tickets that are not queued yet.
create or replace function public.ops_plan() returns jsonb
  language plpgsql stable security definer set search_path = '' as $$
begin
  if not public.is_waitlist_admin() then raise exception 'denied' using errcode = '42501'; end if;
  return jsonb_build_object(
    'scheduled', (select coalesce(jsonb_agg(to_jsonb(s) order by (s.params ->> 'post_at')::timestamptz), '[]') from (
       select a.id, a.type, a.target, a.preview, a.params, a.run_id, j.jira_key, d.decided_at
       from ops.approvals a join ops.decisions d on d.approval_id = a.id
       join ops.runs r on r.id = a.run_id join ops.jobs j on j.id = r.job_id
       where a.state = 'waiting' and d.approved and a.params ->> 'post_at' is not null) s),
    'tickets', (select coalesce(jsonb_agg(to_jsonb(t) order by t.jira_key), '[]') from ops.tickets t
       where t.state <> 'queued' and (select c.jira_on from ops.controls c where c.id)));
end $$;

create or replace function public.ops_jira(p_on boolean) returns boolean
  language plpgsql security definer set search_path = '' as $$
begin
  if not public.is_waitlist_admin() then raise exception 'denied' using errcode = '42501'; end if;
  update ops.controls set jira_on = p_on where id;
  return p_on;
end $$;

-- Stops a post he approved, up to the moment the worker takes it. His yes stays on record.
create or replace function public.ops_cancel(p_approval uuid) returns text
  language plpgsql security definer set search_path = '' as $$
declare n integer;
begin
  if not public.is_waitlist_admin() then raise exception 'denied' using errcode = '42501'; end if;
  update ops.approvals a set state = 'withdrawn', outcome = '{"detail": "cancelled before its time"}'
    where a.id = p_approval and a.state = 'waiting' and a.params ->> 'post_at' is not null
      and exists (select 1 from ops.decisions d where d.approval_id = a.id and d.approved);
  get diagnostics n = row_count;
  return case when n = 1 then 'recorded' else 'gone' end;
end $$;

revoke all on function public.ops_plan(), public.ops_cancel(uuid), public.ops_jira(boolean) from public, anon;
grant execute on function public.ops_plan(), public.ops_cancel(uuid), public.ops_jira(boolean) to authenticated;
