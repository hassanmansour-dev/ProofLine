"""The `ops` schema in Postgres (ADR-0024): what /admin shows, and the one thing only a
person writes, a decision.

The tables, their checks and the functions /admin calls live in one migration, in the
Measured portal's repo (`supabase/migrations/0015_ops.sql`; a copy for the tests is in
`tests/sql/`). This module is the worker's side. It connects as `ops_worker`, a login that
can read `ops.decisions` and can't write there: no code in this process can record an
approval, whatever it tries.

LangGraph's checkpoints stay the source of truth for a run. Everything written here is a
projection of them, written so that repeating it changes nothing.

`OpsStore` is the port; `PgOpsStore` the adapter; tests use a fake. Contract ids are 32 hex
characters and the columns are `uuid`: ids are converted at this boundary only.
"""

from __future__ import annotations

import hashlib
import json
import os
from collections.abc import AsyncIterator, Mapping, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Literal, Protocol
from uuid import NAMESPACE_URL, UUID, uuid5

from measured_ops.contracts import ActionOutcome, PendingAction
from measured_ops.digest import Digest

ENV = "MEASURED_OPS_DB_URL"
LOCK_KEY = 0x6D6F7073  # "mops": one worker per database
JOB_NAMESPACE = uuid5(NAMESPACE_URL, "measured-ops/jobs")

RunStatus = Literal["running", "waiting", "succeeded", "failed", "stopped"]
ApprovalState = Literal[
    "waiting", "resumed", "applied", "manual", "rejected", "failed", "withdrawn"
]
AgentKind = Literal["agent", "node", "executor"]


def payload_hash(action: PendingAction) -> str:
    """What the human approves: SHA-256 of the action's type, target, preview and params as
    JSON with sorted keys, no spaces, UTF-8. /admin sends back the one it showed."""
    blob = json.dumps(
        {
            "type": action.type,
            "target": action.target,
            "preview": action.preview,
            "params": action.params,
        },
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    )
    return hashlib.sha256(blob.encode()).hexdigest()


@dataclass(frozen=True)
class Job:
    """One row of `ops.jobs` this worker has claimed, with its run."""

    id: str
    agent: str
    goal: str
    inputs: Mapping[str, Any]
    thread_id: str
    run_id: str
    jira_key: str | None = None
    attempts: int = 0  # starts in a row without progress, kept in the row across restarts


@dataclass(frozen=True)
class RecordedDecision:
    """His tap, as the database holds it."""

    approved: bool
    feedback: str | None
    payload_hash: str
    cancelled: bool = False  # he stopped it after his yes, or it was too late to send
    at: datetime | None = None
    taken: bool = False  # the worker started on it: it may have run already


@dataclass(frozen=True)
class RunUpdate:
    status: RunStatus
    revision: int = 0
    calls: int = 0
    tokens: int = 0
    cost_usd: float | None = None  # None: unknown, never zero
    error: str | None = None

    @property
    def finished(self) -> bool:
        return self.status in ("succeeded", "failed")


@dataclass(frozen=True)
class AgentRow:
    id: str
    name: str
    kind: AgentKind
    model: str | None = None
    tools: tuple[str, ...] = ()


@dataclass(frozen=True)
class TicketRow:
    key: str
    summary: str
    state: Literal["waiting", "problem", "queued"]
    note: str | None = None


@dataclass(frozen=True)
class VideoAsk:
    """A video he asked for in /admin, and where it is."""

    id: str
    topic: str
    caption: str | None  # None: it comes with the script
    title: str | None
    channels: tuple[str, ...]
    post_at: datetime | None
    state: str
    jira_key: str | None
    script_caption: str | None
    script_seen: str | None
    feedback: str | None
    note: str | None
    sources: str | None = None  # what to work from, one a line
    sources_only: bool = False  # nothing else may be used
    script: str | None = None
    source_key: str | None = None  # the ticket he started from; None: without one
    version: int = 1  # of the finished video: each change he asks for is a new file
    round: int = 0  # how often he sent the finished video back
    redo: tuple[str, ...] = ()  # the platforms a new version goes to


