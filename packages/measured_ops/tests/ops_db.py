"""A fresh database with the ops schema for one test (ADR-0024), and what /admin does to it.

`tests/sql/ops_schema.sql` is a copy of the portal's migration. The schema is applied as the
test server's admin; the code under test then connects as `ops_worker`, with the same
rights it has for real, so a missing grant or a forbidden write fails here.
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit, urlunsplit
from uuid import UUID, uuid4

import psycopg
from psycopg import sql

SCHEMA = Path(__file__).parent / "sql" / "ops_schema.sql"
MEDIA = SCHEMA.with_name("ops_media.sql")
SCHEDULE = SCHEMA.with_name("ops_schedule.sql")
VIDEOS = SCHEMA.with_name("ops_videos.sql")
CHOICES = SCHEMA.with_name("ops_video_choices.sql")
PASSWORD = "test-only"
CLAIMS = json.dumps({"sub": "00000000-0000-0000-0000-0000000000aa"})
STAND_INS = """
do $$ begin
  if not exists (select 1 from pg_roles where rolname = 'anon') then create role anon; end if;
  if not exists (select 1 from pg_roles where rolname = 'authenticated') then
    create role authenticated;
  end if;
end $$;
create function public.is_waitlist_admin() returns boolean language sql stable
  as $f$ select coalesce(current_setting('test.admin', true), '') = 'yes' $f$;
create schema storage;
create table storage.buckets (id text primary key, name text, public boolean,
  allowed_mime_types text[]);
create table storage.objects (bucket_id text, name text);
alter table storage.objects enable row level security;
"""


def _with(url: str, *, database: str, user: str | None = None) -> str:
    parts = urlsplit(url)
    netloc = parts.netloc
    if user is not None:
        netloc = f"{user}:{PASSWORD}@{parts.netloc.rpartition('@')[2]}"
    return urlunsplit((parts.scheme, netloc, f"/{database}", "", ""))


class OpsDb:
    """The worker's URL, and the admin page's calls."""

    def __init__(self, admin_url: str, worker_url: str) -> None:
        self.admin_url = admin_url
        self.worker_url = worker_url

    def sql(self, query: str, *params: Any) -> list[Any]:
        with psycopg.connect(self.admin_url, autocommit=True) as conn:
            cur = conn.execute(query, params)
            return cur.fetchall() if cur.description else []

    def rpc(self, call: str, *params: Any) -> Any:
        """One of the portal's functions, as his signed-in session calls it."""
        with psycopg.connect(self.admin_url, autocommit=True) as conn:
            conn.execute("set test.admin = 'yes'; set role authenticated")
            conn.execute("select set_config('request.jwt.claims', %s, false)", (CLAIMS,))
            row = conn.execute(f"select public.{call}", params).fetchone()  # type: ignore[arg-type]
            assert row is not None
            return row[0]

    def queue(self) -> list[dict[str, Any]]:
        items: list[dict[str, Any]] = self.rpc("ops_queue()")
        return items

    def decide(self, item: dict[str, Any], approved: bool, feedback: str | None = None) -> str:
        answer: str = self.rpc(
            "ops_decide(%s, %s, %s, %s)",
            UUID(item["id"]),
            approved,
            item["payload_hash"],
            feedback,
        )
        return answer

    def enqueue(self, agent: str, goal: str, inputs: dict[str, Any] | None = None) -> UUID:
        job: UUID = self.rpc(
            "ops_enqueue(%s, %s, %s::jsonb, null)", agent, goal, json.dumps(inputs or {})
        )
        return job

    def kill(self, on: bool, reason: str | None = None) -> None:
        self.rpc("ops_kill(%s, %s)", on, reason)


@contextmanager
def ops_database(server_url: str) -> Iterator[OpsDb]:
    name = f"ops_t_{uuid4().hex[:12]}"
    ident = sql.Identifier(name)
    with psycopg.connect(server_url, autocommit=True) as conn:
        conn.execute(sql.SQL("create database {}").format(ident))
    admin_url = _with(server_url, database=name)
    parts, server = urlsplit(admin_url), urlsplit(server_url)
    admin_url = urlunsplit((parts.scheme, server.netloc, f"/{name}", server.query, ""))
    try:
        with psycopg.connect(admin_url, autocommit=True) as conn:
            conn.execute(STAND_INS)
            conn.execute(SCHEMA.read_bytes())
            conn.execute(MEDIA.read_bytes())
            conn.execute(SCHEDULE.read_bytes())
            conn.execute(VIDEOS.read_bytes())
            conn.execute(CHOICES.read_bytes())
            conn.execute(sql.SQL("alter role ops_worker password {}").format(sql.Literal(PASSWORD)))
        yield OpsDb(admin_url, _with(server_url, database=name, user="ops_worker"))
    finally:
        with psycopg.connect(server_url, autocommit=True) as conn:
            conn.execute(sql.SQL("drop database {} with (force)").format(ident))
