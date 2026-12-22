-- Measured Ops: a video on a post. Apply after 0015, in the SQL editor of the portal's project.
-- Safe to run twice. Adds, changes nothing that is there.
--
-- The file goes from his browser straight into a private storage bucket. Only a signed-in admin can
-- add or read one, and nobody can change or replace one, so the video he watched is the video that is
-- posted. The worker has no storage key: it reads one expiring link per video from ops.media.

create table if not exists ops.media (
  path       text primary key check (path ~ '^[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}\.mp4$'),
  name       text not null check (char_length(name) between 1 and 200),
  size       bigint not null check (size > 0),
  link       text not null check (link ~ '^https://[^[:space:]]+$' and char_length(link) <= 4000),
  expires_at timestamptz not null,
  created_at timestamptz not null default now()
);
alter table ops.media enable row level security;
drop policy if exists worker_reads on ops.media;
create policy worker_reads on ops.media for select to ops_worker using (true);
grant select on ops.media to ops_worker;

insert into storage.buckets (id, name, public, allowed_mime_types)
values ('ops-media', 'ops-media', false, array['video/mp4'])
on conflict (id) do update set public = false, allowed_mime_types = excluded.allowed_mime_types;

-- Add and read. No update and no delete policy: a stored file never changes.
drop policy if exists ops_media_admin_adds on storage.objects;
create policy ops_media_admin_adds on storage.objects for insert to authenticated
  with check (bucket_id = 'ops-media' and public.is_waitlist_admin());
drop policy if exists ops_media_admin_reads on storage.objects;
create policy ops_media_admin_reads on storage.objects for select to authenticated
  using (bucket_id = 'ops-media' and public.is_waitlist_admin());

-- The portal calls this once the file is stored and it holds a signed link to it.
create or replace function public.ops_add_media(p_path text, p_name text, p_size bigint, p_link text, p_seconds integer)
  returns text language plpgsql security definer set search_path = '' as $$
begin
  if not public.is_waitlist_admin() then raise exception 'denied' using errcode = '42501'; end if;
  insert into ops.media (path, name, size, link, expires_at)
  values (p_path, p_name, p_size, p_link, now() + make_interval(secs => least(greatest(p_seconds, 0), 2592000)))
  on conflict (path) do update set link = excluded.link, expires_at = excluded.expires_at;
  return 'recorded';
end $$;
revoke all on function public.ops_add_media(text, text, bigint, text, integer) from public, anon;
grant execute on function public.ops_add_media(text, text, bigint, text, integer) to authenticated;
