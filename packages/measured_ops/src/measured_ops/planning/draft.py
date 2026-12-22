"""The Sunday review draft (C6, ADR-0026): a `WeekPlan` as Markdown for a person.

Ticket titles are escaped and calendar event titles never appear: other events are only
"busy time". No dates but the blocks' own: the plan has no deadlines to show."""

from __future__ import annotations

from collections.abc import Collection
from datetime import date, datetime, timedelta

from measured_ops.planning.config import PlanConfig
from measured_ops.planning.planner import Assignment, Placement, WeekPlan
from measured_ops.planning.text import escape_md, one_line
from measured_ops.tools.ports import JiraIssue

DRAFT_TITLE_MAX = 80
_WEEKDAYS = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")
_MONTHS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")


def _day(day: date) -> str:
    return f"{_WEEKDAYS[day.weekday()]} {_MONTHS[day.month - 1]} {day.day}"


def _span(start: datetime, end: datetime, config: PlanConfig) -> str:
    a, b = config.local(start), config.local(end)
    return f"{_day(a.date())}, {a:%H:%M} to {b:%H:%M}"


def _hours(length: timedelta) -> str:
    minutes = int(length.total_seconds() // 60)
    return f"{minutes // 60} h {minutes % 60:02d} min"


def _ticket(issue: JiraIssue) -> str:
    return f"**{issue.key}** {escape_md(one_line(issue.summary, DRAFT_TITLE_MAX))}".rstrip()


def _placement(p: Placement, config: PlanConfig) -> str:
    notes = [escape_md(p.label)] if p.label else []
    if p.on_calendar:
        notes.append("already on the calendar")
    if p.slipped:
        notes.append("moved from an earlier block")
    return f"- {_span(p.start, p.end, config)}: {_ticket(p.issue)} ({', '.join(notes)})"


def _assignment(a: Assignment, queued: Collection[str]) -> str:
    note = ", already queued" if a.issue.key in queued else ""
    return f"- {_ticket(a.issue)} ({escape_md(a.route.agent)}{note})"


def render_plan(
    plan: WeekPlan,
    config: PlanConfig,
    *,
    queued: Collection[str] = (),
    unsent: Collection[str] = (),
    read_limit: int | None = None,
) -> str:
    """The draft. `queued`: tickets an agent already has this week. `unsent`: tickets whose
    block or task didn't fit in this run's actions. `read_limit`: set when the ticket query
    stopped there and more may exist."""
    monday = plan.week.monday
    lines = [
        f"# Plan for week {plan.week}",
        "",
        f"{_day(monday)} to {_day(monday + timedelta(days=6))}, times in {config.time_zone}. "
        "Tickets are taken in order, in the time that is free.",
    ]

    def section(title: str, items: list[str]) -> None:
        if items:
            lines.extend(["", f"## {title}", "", *items])

    in_time_order = sorted(plan.placements, key=lambda p: p.start)
    section("Your blocks", [_placement(p, config) for p in in_time_order] or ["- None this week."])
    section("For an agent", [_assignment(a, queued) for a in plan.assignments])
    section("Moved to a later week", [f"- {_ticket(x.issue)}: {x.reason}" for x in plan.later])
    section("Blocked, waiting on something else", [f"- {_ticket(i)}" for i in plan.blocked])
    section(
        "Set aside for review",
        [
            f"- {b.day.capitalize()}, {b.start:%H:%M} to {b.end:%H:%M}: {escape_md(b.label)}"
            for b in config.blocks
            if b.kind == "review"
        ],
    )

    planned = sum((p.end - p.start for p in plan.placements if not p.on_calendar), timedelta())
    notes = [
        f"- Plan time left this week: {_hours(plan.block_time)}. Busy: "
        f"{_hours(plan.block_time - plan.free_time)}. Newly planned: {_hours(planned)}. "
        f"Still free: {_hours(plan.free_time - planned)}."
    ]
    if config.calendar is None:
        notes.append(
            "- No calendar is connected, so busy time is not taken out and no calendar "
            "blocks are proposed."
        )
    if plan.all_day_events:
        notes.append(
            f"- All-day events this week: {plan.all_day_events}. They are not counted as busy."
        )
    if unsent:
        notes.append(
            f"- Not sent for approval in this run, because one run proposes at most 10 "
            f"actions: {', '.join(unsent)}. Plan this week again to send them."
        )
    if read_limit is not None:
        notes.append(f"- Only the first {read_limit} tickets were read.")
    section("Notes", notes)
    lines.extend(
        ["", "Approving this draft runs nothing. Each calendar block is approved on its own."]
    )
    return "\n".join(lines)