@dataclass(frozen=True)
class UntoldPost:
    id: str
    jira_key: str
    channel: str
    connector: str
    external_id: str | None
    url: str | None
    posted_at: datetime


class OpsStore(Protocol):
    async def register(self, agents: Sequence[AgentRow]) -> None: ...

    async def heartbeat(self, version: str, note: str | None) -> None: ...

    async def kill_reason(self) -> str | None: ...

    async def claim(self) -> Job | None: ...

    async def open_jobs(self) -> list[Job]: ...

    async def count_start(self, job: Job) -> None: ...

    async def update_run(self, job: Job, update: RunUpdate) -> None: ...

    async def give_up(self, job: Job, error: str) -> None: ...

    async def approval_exists(self, action_id: str) -> bool: ...

    async def add_approval(
        self,
        job: Job,
        action: PendingAction,
        interrupt_id: str,
        *,
        checks: Sequence[Mapping[str, Any]],
        scores: Mapping[str, Any] | None,
    ) -> None: ...

    async def decision(self, action_id: str) -> RecordedDecision | None: ...

    async def take(self, action_id: str) -> bool: ...

    async def scheduled(self) -> dict[str, str]: ...

    async def settle(
        self, action_id: str, state: ApprovalState, outcome: Mapping[str, Any] | None = None
    ) -> None: ...

    async def record_write(
        self, job: Job, action: PendingAction, outcome: ActionOutcome, *, approved: bool
    ) -> None: ...

    async def add_post(
        self, job: Job, action: PendingAction, outcome: ActionOutcome, *, by_hand: bool
    ) -> None: ...

    async def add_digest(self, digest: Digest) -> None: ...

    async def purge(self) -> int: ...


def db_url_from_env() -> str:
    """`MEASURED_OPS_DB_URL`, the `ops_worker` login. Raises if it isn't a Postgres URL."""
    url = os.environ.get(ENV, "").strip()
    if not url.startswith(("postgresql://", "postgres://")):
        raise ValueError(f"{ENV} must be a postgresql:// URL for the ops_worker login")
    return url


def kill_reason_now(url: str) -> str | None:
    """The switch in `ops.controls`, read on a connection of its own. Blocking, with short
    timeouts: `KillSwitch.check` is called right before a model call or a write, and must
    see the row as it is now. Raises if the database can't be read."""
    import psycopg

    with psycopg.connect(url, connect_timeout=5, prepare_threshold=None) as conn:
        conn.execute("set local statement_timeout = '5s'")
        row = conn.execute("select killed, reason from ops.controls where id").fetchone()
    return _reason(row)


def _reason(row: Any) -> str | None:
    if row is None:
        raise RuntimeError("ops.controls is empty: the kill switch can't be read")
    killed, reason = row
    return (reason or "(no reason given)") if killed else None


