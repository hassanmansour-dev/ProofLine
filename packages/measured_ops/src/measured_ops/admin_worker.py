"""The worker behind /admin (ADR-0024): one process that runs agents, applies approved
actions and writes the digests. `proofline worker` starts it with the real agents.

    MEASURED_OPS_APPROVAL_SURFACE=admin
    MEASURED_OPS_DB_URL           the ops_worker login (a direct or session connection: the
                                  one-worker lock lives on it, so no transaction pooler)
    MEASURED_OPS_BUDGET_PATH      required: no agent runs here without a cap
    MEASURED_OPS_POLICY_PATH, MEASURED_OPS_PRICES_PATH, MEASURED_OPS_TOOLS_CONFIG as before

It refuses to start without a budget. While the database can't be reached it does nothing
and says so in its log. It keeps no local state: the checkpoints, the queue, the judge log
and the digests are all in Postgres, so the machine it runs on can be replaced.

`SIGTERM` stops it cleanly: a run in progress is cut off between steps and the next worker
continues it.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import signal
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, time, timedelta
from importlib.metadata import version
from typing import Any
from zoneinfo import ZoneInfo

from measured_evals.budget import Budget
from measured_evals.cost import Prices
from measured_ops.agent import Agent
from measured_ops.bridge import Bridge, no_checks, where
from measured_ops.budget import budget_from_env
from measured_ops.checkpoint import open_checkpointer
from measured_ops.checks import ActionChecks
from measured_ops.digest import build_digest
from measured_ops.inbox.service import Inbox
from measured_ops.inbox.settings import env_path
from measured_ops.judge_log import JudgeLog
from measured_ops.killswitch import AdminKillSwitch, KillSwitch
from measured_ops.ops_store import (
    AdminPostedLog,
    AgentRow,
    LockLost,
    OpsStore,
    PgOpsStore,
    WorkerLock,
    db_url_from_env,
    open_store,
)
from measured_ops.policy import ApprovalPolicy, load_policy
from measured_ops.prices import load_model_prices
from measured_ops.spend import PostgresSpendLog
from measured_ops.supervisor import build_supervisor
from measured_ops.surface import ENV as SURFACE_ENV
from measured_ops.surface import approval_surface
from measured_ops.tools.executors import Executors
from measured_ops.tools.specs import ORCHESTRATOR
from measured_ops.worker import DEFAULT_TIMES, DEFAULT_TZ, next_run, parse_times

log = logging.getLogger("measured_ops.admin_worker")

POLL_S = 5.0
RETRY_S = 15.0
INTAKE_S = 120.0
DIGEST_WINDOW = timedelta(hours=14)  # the longest gap between the two digests


class WorkerConfigError(RuntimeError):
    """The worker can't start safely with this configuration."""


@dataclass(frozen=True)
class WorkerSettings:
    db_url: str
    budget: Budget
    policy: ApprovalPolicy
    prices: Prices
    times: tuple[time, ...]
    tz: ZoneInfo

    @classmethod
    def from_env(cls) -> WorkerSettings:
        try:
            if approval_surface() != "admin":
                raise WorkerConfigError(
                    f"set {SURFACE_ENV}=admin to run this worker; the local inbox decides now"
                )
            budget = budget_from_env()
            if budget is None:
                raise WorkerConfigError(
                    "MEASURED_OPS_BUDGET_PATH is not set: no agent runs here without a cap"
                )
            policy_path = env_path("MEASURED_OPS_POLICY_PATH")
            if policy_path is None:
                raise WorkerConfigError(
                    "MEASURED_OPS_POLICY_PATH is not set: the demo policy lets some writes run"
                    " without asking"
                )
            return cls(
                db_url=db_url_from_env(),
                budget=budget,
                policy=load_policy(policy_path),
                prices=load_model_prices(env_path("MEASURED_OPS_PRICES_PATH")),
                times=tuple(parse_times(DEFAULT_TIMES)),
                tz=ZoneInfo(DEFAULT_TZ),
            )
        except (ValueError, OSError) as exc:
            raise WorkerConfigError(str(exc)) from exc


@dataclass(frozen=True)
class Wiring:
    """What runs here: the agents, the executors for approved actions and the checks shown
    beside each one."""

    agents: Sequence[Agent]
    executors: Executors | None = None
    checks: ActionChecks = no_checks
    # Reads the post tickets, tells them what went out, deletes finished videos (ADR-0029).
    intake: Callable[[], Awaitable[None]] | None = None


# Built once per database session, from the open store: the orchestrator queues jobs in it.
Wire = Callable[[PgOpsStore], Wiring]


async def serve(
    settings: WorkerSettings,
    wire: Wire,
    *,
    rows: Sequence[AgentRow],
    eval_context: Mapping[str, object] | None = None,
    judge_log: JudgeLog | None = None,
    poll_s: float = POLL_S,
    retry_s: float = RETRY_S,
    stop: asyncio.Event | None = None,
) -> int:
    """Run until `stop` (SIGTERM, SIGINT). 0 when asked to stop, 1 when the lock was lost:
    the host restarts it, and it waits for the lock again.

    A database error anywhere drops everything and starts again after `retry_s`."""
    stop = stop or _stop_on_signals()
    while not stop.is_set():
        try:
            await _session(
                settings,
                wire,
                rows=rows,
                eval_context=eval_context,
                judge_log=judge_log,
                poll_s=poll_s,
                retry_s=retry_s,
                stop=stop,
            )
        except LockLost:
            log.error("worker: lost the one-worker lock; stopping so two can't run")
            return 1
        except Exception as exc:
            if not _is_database_error(exc):
                raise
            # The class only: a driver message can hold the connection string.
            log.error(
                "worker: the database can't be used (%s); nothing runs, trying again in %gs",
                type(exc).__name__,
                retry_s,
            )
            await _wait(stop, retry_s)
    log.info("worker: stopped")
    return 0


