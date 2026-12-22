"""The orchestrator (C6, ADR-0026): reads tickets and the calendar, plans the week, and
proposes it. Plain Python, no model: the same week in gives the same plan out.

Like every agent it holds read ports only. It proposes:
- one `approve_plan` action, the Sunday review draft (nothing runs it);
- one `schedule_calendar_block` per ticket for a person (approved one by one);
- one `assign_task` per ticket an agent can take (queued work, gated on its own later).

A result holds at most 10 actions (ADR-0022). What doesn't fit is named in the draft and
goes out when the same week is planned again.
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any, TypedDict

from langgraph.graph import END, START, StateGraph
from langgraph.types import RetryPolicy

from measured_ops.agent import AgentGraph, AgentInput, AgentOutput
from measured_ops.contracts import AgentResult, PendingAction, Task
from measured_ops.planning.config import AGENT_TITLE_MAX, PlanConfig
from measured_ops.planning.draft import render_plan
from measured_ops.planning.planner import (
    Assignment,
    IsoWeek,
    Placement,
    WeekPlan,
    block_title,
    plan_week,
)
from measured_ops.planning.text import one_line
from measured_ops.tools.errors import ToolUnavailableError
from measured_ops.tools.ports import CalendarEvent, CalendarReads, JiraIssue, JiraReads, JobReads
from measured_ops.tools.specs import (
    APPROVE_PLAN,
    ASSIGN_TASK,
    CALENDAR_BLOCK,
    ORCHESTRATOR,
    AssignParams,
    BlockParams,
)

MAX_TICKETS = 50  # one search page (tools.mcp.MAX_SEARCH)
MAX_ACTIONS = 10  # supervisor.MAX_ACTIONS_PER_RESULT; a test keeps them equal
Clock = Callable[[], datetime]


class _State(TypedDict, total=False):
    task: Task
    week: IsoWeek
    now: datetime
    issues: list[JiraIssue]
    events: list[CalendarEvent]
    last_week: list[CalendarEvent]
    result: AgentResult


def _utc_now() -> datetime:
    return datetime.now(UTC)


class OrchestratorAgent:
    """Takes a task with an optional input `week` ("2026-W48"). Without one it plans the
    week that tomorrow is in: next week on a Sunday, the current week on any other day.

    `calendar` is None exactly when the plan config names no calendar. `jobs` lets it see
    which tickets are already queued, so a second run doesn't propose them again."""

    name = ORCHESTRATOR

    def __init__(
        self,
        config: PlanConfig,
        jira: JiraReads,
        calendar: CalendarReads | None,
        *,
        jobs: JobReads | None = None,
        clock: Clock = _utc_now,
    ) -> None:
        if (config.calendar is None) != (calendar is None):
            raise ValueError("give a calendar port exactly when the plan config names a calendar")
        self.config = config
        self.jira = jira
        self.calendar = calendar
        self.jobs = jobs
        self.clock = clock

    def build(self) -> AgentGraph:
        builder = StateGraph(_State, input_schema=AgentInput, output_schema=AgentOutput)
        builder.add_node("check", self._check)
        builder.add_node(
            "read", self._read, retry_policy=RetryPolicy(retry_on=ToolUnavailableError)
        )
        builder.add_node("plan", self._plan)
        builder.add_edge(START, "check")
        builder.add_conditional_edges(
            "check", lambda s: END if "result" in s else "read", {"read": "read", END: END}
        )
        builder.add_edge("read", "plan")
        builder.add_edge("plan", END)
        return builder.compile()

    async def _check(self, state: _State) -> dict[str, Any]:
        """Which week, or a failed result that says why there is none."""
        task, now = state["task"], self.clock()
        if task.feedback is not None:
            # No model reads the feedback, so planning again would propose the same week.
            return _failed(
                task,
                "the planner can't read feedback. Change the ticket order, labels or plan "
                "blocks, then ask for a new plan",
            )
        raw = task.inputs.get("week")
        try:
            if raw is None:
                week = IsoWeek.of(self.config.local(now).date() + timedelta(days=1))
            else:
                week = IsoWeek.parse(raw if isinstance(raw, str) else "")
        except ValueError:
            return _failed(task, "input 'week' must be an ISO week such as 2026-W48")
        if week.bounds(self.config.tz)[1] <= now:
            return _failed(task, f"week {week} is already over")
        return {"week": week, "now": now}

    async def _read(self, state: _State) -> dict[str, Any]:
        week = state["week"]
        issues = await self.jira.search(self.config.jql, limit=MAX_TICKETS)
        return {
            "issues": issues,
            "events": await self._events(week),
            "last_week": await self._events(week.previous),
        }

    async def _events(self, week: IsoWeek) -> list[CalendarEvent]:
        if self.calendar is None or self.config.calendar is None:
            return []
        start, end = week.bounds(self.config.tz)
        return await self.calendar.list_events(self.config.calendar, start, end)

    async def _plan(self, state: _State) -> dict[str, Any]:
        task = state["task"]
        plan = plan_week(
            self.config,
            state["week"],
            state["issues"],
            events=state["events"],
            last_week=state["last_week"],
            now=state["now"],
        )
        queued = await self._queued(plan)
        proposals = self._proposals(task, plan, queued)
        sent, unsent = proposals[: MAX_ACTIONS - 1], proposals[MAX_ACTIONS - 1 :]
        draft = PendingAction(
            task_id=task.id,
            type=APPROVE_PLAN,
            target=f"plan:{plan.week}",
            preview=render_plan(
                plan,
                self.config,
                queued=queued,
                unsent=[key for key, _ in unsent],
                read_limit=MAX_TICKETS if len(state["issues"]) >= MAX_TICKETS else None,
            ),
            risk_level="low",
        )
        return {
            "result": AgentResult(
                task_id=task.id,
                agent=self.name,
                status="succeeded",
                summary=(
                    f"Planned week {plan.week}: {len(plan.placements)} block(s), "
                    f"{len(plan.assignments)} for agents, {len(plan.later)} moved to a later "
                    f"week, {len(plan.blocked)} blocked."
                ),
                actions=(draft, *(action for _, action in sent)),
            )
        }

    async def _queued(self, plan: WeekPlan) -> set[str]:
        """Tickets of this plan whose task is already in the queue."""
        if self.jobs is None:
            return set()
        keys = {a.issue.key: ASSIGN_TASK.key(_assign_params(a, plan)) for a in plan.assignments}
        return {issue for issue, key in keys.items() if await self.jobs.find(key)}

    def _proposals(
        self, task: Task, plan: WeekPlan, queued: set[str]
    ) -> list[tuple[str, PendingAction]]:
        """(ticket key, action): the blocks in ticket order, then the agents' tasks."""
        blocks = [
            (p.issue.key, CALENDAR_BLOCK.propose(task.id, self._block_params(p, plan)))
            for p in plan.placements
            if self.config.calendar is not None and not p.on_calendar
        ]
        tasks = [
            (a.issue.key, ASSIGN_TASK.propose(task.id, _assign_params(a, plan), risk_level="low"))
            for a in plan.assignments
            if a.issue.key not in queued
        ]
        return blocks + tasks

    def _block_params(self, p: Placement, plan: WeekPlan) -> BlockParams:
        assert self.config.calendar is not None  # _proposals checked it
        return BlockParams(
            calendar=self.config.calendar,
            title=block_title(p.issue, plan.week),
            start=self.config.local(p.start),
            end=self.config.local(p.end),
            description=f"Planned for week {plan.week}, {p.label}.",
        )


def _assign_params(a: Assignment, plan: WeekPlan) -> AssignParams:
    title = one_line(a.issue.summary, AGENT_TITLE_MAX) or a.issue.key
    return a.route.params(a.issue.key, title, str(plan.week))


def _failed(task: Task, error: str) -> dict[str, Any]:
    result = AgentResult(
        task_id=task.id, agent=ORCHESTRATOR, status="failed", summary="", error=error
    )
    return {"result": result}