class PgOpsStore:
    """`OpsStore` on Postgres, through a small pool. Open it with `open_store(url)`."""

    def __init__(self, pool: Any) -> None:
        self._pool = pool

    async def _run(self, sql: str, params: Sequence[Any] = ()) -> Any:
        async with self._pool.connection() as conn:
            return await conn.execute(sql, params)

    async def _one(self, sql: str, params: Sequence[Any] = ()) -> Any:
        async with self._pool.connection() as conn:
            return await (await conn.execute(sql, params)).fetchone()

    async def _all(self, sql: str, params: Sequence[Any] = ()) -> list[Any]:
        async with self._pool.connection() as conn:
            rows: list[Any] = await (await conn.execute(sql, params)).fetchall()
            return rows

    async def register(self, agents: Sequence[AgentRow]) -> None:
        for a in agents:
            # `status` is Hassan's (off, review, on): set once, never overwritten here.
            await self._run(
                "insert into ops.agents (id, name, kind, model, tools, status) "
                "values (%s, %s, %s, %s, %s, 'review') on conflict (id) do update set "
                "name = excluded.name, kind = excluded.kind, model = excluded.model, "
                "tools = excluded.tools, updated_at = now()",
                (a.id, a.name, a.kind, a.model, list(a.tools)),
            )

    async def heartbeat(self, version: str, note: str | None) -> None:
        await self._run(
            "insert into ops.worker (id, seen_at, version, note) values (true, now(), %s, %s) "
            "on conflict (id) do update set seen_at = now(), version = excluded.version, "
            "note = excluded.note",
            (version, note),
        )

    async def kill_reason(self) -> str | None:
        return _reason(await self._one("select killed, reason from ops.controls where id"))

    async def claim(self) -> Job | None:
        """The oldest queued job of an agent that isn't off, with its run, in one step."""
        async with self._pool.connection() as conn, conn.transaction():
            row = await (
                await conn.execute(
                    "update ops.jobs set state = 'running', updated_at = now() where id = ("
                    " select j.id from ops.jobs j join ops.agents a on a.id = j.agent_id"
                    " where j.state = 'queued' and a.status <> 'off'"
                    " order by j.created_at limit 1 for update of j skip locked)"
                    " returning id, agent_id, goal, inputs, jira_key"
                )
            ).fetchone()
            if row is None:
                return None
            thread_id = f"ops-{row[0].hex}"  # one thread per job: a revision stays in it
            run = await (
                await conn.execute(
                    "insert into ops.runs (job_id, thread_id, agent_id) values (%s, %s, %s)"
                    " returning id",
                    (row[0], thread_id, row[1]),
                )
            ).fetchone()
        return Job(row[0].hex, row[1], row[2], row[3], thread_id, run[0].hex, row[4])

    async def open_jobs(self) -> list[Job]:
        rows = await self._all(
            "select j.id, j.agent_id, j.goal, j.inputs, r.thread_id, r.id, j.jira_key, r.attempts"
            " from ops.runs r join ops.jobs j on j.id = r.job_id"
            " where r.status in ('running', 'waiting', 'stopped') order by r.started_at"
        )
        return [Job(r[0].hex, r[1], r[2], r[3], r[4], r[5].hex, r[6], r[7]) for r in rows]

    async def count_start(self, job: Job) -> None:
        """Before every start, so a worker that keeps crashing runs out of tries."""
        await self._run(
            "update ops.runs set attempts = attempts + 1 where id = %s", (UUID(job.run_id),)
        )

    async def update_run(self, job: Job, update: RunUpdate) -> None:
        job_state = {
            "running": "running",
            "stopped": "running",
            "waiting": "waiting",
            "succeeded": "done",
            "failed": "failed",
        }[update.status]
        async with self._pool.connection() as conn, conn.transaction():
            await conn.execute(
                "update ops.runs set status = %s, revision = %s, calls = %s, tokens = %s,"
                " cost_usd = %s, error = %s, attempts = case when %s then attempts else 0 end,"
                " finished_at = case when %s then coalesce(finished_at, now()) end where id = %s",
                (
                    update.status,
                    update.revision,
                    update.calls,
                    update.tokens,
                    update.cost_usd,
                    update.error,
                    update.status in ("running", "stopped"),  # no progress: the count stays
                    update.finished,
                    UUID(job.run_id),
                ),
            )
            await conn.execute(
                "update ops.jobs set state = %s, updated_at = now()"
                " where id = %s and state is distinct from %s",
                (job_state, UUID(job.id), job_state),
            )

    async def give_up(self, job: Job, error: str) -> None:
        """End a run whose state can't be read. What it spent so far stays in its row, and
        nothing of it keeps waiting for him."""
        run_id = UUID(job.run_id)
        async with self._pool.connection() as conn, conn.transaction():
            await conn.execute(
                "update ops.runs set status = 'failed', error = %s, finished_at = now()"
                " where id = %s",
                (error, run_id),
            )
            await conn.execute(
                "update ops.approvals set state = case state when 'waiting' then 'withdrawn'"
                " else 'failed' end where run_id = %s and state in ('waiting', 'resumed')",
                (run_id,),
            )
            await conn.execute(
                "update ops.jobs set state = 'failed', updated_at = now() where id = %s",
                (UUID(job.id),),
            )

    async def approval_exists(self, action_id: str) -> bool:
        row = await self._one("select 1 from ops.approvals where id = %s", (UUID(action_id),))
        return row is not None

    async def add_approval(
        self,
        job: Job,
        action: PendingAction,
        interrupt_id: str,
        *,
        checks: Sequence[Mapping[str, Any]],
        scores: Mapping[str, Any] | None,
    ) -> None:
        from psycopg.types.json import Jsonb

        await self._run(
            "insert into ops.approvals (id, run_id, interrupt_id, type, target, preview, params,"
            " payload_hash, risk_level, checks, eval)"
            " values (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s) on conflict (id) do nothing",
            (
                UUID(action.id),
                UUID(job.run_id),
                interrupt_id,
                action.type,
                action.target,
                action.preview,
                Jsonb(action.params),
                payload_hash(action),
                action.risk_level,
                Jsonb([dict(c) for c in checks]),
                None if scores is None else Jsonb(dict(scores)),
            ),
        )

    async def decision(self, action_id: str) -> RecordedDecision | None:
        row = await self._one(
            "select d.approved, d.feedback, d.payload_hash, a.state = 'withdrawn', d.decided_at,"
            " a.state = 'resumed'"
            " from ops.decisions d join ops.approvals a on a.id = d.approval_id"
            " where d.approval_id = %s",
            (UUID(action_id),),
        )
        return None if row is None else RecordedDecision(*row)

    async def take(self, action_id: str) -> bool:
        """Claim an approved action right before it runs. False: he cancelled it first. After
        this he can't, so what runs is what he still wants."""
        row = await self._one(
            "update ops.approvals set state = 'resumed' where id = %s"
            " and state in ('waiting', 'resumed') returning 1",
            (UUID(action_id),),
        )
        return row is not None

    async def scheduled(self) -> dict[str, str]:
        """Approved posts waiting for their time: action id → that time."""
        rows = await self._all(
            "select a.id, a.params ->> 'post_at' from ops.approvals a"
            " join ops.decisions d on d.approval_id = a.id and d.approved"
            " where a.state = 'waiting' and a.params ->> 'post_at' is not null"
        )
        return {r[0].hex: r[1] for r in rows}

    async def settle(
        self, action_id: str, state: ApprovalState, outcome: Mapping[str, Any] | None = None
    ) -> None:
        from psycopg.types.json import Jsonb

        await self._run(
            "update ops.approvals set state = %s, outcome = coalesce(%s, outcome)"
            " where id = %s and state in ('waiting', 'resumed') and state <> %s",
            (state, None if outcome is None else Jsonb(dict(outcome)), UUID(action_id), state),
        )

    async def record_write(
        self, job: Job, action: PendingAction, outcome: ActionOutcome, *, approved: bool
    ) -> None:
        await self._run(
            "insert into ops.tool_calls (run_id, approval_id, server, tool, mode,"
            " idempotency_key, status, ref) select %s, %s, 'executor', %s, 'write', %s, %s, %s"
            " where not exists (select 1 from ops.tool_calls where idempotency_key = %s)",
            (
                UUID(job.run_id),
                UUID(action.id) if approved else None,
                action.type,
                action.id,
                "ok" if outcome.status == "applied" else "already_applied",
                outcome.ref,
                action.id,
            ),
        )

    async def add_post(
        self, job: Job, action: PendingAction, outcome: ActionOutcome, *, by_hand: bool
    ) -> None:
        channel = str(action.params.get("channel") or "by hand")
        link = outcome.ref if (outcome.ref or "").startswith("https://") else None
        await self._run(
            "insert into ops.posts (approval_id, channel, connector, external_id, url, jira_key,"
            " posted_at) values (%s, %s, %s, %s, %s, %s, case when %s then null else now() end)"
            " on conflict (approval_id) do nothing",
            (
                UUID(action.id),
                channel,
                "manual" if by_hand else str(action.params.get("connector") or "buffer"),
                None if by_hand else outcome.ref,
                link,
                job.jira_key,
                by_hand,
            ),
        )

    async def add_digest(self, digest: Digest) -> None:
        await self._run(
            "insert into ops.digests (created_at, markdown, waiting, stopped)"
            " values (%s, %s, %s, %s)",
            (digest.created_at, digest.markdown[:100_000], digest.waiting, digest.stopped),
        )

    async def purge(self) -> int:
        """Finished work past its retention, then the graph's checkpoints of those runs."""
        row = await self._one("select ops.purge()")
        for table in ("checkpoint_writes", "checkpoint_blobs", "checkpoints"):
            await self._run(
                f"delete from ops_graph.{table} c where c.thread_id like 'ops-%%'"
                " and not exists (select 1 from ops.runs r where r.thread_id = c.thread_id)",
            )
        return int(row[0])

    # ---- posts from tickets, and stored videos (ADR-0029) --------------------------------

    async def ticket_posts(self, jira_key: str) -> dict[str, str]:
        """Channel → "posted" (or handed over to post) or "open", for this ticket's jobs. A
        channel whose jobs all ended without a post isn't here."""
        rows = await self._all(
            "select j.inputs ->> 'channel', bool_or(p.id is not null),"
            " bool_or(j.state in ('queued', 'running', 'waiting')) from ops.jobs j"
            " left join ops.runs r on r.job_id = j.id left join ops.approvals a on a.run_id = r.id"
            " left join ops.posts p on p.approval_id = a.id"
            " where j.jira_key = %s and j.inputs ? 'channel' group by 1",
            (jira_key,),
        )
        return {r[0]: "posted" if r[1] else "open" for r in rows if r[1] or r[2]}

    async def jira_on(self) -> bool:
        """His switch in /admin: off, no ticket is read. What is queued already goes on."""
        row = await self._one("select jira_on from ops.controls where id")
        return row is not None and row[0]

    async def video_asks(self, *, ticketed: bool = False) -> list[VideoAsk]:
        """The videos he asked for that still need a step. With `ticketed`: the ones whose ticket
        is read as a post, and before them the ones that ended in the last hour, because Jira's
        search can list a ticket for a while after its label is gone. None where the table isn't."""
        import psycopg

        which = "state not in ('script', 'made', 'stopped')"
        if ticketed:
            which = (
                "jira_key is not null and (state in ('making', 'made', 'redo') or (state in"
                " ('stopping', 'stopped') and updated_at > now() - interval '1 hour'))"
            )
        try:
            rows = await self._all(
                "select id::text, topic, caption, title, channels, post_at, state, jira_key,"
                " script_caption, script_seen, feedback, note, sources, sources_only, script,"
                " source_key, version, round, coalesce(redo, '{}') from ops.video_asks"
                f" where {which} order by state in ('stopping', 'stopped') desc, created_at"
            )
        except (
            psycopg.errors.UndefinedTable,
            psycopg.errors.UndefinedColumn,
            psycopg.errors.InsufficientPrivilege,
        ):
            return []
        fixed: list[list[Any]] = [[tuple(x) if isinstance(x, list) else x for x in r] for r in rows]
        return [VideoAsk(*r) for r in fixed]

    async def settling(self, jira_key: str) -> bool:
        """A post of this ticket he said no to is still being closed: it counts as open."""
        row = await self._one(
            "select exists (select 1 from ops.jobs j join ops.runs r on r.job_id = j.id"
            " join ops.approvals a on a.run_id = r.id join ops.decisions d on d.approval_id = a.id"
            " where j.jira_key = %s and j.state in ('queued', 'running', 'waiting')"
            " and not d.approved)",
            (jira_key,),
        )
        return bool(row and row[0])

    async def show_open_tickets(self, tickets: Sequence[tuple[str, str]]) -> None:
        """The tickets he can start a video from (key, summary). Nothing where the table isn't."""
        import psycopg

        try:
            async with self._pool.connection() as conn, conn.transaction():
                await conn.execute(
                    "delete from ops.open_tickets where jira_key <> all(%s)",
                    ([key for key, _ in tickets],),
                )
                for place, (key, summary) in enumerate(tickets):
                    await conn.execute(
                        "insert into ops.open_tickets (jira_key, summary, place) values (%s, %s, %s)"
                        " on conflict (jira_key) do update set summary = excluded.summary,"
                        " place = excluded.place, updated_at = now()",
                        (key, summary[:300], place),
                    )
        except (psycopg.errors.UndefinedTable, psycopg.errors.InsufficientPrivilege):
            return

    async def move_video(self, ask: VideoAsk, state: str, **changed: str | None) -> bool:
        """One step along. False: it was moved meanwhile, by him or by another pass. What may
        follow what is the database's rule, not this method's."""
        allowed = {"jira_key", "script", "script_caption", "script_seen", "note"}
        if unknown := set(changed) - allowed:
            raise ValueError(f"not the worker's to write: {sorted(unknown)}")
        names = ["state", *changed]
        sets = ", ".join(f"{n} = %s" for n in names)  # names are from the set above
        async with self._pool.connection() as conn:
            cur = await conn.execute(
                f"update ops.video_asks set {sets} where id = %s and state = %s",
                (state, *changed.values(), ask.id, ask.state),
            )
            return bool(cur.rowcount == 1)

    async def show_tickets(self, tickets: Sequence[TicketRow]) -> None:
        """What /admin says about each ticket. The ones no longer listed go."""
        async with self._pool.connection() as conn, conn.transaction():
            await conn.execute(
                "delete from ops.tickets where jira_key <> all(%s)", ([t.key for t in tickets],)
            )
            for t in tickets:
                await conn.execute(
                    "insert into ops.tickets (jira_key, summary, state, note)"
                    " values (%s, %s, %s, %s) on conflict (jira_key) do update set"
                    " summary = excluded.summary, state = excluded.state, note = excluded.note,"
                    " updated_at = now()",
                    (t.key, t.summary[:300], t.state, t.note[:500] if t.note else None),
                )

    async def untold_posts(self) -> list[UntoldPost]:
        """Posts that are out and whose ticket hasn't been told."""
        rows = await self._all(
            "select id, jira_key, channel, connector, external_id, url, posted_at from ops.posts"
            " where jira_key is not null and posted_at is not null and noted_at is null"
            " order by posted_at limit 20"
        )
        return [UntoldPost(r[0].hex, *r[1:]) for r in rows]

    async def told(self, post_id: str, url: str | None) -> None:
        await self._run(
            "update ops.posts set noted_at = now(), url = coalesce(url, %s) where id = %s",
            (url, UUID(post_id)),
        )

    async def has_media(self, path: str) -> bool:
        row = await self._one(
            "select 1 from ops.media where path = %s and expires_at > now() + interval '28 days'",
            (path,),
        )
        return row is not None

    async def add_media(self, path: str, name: str, size: int, link: str, days: int) -> None:
        """A stored video and its link. An older link to the same file is replaced."""
        async with self._pool.connection() as conn, conn.transaction():
            await conn.execute("delete from ops.media where path = %s", (path,))
            await conn.execute(
                "insert into ops.media (path, name, size, link, expires_at)"
                " values (%s, %s, %s, %s, now() + make_interval(days => %s))",
                (path, name, size, link, days),
            )

    async def media_in_use(self) -> set[str]:
        """Videos something still needs: an open job, one that ended in the last day (Buffer
        fetches the file after it says yes), or a post he makes by hand, for 30 days."""
        rows = await self._all(
            "select inputs -> 'video' ->> 'path' from ops.jobs"
            " where inputs -> 'video' ->> 'path' is not null and (state in ('queued', 'running',"
            " 'waiting') or updated_at > now() - interval '1 day')"
            " union select a.params -> 'video' ->> 'path' from ops.posts p"
            " join ops.approvals a on a.id = p.approval_id where p.posted_at is null"
            " and p.created_at > now() - interval '30 days'"
            " and a.params -> 'video' ->> 'path' is not null"
        )
        return {r[0] for r in rows}

    async def forget_media(self, paths: Sequence[str]) -> None:
        await self._run("delete from ops.media where path = any(%s)", (list(paths),))

    # ---- the orchestrator's queue (C6) --------------------------------------------------

    async def find(self, key: str) -> str | None:
        job_id = uuid5(JOB_NAMESPACE, key)
        row = await self._one("select 1 from ops.jobs where id = %s", (job_id,))
        return None if row is None else job_id.hex

    async def failed(self, key: str) -> bool:
        row = await self._one(
            "select 1 from ops.jobs where id = %s and state = 'failed'",
            (uuid5(JOB_NAMESPACE, key),),
        )
        return row is not None

    async def enqueue(
        self,
        key: str,
        agent: str,
        goal: str,
        inputs: Mapping[str, Any],
        jira_key: str | None = None,
        *,
        source: Literal["orchestrator", "schedule"] = "orchestrator",
    ) -> str:
        """Queue one job. The id comes from `key`, so queueing it again adds nothing."""
        from psycopg.types.json import Jsonb

        job_id = uuid5(JOB_NAMESPACE, key)
        await self._run(
            "insert into ops.jobs (id, agent_id, goal, inputs, source, jira_key)"
            " values (%s, %s, %s, %s, %s, %s) on conflict (id) do nothing",
            (job_id, agent, goal, Jsonb(dict(inputs)), source, jira_key),
        )
        return job_id.hex


