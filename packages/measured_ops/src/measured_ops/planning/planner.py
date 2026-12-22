"""The weekly planner (C6, ADR-0026): tickets and busy time in, `WeekPlan` out. Pure: no
I/O, no clock, no model.

Rules:
- **Order and free time only.** Tickets are taken in the order given. No due date is read:
  the read port doesn't even carry one.
- **Only inside plan blocks.** Free time is the configured work blocks minus busy events, so
  no other hour can come out of here.
- **Move, never cram.** One ticket gets one whole block. When no whole block is left, or the
  weekly limit is reached, the rest moves to a later week. Nothing is shortened or doubled up.
- **Re-planning is stable.** A ticket that already has a block ahead of it on the calendar
  keeps it. One whose block has passed is still open, so it slipped: it gets a new block in
  its normal place in the order, not an extra one.
- Interval arithmetic is in UTC, so a week with a clock change gives real hours.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime, time, timedelta
from zoneinfo import ZoneInfo

from measured_ops.planning.config import DAYS, AgentRoute, PlanConfig
from measured_ops.planning.text import plain
from measured_ops.tools.ports import CalendarEvent, JiraIssue

BLOCK_TITLE_MAX = 80  # of the ticket's title, inside a calendar title of at most 120
_BLOCK_TITLE = re.compile(r"^([A-Z][A-Z0-9_]{1,9}-[1-9][0-9]{0,8}) .*\[\d{4}-W\d{2}\]$")
_START_STEP = timedelta(minutes=15)


@dataclass(frozen=True)
class IsoWeek:
    year: int
    number: int

    @classmethod
    def of(cls, day: date) -> IsoWeek:
        year, number, _ = day.isocalendar()
        return cls(year, number)

    @classmethod
    def parse(cls, text: str) -> IsoWeek:
        match = re.fullmatch(r"(\d{4})-W(\d{2})", text)
        if not match:
            raise ValueError("a week looks like 2026-W48")
        week = cls(int(match[1]), int(match[2]))
        _ = week.monday  # raises for a week the year doesn't have
        return week

    @property
    def monday(self) -> date:
        return date.fromisocalendar(self.year, self.number, 1)

    @property
    def previous(self) -> IsoWeek:
        return IsoWeek.of(self.monday - timedelta(days=7))

    def bounds(self, tz: ZoneInfo) -> tuple[datetime, datetime]:
        """Monday 00:00 to the next Monday 00:00, local, as UTC instants."""
        return (
            _instant(self.monday, time(), tz),
            _instant(self.monday + timedelta(days=7), time(), tz),
        )

    def __str__(self) -> str:
        return f"{self.year:04d}-W{self.number:02d}"


@dataclass(frozen=True)
class Slot:
    """Time inside one plan block. `start` and `end` are UTC instants."""

    start: datetime
    end: datetime
    label: str

    @property
    def length(self) -> timedelta:
        return self.end - self.start


@dataclass(frozen=True)
class Placement:
    """A ticket a person works on, and when."""

    issue: JiraIssue
    start: datetime
    end: datetime
    label: str | None  # the plan block's; None for a block found on the calendar
    on_calendar: bool = False  # already there: nothing to propose
    slipped: bool = False  # had an earlier block and is still open


@dataclass(frozen=True)
class Assignment:
    """A ticket an agent can take."""

    issue: JiraIssue
    route: AgentRoute


@dataclass(frozen=True)
class Later:
    """A ticket that moves to a later week."""

    issue: JiraIssue
    reason: str


@dataclass(frozen=True)
class WeekPlan:
    week: IsoWeek
    placements: tuple[Placement, ...]  # in ticket order
    assignments: tuple[Assignment, ...]
    later: tuple[Later, ...]
    blocked: tuple[JiraIssue, ...]
    block_time: timedelta  # work blocks left this week, before busy time comes out
    free_time: timedelta  # of that, what was free before this plan
    all_day_events: int  # they carry no times, so they aren't subtracted


def _instant(day: date, at: time, tz: ZoneInfo) -> datetime:
    """A local wall-clock time as a UTC instant. A time the spring clock change skips
    becomes the moment the clocks jump, so a block can shrink but never moves later."""
    local = datetime.combine(day, at, tz)
    utc = local.astimezone(UTC)
    if utc.astimezone(tz).replace(tzinfo=None) == local.replace(tzinfo=None):
        return utc
    # skipped: walk back to the jump (the last instant that still has the new offset)
    after = utc.astimezone(tz).utcoffset()
    while (utc - timedelta(minutes=1)).astimezone(tz).utcoffset() == after:
        utc -= timedelta(minutes=1)
    return utc


def work_slots(config: PlanConfig, week: IsoWeek, *, now: datetime) -> list[Slot]:
    """The week's work blocks in time order, without what's already past."""
    earliest = _round_up(now)
    slots = []
    for block in config.blocks:
        if block.kind != "work":
            continue
        day = week.monday + timedelta(days=DAYS.index(block.day))
        start = max(_instant(day, block.start, config.tz), earliest)
        end = _instant(day, block.end, config.tz)
        if start < end:
            slots.append(Slot(start, end, block.label))
    return sorted(slots, key=lambda s: s.start)


def _round_up(instant: datetime) -> datetime:
    midnight = instant.astimezone(UTC).replace(hour=0, minute=0, second=0, microsecond=0)
    steps = -((midnight - instant) // _START_STEP)
    return midnight + steps * _START_STEP


def subtract_busy(slots: Iterable[Slot], events: Iterable[CalendarEvent]) -> list[Slot]:
    """What's left of `slots` once every event with times is taken out."""
    free = list(slots)
    for event in events:
        if event.start is None or event.end is None or event.end <= event.start:
            continue
        cut: list[Slot] = []
        for slot in free:
            if event.end <= slot.start or event.start >= slot.end:
                cut.append(slot)
                continue
            if event.start > slot.start:
                cut.append(replace(slot, end=event.start.astimezone(UTC)))
            if event.end < slot.end:
                cut.append(replace(slot, start=event.end.astimezone(UTC)))
        free = cut
    return free