async def _session(
    settings: WorkerSettings,
    wire: Wire,
    *,
    rows: Sequence[AgentRow],
    eval_context: Mapping[str, object] | None,
    judge_log: JudgeLog | None,
    poll_s: float,
    retry_s: float,
    stop: asyncio.Event,
) -> None:
    url = settings.db_url
    switch = AdminKillSwitch(KillSwitch.from_env().path, url)
    lock = WorkerLock(url)
    try:
        while not await lock.try_acquire():
            log.info("worker: another worker holds the lock; waiting")
            if await _wait(stop, retry_s):
                return
        async with open_store(url) as store, open_checkpointer(url) as saver:
            await store.register(rows)
            spend = PostgresSpendLog(url)
            await asyncio.to_thread(spend.setup)
            wiring = wire(store)
            graph = build_supervisor(
                wiring.agents,
                settings.policy,
                eval_context=eval_context,
                executors=wiring.executors,
                budget=settings.budget,
                prices=settings.prices,
                kill_switch=switch,
                spend=spend,
            ).compile(checkpointer=saver)
            inbox = Inbox(
                graph,
                settings.policy,
                prices=settings.prices,
                judge_log=judge_log,
                posted=AdminPostedLog(url),
                kill_switch=switch,
            )
            bridge = Bridge(
                inbox,
                store,
                kill_switch=switch,
                prices=settings.prices,
                checks=wiring.checks,
                spend=spend,
            )
            log.info("worker: ready, %d agent(s)", len(wiring.agents))
            plans = any(a.name == ORCHESTRATOR for a in wiring.agents)
            # Beside the loop: a slow download mustn't hold up an approval or a post.
            chore = None if wiring.intake is None else _intake(wiring.intake, switch, stop)
            beside = None if chore is None else asyncio.create_task(chore, name="intake")
            try:
                await _loop(
                    settings, bridge, store, switch, lock, plans=plans, poll_s=poll_s, stop=stop
                )
            finally:
                if beside is not None:
                    beside.cancel()
                    await asyncio.gather(beside, return_exceptions=True)
                await bridge.aclose()
    finally:
        with contextlib.suppress(Exception):
            await lock.release()


async def _loop(
    settings: WorkerSettings,
    bridge: Bridge,
    store: PgOpsStore,
    switch: KillSwitch,
    lock: WorkerLock,
    *,
    plans: bool,
    poll_s: float,
    stop: asyncio.Event,
) -> None:
    now = datetime.now(UTC)
    due = next_run(now, settings.times, settings.tz)
    if plans and now.astimezone(settings.tz).time() >= settings.times[0]:
        # A restart across this morning's slot: the key makes a second one add nothing.
        await _scheduled("weekly plan", queue_weekly_plan(store, now, settings.tz))
    while True:
        await lock.check()
        await bridge.tick()
        await store.heartbeat(version("measured-ops"), "working" if bridge.busy else "idle")
        if datetime.now(UTC) >= due:
            if plans:
                await _scheduled("weekly plan", queue_weekly_plan(store, due, settings.tz))
            due = next_run(datetime.now(UTC), settings.times, settings.tz)
            await _scheduled("digest", _digest(settings, bridge.inbox, store, switch))
            await _scheduled("retention", store.purge())
        if await _wait(stop, poll_s):
            return


async def queue_weekly_plan(store: PgOpsStore, now: datetime, tz: ZoneInfo) -> str | None:
    """On a Sunday, one job that plans the week starting tomorrow. Keyed by that week, so the
    evening run and a restart add nothing, unless the morning's failed: it gets one more."""
    tomorrow = (now.astimezone(tz) + timedelta(days=1)).date()
    if tomorrow.isoweekday() != 1:
        return None
    year, week, _ = tomorrow.isocalendar()
    name = f"{year}-W{week:02d}"
    key = f"weekly-plan/{name}"
    if await store.failed(key):
        key += "/again"
    return await store.enqueue(
        key,
        ORCHESTRATOR,
        "Plan the week.",
        {"week": name},
        source="schedule",
    )


async def _digest(
    settings: WorkerSettings, inbox: Inbox, store: OpsStore, switch: KillSwitch
) -> None:
    digest = await build_digest(
        inbox,
        prices=settings.prices,
        kill_switch=switch,
        window=DIGEST_WINDOW,
        scheduled=await store.scheduled(),
    )
    await store.add_digest(digest)
    log.info("worker: digest written (%d waiting, %d stopped)", digest.waiting, digest.stopped)


async def _intake(
    run: Callable[[], Awaitable[None]], switch: KillSwitch, stop: asyncio.Event
) -> None:
    while True:
        if not await asyncio.to_thread(switch.engaged):
            await _scheduled("intake", run())
        if await _wait(stop, INTAKE_S):
            return


async def _scheduled(name: str, job: Awaitable[Any]) -> None:
    """One failed digest must not stop approvals; the next one may work."""
    try:
        await job
    except Exception as exc:
        log.error("worker: %s failed (%s); next one at its next time", name, where(exc))


async def _wait(stop: asyncio.Event, seconds: float) -> bool:
    """Sleep, or return True as soon as we're asked to stop."""
    with contextlib.suppress(TimeoutError):
        await asyncio.wait_for(stop.wait(), timeout=seconds)
    return stop.is_set()


def _stop_on_signals() -> asyncio.Event:
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, stop.set)
    return stop


def _is_database_error(exc: BaseException) -> bool:
    import psycopg
    from psycopg_pool import PoolTimeout

    return isinstance(exc, (psycopg.Error, PoolTimeout))