def is_connection_error(exc: BaseException) -> bool:
    """The database went away, as opposed to refusing one statement."""
    try:
        import psycopg
        from psycopg_pool import PoolTimeout
    except ImportError:
        return False
    return isinstance(exc, (psycopg.OperationalError, psycopg.InterfaceError, PoolTimeout))


class AdminPostedLog:
    """`PostedLog` for the digest: a draft is posted when /admin says so. Read only here."""

    def __init__(self, url: str) -> None:
        self.url = url

    def mark(self, action_id: str) -> None:
        raise PermissionError("mark it as posted in /admin")

    def posted(self) -> set[str]:
        import psycopg

        with psycopg.connect(self.url, connect_timeout=10, prepare_threshold=None) as conn:
            rows = conn.execute("select approval_id from ops.posts where posted_at is not null")
            return {r[0].hex for r in rows}


@asynccontextmanager
async def open_store(url: str) -> AsyncIterator[PgOpsStore]:
    try:
        from psycopg_pool import AsyncConnectionPool
    except ImportError as exc:
        raise RuntimeError("the ops store needs the extra: uv sync --extra postgres") from exc
    pool: Any = AsyncConnectionPool(
        url,
        min_size=1,
        max_size=3,
        open=False,
        timeout=15,
        check=AsyncConnectionPool.check_connection,
        # No server-side prepared statements: they break behind a transaction pooler.
        kwargs={"autocommit": True, "prepare_threshold": None, "connect_timeout": 10},
    )
    async with pool:
        yield PgOpsStore(pool)