def block_title(issue: JiraIssue, week: IsoWeek) -> str:
    """The calendar title. The key and the week are how a later plan recognises it."""
    name = plain(issue.summary, BLOCK_TITLE_MAX) or "ticket"
    return f"{issue.key} {name} [{week}]"


def _ticket_blocks(events: Iterable[CalendarEvent]) -> list[tuple[str, datetime, datetime]]:
    """(ticket key, start, end) for every event an earlier plan put on the calendar."""
    return [
        (match[1], event.start, event.end)
        for event in events
        if (match := _BLOCK_TITLE.match(event.title)) and event.start and event.end
    ]


def _is_blocked(issue: JiraIssue, config: PlanConfig) -> bool:
    labels = {x.casefold() for x in issue.labels}
    return issue.status.casefold() in {s.casefold() for s in config.blocked_statuses} or bool(
        labels & {x.casefold() for x in config.blocked_labels}
    )


def _route(issue: JiraIssue, config: PlanConfig) -> AgentRoute | None:
    labels = {x.casefold() for x in issue.labels}
    return next((r for r in config.agents if r.label.casefold() in labels), None)


def plan_week(
    config: PlanConfig,
    week: IsoWeek,
    issues: Sequence[JiraIssue],
    *,
    events: Sequence[CalendarEvent],
    last_week: Sequence[CalendarEvent],
    now: datetime,
) -> WeekPlan:
    """Plan `week`. `issues` are open tickets in priority order; `events` and `last_week`
    are the calendar's events for this week and the one before."""
    by_key: dict[str, JiraIssue] = {}
    for issue in issues:
        by_key.setdefault(issue.key, issue)
    slots = work_slots(config, week, now=now)
    free = subtract_busy(slots, events)
    free_total = sum((s.length for s in free), timedelta())

    ahead: dict[str, tuple[datetime, datetime]] = {}  # the next block of each ticket
    for key, start, end in sorted(_ticket_blocks(events)):
        if end > now:
            ahead.setdefault(key, (start, end))
    past = {key for key, _, end in _ticket_blocks([*last_week, *events]) if end <= now}

    taken = sum(1 for i in by_key.values() if i.key in ahead and not _is_blocked(i, config))
    placements: list[Placement] = []
    assignments: list[Assignment] = []
    later: list[Later] = []
    blocked: list[JiraIssue] = []
    for issue in by_key.values():
        if _is_blocked(issue, config):
            blocked.append(issue)
        elif issue.key in ahead:
            start, end = ahead[issue.key]
            placements.append(Placement(issue, start, end, None, on_calendar=True))
        elif taken >= config.max_tasks_per_week:
            later.append(Later(issue, f"the weekly limit is {config.max_tasks_per_week} tickets"))
        elif route := _route(issue, config):
            assignments.append(Assignment(issue, route))
            taken += 1
        else:
            at = next((n for n, s in enumerate(free) if s.length >= config.block_length), None)
            if at is None:
                later.append(Later(issue, "no whole block is left"))
                continue
            slot = free[at]
            end = slot.start + config.block_length
            free[at] = replace(slot, start=end)
            slipped = issue.key in past
            placements.append(Placement(issue, slot.start, end, slot.label, slipped=slipped))
            taken += 1
    return WeekPlan(
        week=week,
        placements=tuple(placements),
        assignments=tuple(assignments),
        later=tuple(later),
        blocked=tuple(blocked),
        block_time=sum((s.length for s in slots), timedelta()),
        free_time=free_total,
        all_day_events=sum(1 for e in events if e.start is None or e.end is None),
    )
