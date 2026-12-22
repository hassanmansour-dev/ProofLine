"""The bridge between the graph and /admin (ADR-0024).

/admin is a website: it shows what waits and records a decision as a row. This is the other
half, and the only code that acts on that row:

    ops.jobs ─claim─▶ supervisor run ─pause─▶ ops.approvals ─(his tap)─▶ ops.decisions
                          ▲                                                    │
                          └────────────── Inbox.decide(interrupt id) ◀─ poll ──┘

`tick()` is one pass: look at every open run, bring its rows up to date, act on a recorded
decision, then claim one job. It is a reconciliation: it reads where the run is from the
checkpoint and writes what follows, so a crash at any point is repaired by the next pass.

- The graph is resumed only through `Inbox.decide` (ADR-0017), with the interrupt id read
  from the checkpoint. The bridge adds one check: the decision must be for exactly the
  content that is waiting (`payload_hash`). If not, nothing runs and the run fails loudly.
- One agent run at a time, like the inbox's revisions: spend stays easy to follow.
- The kill switch stops claiming, continuing and approving. Rejections still go through,
  because they run nothing; one with feedback waits, since it would start a revision.
  An agent at work is cancelled within two passes and starts over later. A write in
  progress finishes: half
  a write is worse than one more.
- A run that stops (error, timeout, restart) is continued by itself, with a longer wait each
  time, until it has been started `MAX_TRIES` times without getting anywhere. Then it is
  marked failed. An agent's pass gets fewer (`MAX_AGENT_TRIES`), because every try pays for
  its calls again. What a stopped pass spent counts against the run's cap (`spend`). Starts
  are counted in the database, so a worker that keeps crashing can't spend without end.
  Executors read before they write, so continuing is safe.
- One worker per database (`WorkerLock`).
"""

from __future__ import annotations

import asyncio
import logging
import time
import traceback
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from measured_evals import total_by_agent
from measured_evals.cost import Prices
from measured_ops.checks import ActionChecks
from measured_ops.contracts import OpsState, PendingAction, Task, initial_ops_state
from measured_ops.inbox.service import AlreadyDecided, Inbox, Refused, run_config
from measured_ops.killswitch import KillSwitch, KillSwitchEngaged
from measured_ops.ops_store import Job, OpsStore, RunUpdate, is_connection_error, payload_hash
from measured_ops.spend import SpendLog
from measured_ops.supervisor import task_revision

log = logging.getLogger("measured_ops.bridge")

MAX_TRIES = 5
MAX_AGENT_TRIES = 2  # starts of a pass that calls models
BACKOFF_S = 15.0  # then 4 times longer each time: 15 s, 1 min, 4 min, 16 min
ERROR_MAX = 300
LATE = timedelta(days=1)  # a dated post this late isn't sent any more
PASTE_TYPES = frozenset({"approve_draft", "publish_post"})  # "manual" means he posts it


def where(exc: BaseException) -> str:
    """An exception for the log: its class and place, never its message, which can hold text
    from a tool or a draft."""
    frames = traceback.extract_tb(exc.__traceback__)
    place = f" at {Path(frames[-1].filename).name}:{frames[-1].lineno}" if frames else ""
    return f"{type(exc).__name__}{place}"


def _due(action: PendingAction) -> datetime | None:
    """The time a post was approved for."""
    at = action.params.get("post_at")
    return datetime.fromisoformat(at) if isinstance(at, str) else None


async def no_checks(action: PendingAction) -> list[dict[str, Any]]:
    return []