class WorkerLock:
    """One worker per database: a Postgres advisory lock held on a connection of its own.

    Two workers would each resume the same run. A hosted deploy starts the new copy before
    it stops the old one, so the new one waits here. `check()` raises once the connection,
    and so the lock, is gone: the process must stop then, not carry on without it.
    """

    def __init__(self, url: str) -> None:
        self.url = url
        self._conn: Any = None

    async def try_acquire(self) -> bool:
        import psycopg

        if self._conn is None or self._conn.closed:
            self._conn = await psycopg.AsyncConnection.connect(
                self.url, autocommit=True, connect_timeout=10, prepare_threshold=None
            )
        row = await (
            await self._conn.execute("select pg_try_advisory_lock(%s)", (LOCK_KEY,))
        ).fetchone()
        return bool(row and row[0])

    async def check(self) -> None:
        import psycopg

        try:
            row = await (
                await self._conn.execute(
                    "select count(*) from pg_locks where locktype = 'advisory' and granted"
                    " and pid = pg_backend_pid() and objid = %s",
                    (LOCK_KEY,),
                )
            ).fetchone()
        except psycopg.Error as exc:
            raise LockLost("the worker's database lock is gone") from exc
        if not row or row[0] < 1:
            raise LockLost("the worker's database lock is gone")

    async def release(self) -> None:
        if self._conn is not None:
            await self._conn.close()
            self._conn = None


class LockLost(RuntimeError):
    """Another worker may be running: stop now."""