class Bridge:
    def __init__(
        self,
        inbox: Inbox,
        store: OpsStore,
        *,
        kill_switch: KillSwitch,
        prices: Prices,
        checks: ActionChecks = no_checks,
        spend: SpendLog | None = None,
        run_timeout_s: float = 600.0,
        backoff_s: float = BACKOFF_S,
    ) -> None:
        self.inbox = inbox
        self.store = store
        self.kill_switch = kill_switch
        self.prices = prices
        self.checks = checks
        self.spend = spend
        self.run_timeout_s = run_timeout_s
        self._active: dict[str, asyncio.Task[None]] = {}  # thread → its run in this process
        self.backoff_s = backoff_s
        self._not_before: dict[str, float] = {}  # thread → when to try it again
        self._errors: dict[str, str] = {}
        self._was_killed = False
        self._broken: dict[str, tuple[int, float]] = {}  # thread → passes that raised, next one

    # ---- one pass -----------------------------------------------------------------------

    async def tick(self) -> None:
        """Bring every open run up to date, then start one more job if nothing is running.
        A run that can't be handled is logged and left for the next pass; a database that
        can't be reached raises, and nothing has been started."""
        killed = await self._killed()
        # Seen twice in a row: one failed read counts as on, and mustn't cost a run its work.
        if killed and self._was_killed:
            await self._halt()
        self._was_killed = killed
        for job in await self.store.open_jobs():
            tries, not_before = self._broken.get(job.thread_id, (0, 0.0))
            if time.monotonic() < not_before:
                continue
            try:
                await self._reconcile(job)
                self._broken.pop(job.thread_id, None)
            except Exception as exc:
                await self._raised(job, exc, tries + 1)
        if self.busy or killed:
            return
        fresh = await self.store.claim()
        if fresh is not None:
            log.info("bridge: job %s claimed for agent %s", fresh.id, fresh.agent)
            await self._start(fresh, self._first_input(fresh))

    @property
    def busy(self) -> bool:
        """An agent is working in this process: a first pass, or an inbox revision."""
        return bool(self._active) or self.inbox.revising

    async def _killed(self) -> bool:
        return await asyncio.to_thread(self.kill_switch.engaged)

    async def _halt(self) -> None:
        """The switch is on: cancel the agents at work, here and in the inbox's revisions."""
        running = {**self._active, **self.inbox.revision_tasks()}
        for thread_id, task in running.items():
            snap = await self.inbox.graph.aget_state(run_config(thread_id))
            if "execute" not in snap.next and not task.done():
                log.warning("bridge: run %s stopped by the kill switch", thread_id)
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)

    async def _raised(self, job: Job, exc: Exception, tries: int) -> None:
        """A run this pass couldn't handle. Tried again later, then given up, so one broken
        run is visible in /admin and doesn't go round for ever."""
        if is_connection_error(exc):
            raise exc  # not about this run: the worker reconnects
        log.error("bridge: run %s: this pass failed (%s)", job.thread_id, where(exc))
        if tries < MAX_TRIES:
            wait = self.backoff_s * 4 ** (tries - 1)
            self._broken[job.thread_id] = (tries, time.monotonic() + wait)
            return
        self._broken.pop(job.thread_id, None)
        await self.store.give_up(job, f"it could not be handled: {type(exc).__name__}")

    # ---- running ------------------------------------------------------------------------

    @staticmethod
    def _first_input(job: Job) -> OpsState:
        return initial_ops_state(
            Task(id=job.id, agent=job.agent, goal=job.goal, inputs=dict(job.inputs))
        )

    async def _start(self, job: Job, value: OpsState | None) -> None:
        await self.store.count_start(job)
        task = asyncio.create_task(self._drive(job, value), name=f"run:{job.thread_id}")
        self._active[job.thread_id] = task
        task.add_done_callback(lambda _: self._active.pop(job.thread_id, None))

    async def _drive(self, job: Job, value: OpsState | None) -> None:
        """Run the graph until it pauses, ends or stops. What happened is read back from the
        checkpoint by the next pass, so nothing is written here."""
        thread_id = job.thread_id
        try:
            await asyncio.wait_for(
                self.inbox.graph.ainvoke(
                    value, {**run_config(thread_id), "callbacks": self.inbox.callbacks}
                ),
                timeout=self.run_timeout_s,
            )
            self._errors.pop(thread_id, None)
        except KillSwitchEngaged:
            log.warning("bridge: run %s stopped by the kill switch", thread_id)
        except TimeoutError:
            self._stopped(job, f"timed out after {self.run_timeout_s:g} s")
        except Exception as exc:
            # `showable`: an error that says what to do and holds no text from the draft.
            shown = getattr(exc, "showable", False)
            self._stopped(job, str(exc) if shown else type(exc).__name__)
            log.error("bridge: run %s stopped (%s)", thread_id, where(exc))

    def _stopped(self, job: Job, why: str) -> None:
        self._errors[job.thread_id] = why[:ERROR_MAX]
        wait = self.backoff_s * 4**job.attempts
        self._not_before[job.thread_id] = time.monotonic() + wait

    # ---- one run ------------------------------------------------------------------------

    async def _reconcile(self, job: Job) -> None:
        thread_id = job.thread_id
        if thread_id in self._active or self.inbox.is_revising(thread_id):
            return
        snap = await self.inbox.graph.aget_state(run_config(thread_id))
        values: Any = snap.values or {}
        if values.get("task") is None:  # stopped before its first checkpoint
            await self._continue(job, values, self._first_input(job), MAX_AGENT_TRIES)
            return
        if self.spend is not None and "call_agent" in snap.next:  # a pass that was cut off
            lost = await asyncio.to_thread(
                self.spend.lost, thread_id, len(values.get("results") or [])
            )
            values = {**values, "usage": [*(values.get("usage") or []), *lost]}
        await self._mirror(job, values)
        if snap.next == ("gate",) and snap.interrupts:
            await self._at_the_gate(job, values, snap.interrupts[0])
            return
        if snap.next:
            agent_next = "call_agent" in snap.next
            await self._continue(job, values, None, MAX_AGENT_TRIES if agent_next else MAX_TRIES)
            return
        last = values["results"][-1]
        failed = last.status == "failed"
        await self.store.update_run(
            job,
            self._update(
                "failed" if failed else "succeeded",
                values,
                error=(last.error or "failed")[:ERROR_MAX] if failed else None,
            ),
        )

    async def _continue(
        self, job: Job, values: Any, value: OpsState | None, max_tries: int
    ) -> None:
        """A run between steps with nobody working on it: carry on, or give up."""
        thread_id = job.thread_id
        why = self._errors.get(thread_id)
        if job.attempts >= max_tries:
            log.error("bridge: run %s failed after %d tries", thread_id, job.attempts)
            for action in self._unfinished(values):
                await self.store.settle(action.id, "failed", {"detail": why})
            await self.store.update_run(
                job,
                self._update(
                    "failed",
                    values,
                    error=f"stopped {job.attempts} times: {why or 'the worker restarted'}",
                ),
            )
            self._errors.pop(thread_id, None)
            return
        if await self._killed():
            await self.store.update_run(
                job, self._update("stopped", values, error="kill switch is on")
            )
            return
        await self.store.update_run(job, self._update("running", values, error=why))
        if not self.busy and time.monotonic() >= self._not_before.get(thread_id, 0.0):
            await self._start(job, value)

    async def _at_the_gate(self, job: Job, values: Any, interrupt: Any) -> None:
        action: PendingAction = values["pending_actions"][0]
        if not await self.store.approval_exists(action.id):
            checks = await self._checks(action)
            scores = interrupt.value.get("eval")
            await self.store.add_approval(job, action, interrupt.id, checks=checks, scores=scores)
            log.info("bridge: action %s (%s) waits in /admin", action.id, action.type)
        await self.store.update_run(job, self._update("waiting", values))
        decision = await self.store.decision(action.id)
        if decision is None:
            return
        if decision.payload_hash != payload_hash(action):
            log.error("bridge: action %s is not what was approved; nothing ran", action.id)
            await self.store.settle(
                action.id, "withdrawn", {"detail": "the content changed after it was shown"}
            )
            await self.store.update_run(
                job, self._update("failed", values, error="the content changed after approval")
            )
            return
        due = _due(action) if decision.approved else None
        if due is not None and not decision.cancelled and not decision.taken:
            now = datetime.now(UTC)
            if now < due:
                return
            if now > max(due, decision.at or due) + LATE:
                log.warning("bridge: action %s: its time passed a day ago, not sent", action.id)
                await self.store.settle(
                    action.id, "withdrawn", {"detail": "its time passed while nothing ran"}
                )
                return  # the next pass ends the run
        # The decision is safe in its row, so what can't happen now happens on a later pass.
        if (decision.approved or decision.feedback) and await self._killed():
            return
        # Feedback, now or on an earlier action of this run, starts a revision: one at a time.
        asked = [d.feedback for d in values.get("decisions") or [] if not d.approved]
        if self.busy and any([*asked, None if decision.approved else decision.feedback]):
            return
        approved = decision.approved and not decision.cancelled
        if approved and not await self.store.take(action.id):
            return  # cancelled a moment ago: the next pass ends the run
        try:
            result = await self.inbox.decide(
                job.thread_id,
                interrupt_id=interrupt.id,
                action_id=action.id,
                approved=approved,
                feedback=decision.feedback,
            )
        except AlreadyDecided:
            return
        except Refused as exc:
            await self._refused(job, action, interrupt.id, str(exc))
            return
        if result.failed and not result.kill_switch:
            why = "timed out" if result.timed_out else "the approved action could not run"
            self._stopped(job, why)
        await self._reconcile(job)

    async def _checks(self, action: PendingAction) -> list[dict[str, Any]]:
        """A check that can't run holds the action: he can still reject it."""
        try:
            return await self.checks(action)
        except Exception as exc:
            log.error("bridge: action %s: its checks could not run (%s)", action.id, where(exc))
            note = f"The checks could not run ({type(exc).__name__}), so this can't be approved."
            return [{"id": "checks", "level": "hold", "note": note}]

    async def _refused(self, job: Job, action: PendingAction, interrupt_id: str, why: str) -> None:
        """The gate said no to an approval, e.g. the policy became "never" since. Only a
        rejection ends the pause, and it runs nothing."""
        log.warning("bridge: action %s: approval refused by the gate", action.id)
        await self.store.settle(action.id, "failed", {"detail": why[:ERROR_MAX]})
        await self.inbox.decide(
            job.thread_id, interrupt_id=interrupt_id, action_id=action.id, approved=False
        )

    # ---- rows ---------------------------------------------------------------------------

    async def _mirror(self, job: Job, values: Any) -> None:
        """Decisions the graph holds and outcomes it recorded, written to their rows."""
        outcomes = {o.action_id: o for o in values.get("executed") or []}
        approved = {d.action_id for d in values.get("decisions") or [] if d.approved}
        for d in values.get("decisions") or []:
            if not d.approved:
                await self.store.settle(d.action_id, "rejected")
        for action in values.get("ready") or []:
            outcome = outcomes.get(action.id)
            asked = action.id in approved
            if outcome is None:
                if asked:
                    await self.store.settle(action.id, "resumed")
                continue
            by_hand = outcome.status == "manual"
            if not by_hand:
                await self.store.record_write(job, action, outcome, approved=asked)
            if not asked:
                continue
            if action.type == "publish_post" or (by_hand and action.type in PASTE_TYPES):
                await self.store.add_post(job, action, outcome, by_hand=by_hand)
            await self.store.settle(
                action.id,
                "manual" if by_hand else "applied",
                {"status": outcome.status, "detail": outcome.detail, "ref": outcome.ref},
            )

    @staticmethod
    def _unfinished(values: Any) -> list[PendingAction]:
        done = {o.action_id for o in values.get("executed") or []}
        approved = {d.action_id for d in values.get("decisions") or [] if d.approved}
        return [a for a in values.get("ready") or [] if a.id in approved and a.id not in done]

    def _update(self, status: Any, values: Any, *, error: str | None = None) -> RunUpdate:
        usage = values.get("usage") or []
        totals = total_by_agent(usage, self.prices).values()
        costs = [t.cost for t in totals]
        cost = None if any(c is None for c in costs) else sum(c for c in costs if c is not None)
        task = values.get("task")
        return RunUpdate(
            status=status,
            revision=(task_revision(task) or 0) if task is not None else 0,
            calls=len(usage),
            tokens=sum(t.tokens for t in totals),
            cost_usd=cost,
            error=error,
        )

    # ---- shutdown -----------------------------------------------------------------------

    async def wait_idle(self) -> None:
        while self._active:
            await asyncio.gather(*list(self._active.values()), return_exceptions=True)
        await self.inbox.wait_idle()

    async def aclose(self) -> None:
        """Cancel what is running. Its checkpoint stays, and the next worker continues it."""
        for task in list(self._active.values()):
            task.cancel()
        await self.wait_idle()
        await self.inbox.aclose()
