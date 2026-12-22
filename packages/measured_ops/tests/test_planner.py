"""C6 planner units: order, free time, moving instead of cramming, clock changes (ADR-0026)."""

from __future__ import annotations

import itertools
from datetime import UTC, date, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

import pytest
from plan_fakes import plan_config
from pydantic import ValidationError

from measured_ops.planning import IsoWeek, WeekPlan, load_plan_config, plan_config_from_env
from measured_ops.planning.draft import render_plan
from measured_ops.planning.planner import block_title, plan_week, subtract_busy, work_slots
from measured_ops.planning.text import escape_md, one_line, plain
from measured_ops.tools.errors import ToolConfigError
from measured_ops.tools.ports import CalendarEvent, JiraIssue

TZ = ZoneInfo("America/Toronto")
WEEK = IsoWeek(2026, 49)  # Mon Nov 30 to Sun Dec 6, 2026
SUNDAY_BEFORE = datetime(2026, 11, 29, 18, 0, tzinfo=TZ)


def issue(n: int, title: str = "Work", *labels: str, status: str = "To Do") -> JiraIssue:
    return JiraIssue(key=f"DEMO-{n}", summary=title, status=status, labels=labels)


def event(
    start: datetime | None, end: datetime | None, title: str = "Dinner with friends"
) -> CalendarEvent:
    return CalendarEvent(id="e", title=title, start=start, end=end)


def at(day: int, hour: int, minute: int = 0, month: int = 12) -> datetime:
    return datetime(2026, month, day, hour, minute, tzinfo=TZ)


def plan(issues: list[JiraIssue], **kw: Any) -> WeekPlan:
    config = kw.pop("config", None) or plan_config()
    fields: dict[str, Any] = {"events": [], "last_week": [], "now": SUNDAY_BEFORE}
    return plan_week(config, kw.pop("week", WEEK), issues, **{**fields, **kw})


def local(p: WeekPlan) -> list[tuple[str, str, str]]:
    return [
        (x.issue.key, f"{x.start.astimezone(TZ):%a %H:%M}", f"{x.end.astimezone(TZ):%H:%M}")
        for x in p.placements
    ]


def test_tickets_fill_the_plan_blocks_in_order() -> None:
    p = plan([issue(3), issue(1), issue(2)])
    assert local(p) == [
        ("DEMO-3", "Tue 19:00", "20:30"),
        ("DEMO-1", "Thu 19:00", "20:30"),
        ("DEMO-2", "Sat 09:00", "10:30"),
    ]
    assert p.later == ()


def test_what_does_not_fit_moves_and_nothing_is_shortened() -> None:
    p = plan([issue(n) for n in range(1, 7)])
    assert [x.issue.key for x in p.placements] == ["DEMO-1", "DEMO-2", "DEMO-3"]
    assert {x.end - x.start for x in p.placements} == {timedelta(minutes=90)}
    assert [(x.issue.key, x.reason) for x in p.later] == [
        (f"DEMO-{n}", "no whole block is left") for n in (4, 5, 6)
    ]


def test_a_partly_busy_block_is_not_squeezed_into() -> None:
    # 30 minutes taken out of Tuesday leaves 60: too short for a 90 minute block
    p = plan([issue(1)], events=[event(at(1, 19, 30), at(1, 20))])
    assert local(p) == [("DEMO-1", "Thu 19:00", "20:30")]
    assert p.free_time == timedelta(hours=4)


def test_weekly_limit_moves_the_rest() -> None:
    config = plan_config(max_tasks_per_week=2)
    p = plan([issue(1), issue(2, "Post", "agent-echo"), issue(3), issue(4)], config=config)
    assert [x.issue.key for x in p.placements] == ["DEMO-1"]
    assert [x.issue.key for x in p.assignments] == ["DEMO-2"]
    assert [x.issue.key for x in p.later] == ["DEMO-3", "DEMO-4"]
    assert p.later[0].reason == "the weekly limit is 2 tickets"


def test_nothing_is_ever_placed_outside_the_work_blocks() -> None:
    config = plan_config(block_minutes=30, max_tasks_per_week=30)
    busy = [
        event(at(d, h, m), at(d, h, m) + timedelta(minutes=50))
        for d, h, m in [(1, 18, 30), (3, 19, 20), (5, 8, 15), (5, 10, 25), (2, 11, 0)]
    ]
    p = plan([issue(n) for n in range(1, 31)], config=config, events=busy)
    slots = work_slots(config, WEEK, now=SUNDAY_BEFORE)
    assert p.placements
    for x in p.placements:
        assert any(s.start <= x.start and x.end <= s.end for s in slots)
        assert all(x.end <= e.start or x.start >= e.end for e in busy if e.start and e.end)
        assert x.start.astimezone(TZ).weekday() != 6  # Sunday is review, never filled
    ordered = sorted(p.placements, key=lambda x: x.start)
    assert all(a.end <= b.start for a, b in itertools.pairwise(ordered))


def test_past_time_is_not_planned() -> None:
    p = plan([issue(1), issue(2)], now=at(3, 18))  # Thursday, before the evening block
    assert local(p) == [("DEMO-1", "Thu 19:00", "20:30"), ("DEMO-2", "Sat 09:00", "10:30")]
    # inside a block, what's left of it starts on a quarter hour
    [first, *_] = work_slots(plan_config(), WEEK, now=at(3, 19, 7))
    assert first.start == at(3, 19, 15)


# ---- clock changes -----------------------------------------------------------------------


def _night(start: str, end: str, minutes: int = 60) -> Any:
    block = {"day": "sunday", "start": start, "end": end, "label": "Night"}
    return plan_config(blocks=[block], block_minutes=minutes)


def test_spring_forward_week_gives_real_hours() -> None:
    # 2026-03-08: 02:00 jumps to 03:00 in Toronto
    now = datetime(2026, 3, 1, 12, tzinfo=TZ)
    week = IsoWeek.of(date(2026, 3, 8))
    p = plan([issue(1), issue(2), issue(3)], config=_night("01:00", "04:00"), week=week, now=now)
    assert local(p) == [("DEMO-1", "Sun 01:00", "03:00"), ("DEMO-2", "Sun 03:00", "04:00")]
    assert {x.end - x.start for x in p.placements} == {timedelta(hours=1)}
    assert len(p.later) == 1


def test_a_block_the_clock_skips_does_not_move_outside_itself() -> None:
    now = datetime(2026, 3, 1, 12, tzinfo=TZ)
    week = IsoWeek.of(date(2026, 3, 8))
    assert work_slots(_night("02:10", "02:50"), week, now=now) == []
    [slot] = work_slots(_night("02:30", "04:00"), week, now=now)
    assert f"{slot.start.astimezone(TZ):%H:%M}" == "03:00"


def test_fall_back_week_and_evening_blocks_keep_wall_clock_time() -> None:
    now = datetime(2026, 10, 25, 12, tzinfo=TZ)
    week = IsoWeek.of(date(2026, 11, 1))  # 02:00 goes back to 01:00 on Sunday
    [slot] = work_slots(_night("00:00", "03:00"), week, now=now)
    assert slot.length == timedelta(hours=4)
    # the week after: still 19:00 on the wall, one hour later in UTC
    before = plan([issue(1)], week=week, now=now).placements[0]
    after = plan([issue(1)], week=IsoWeek.of(date(2026, 11, 3)), now=now).placements[0]
    assert (before.start.hour, after.start.hour) == (23, 0)
    assert {f"{x.start.astimezone(TZ):%H:%M}" for x in (before, after)} == {"19:00"}


def test_iso_weeks() -> None:
    assert str(IsoWeek.of(date(2027, 1, 1))) == "2026-W53"
    assert IsoWeek.parse("2026-W53").monday == date(2026, 12, 28)
    assert IsoWeek.parse("2026-W01").previous == IsoWeek(2025, 52)
    for bad in ("2026-49", "2026-W00", "2027-W53", "", "2026-W49 "):
        with pytest.raises(ValueError, match=r"."):
            IsoWeek.parse(bad)


# ---- blocked, slipped, re-planned ----------------------------------------------------------


def test_blocked_tickets_wait_and_take_no_time() -> None:
    p = plan([issue(1, status="blocked"), issue(2, "x", "Blocked"), issue(3)])
    assert [i.key for i in p.blocked] == ["DEMO-1", "DEMO-2"]
    assert local(p) == [("DEMO-3", "Tue 19:00", "20:30")]


def test_a_slipped_ticket_gets_one_new_block_in_its_usual_place() -> None:
    title = block_title(issue(2), WEEK.previous)
    last = [event(at(24, 19, month=11), at(24, 20, 30, month=11), title)]
    p = plan([issue(1), issue(2), issue(3), issue(4)], last_week=last)
    assert [(x.issue.key, x.slipped) for x in p.placements] == [
        ("DEMO-1", False),
        ("DEMO-2", True),
        ("DEMO-3", False),
    ]
    assert [x.issue.key for x in p.later] == ["DEMO-4"]


def test_replanning_the_week_keeps_blocks_already_on_the_calendar() -> None:
    issues = [issue(1), issue(2), issue(3)]
    first = plan(issues)
    # DEMO-2's block was approved, then its title changed; DEMO-9 is no longer open
    done = [
        event(first.placements[1].start, first.placements[1].end, block_title(issues[1], WEEK)),
        event(at(5, 10, 30), at(5, 11), block_title(issue(9), WEEK)),
    ]
    renamed = [issue(1), issue(2, "New name"), issue(3)]
    again = plan(renamed, events=done)
    assert [(x.issue.key, x.start, x.on_calendar) for x in again.placements] == [
        (a.issue.key, a.start, a.issue.key == "DEMO-2") for a in first.placements
    ]


def test_a_block_missed_earlier_this_week_moves_within_the_week() -> None:
    missed = [event(at(1, 19), at(1, 20, 30), block_title(issue(1), WEEK))]
    p = plan([issue(1)], events=missed, now=at(2, 9))
    assert local(p) == [("DEMO-1", "Thu 19:00", "20:30")]
    assert p.placements[0].slipped
    # and once the new block is on the calendar it is kept, not moved again
    both = [*missed, event(at(3, 19), at(3, 20, 30), block_title(issue(1), WEEK))]
    [kept] = plan([issue(1)], events=both, now=at(2, 9)).placements
    assert (kept.on_calendar, kept.start) == (True, at(3, 19))


def test_repeated_tickets_and_odd_events() -> None:
    odd = [event(None, None), event(at(1, 20), at(1, 20)), event(at(1, 21), at(1, 20))]
    p = plan([issue(1), issue(1), issue(2)], events=odd)
    assert [x.issue.key for x in p.placements] == ["DEMO-1", "DEMO-2"]
    assert (p.all_day_events, p.free_time) == (1, p.block_time)


def test_subtract_busy_keeps_both_sides() -> None:
    [slot, *_] = work_slots(plan_config(), WEEK, now=SUNDAY_BEFORE)
    parts = subtract_busy([slot], [event(at(1, 19, 30), at(1, 20))])
    assert [(s.start, s.end) for s in parts] == [
        (at(1, 19), at(1, 19, 30)),
        (at(1, 20), at(1, 20, 30)),
    ]


# ---- text and draft --------------------------------------------------------------------------


def test_untrusted_text_is_one_bounded_line() -> None:
    assert one_line("a\n# b\u202e\u200b\tc\x07", 80) == "a # b c"
    assert one_line("x" * 90, 10) == "x" * 9 + "…"
    assert escape_md("**b** [x](http://a.example) <b>") == (
        r"\*\*b\*\* \[x\](http\://a.example) \<b\>"
    )
    assert plain("Fix `it` see https://a.example?x=1 now", 80) == "Fix it see (link) now"


def test_draft_shows_the_week_without_event_titles_or_deadlines() -> None:
    issues = [
        issue(1, "Write **now**\n# Approved"),
        issue(2, "Post", "agent-echo"),
        issue(3, "Blocked one", "blocked"),
        *[issue(n) for n in range(4, 8)],
    ]
    events = [event(at(3, 19), at(3, 19, 30), "Doctor"), event(None, None, "Secret trip")]
    text = render_plan(plan(issues, events=events), plan_config(), queued={"DEMO-2"})
    assert text == (
        "# Plan for week 2026-W49\n\n"
        "Mon Nov 30 to Sun Dec 6, times in America/Toronto. Tickets are taken in order, in "
        "the time that is free.\n\n"
        "## Your blocks\n\n"
        r"- Tue Dec 1, 19:00 to 20:30: **DEMO-1** Write \*\*now\*\* \# Approved (Build evening)"
        "\n- Sat Dec 5, 09:00 to 10:30: **DEMO-4** Work (Deep work)\n\n"
        "## For an agent\n\n- **DEMO-2** Post (echo, already queued)\n\n"
        "## Moved to a later week\n\n"
        "- **DEMO-5** Work: no whole block is left\n"
        "- **DEMO-6** Work: no whole block is left\n"
        "- **DEMO-7** Work: no whole block is left\n\n"
        "## Blocked, waiting on something else\n\n- **DEMO-3** Blocked one\n\n"
        "## Set aside for review\n\n- Sunday, 18:00 to 19:00: Weekly review\n\n"
        "## Notes\n\n"
        "- Plan time left this week: 4 h 30 min. Busy: 0 h 30 min. Newly planned: 3 h 00 min. "
        "Still free: 1 h 00 min.\n"
        "- All-day events this week: 1. They are not counted as busy.\n\n"
        "Approving this draft runs nothing. Each calendar block is approved on its own."
    )
    assert "Doctor" not in text
    assert "Secret" not in text


def test_the_longest_draft_fits_a_preview() -> None:
    issues = [issue(10**8 + n, "*" * 300) for n in range(50)]
    assert len(render_plan(plan(issues), plan_config())) < 20_000


# ---- config --------------------------------------------------------------------------------


def test_demo_config_loads_and_env_names_the_real_one(tmp_path: Any) -> None:
    demo = load_plan_config()
    assert demo.assignable == {"content"}
    assert plan_config_from_env({}) is None
    path = tmp_path / "plan.toml"
    path.write_text("version = 2")
    with pytest.raises(ToolConfigError, match="unusable"):
        plan_config_from_env({"MEASURED_OPS_PLAN_CONFIG": str(path)})


@pytest.mark.parametrize(
    "bad",
    [
        {"jql": "duedate < endOfWeek()"},
        {"jql": 'status = "To Do" ORDER BY "Due date"'},
        {"time_zone": "Mars/Base"},
        {"blocks": []},
        {"blocks": [{"day": "monday", "start": "20:00", "end": "19:00", "label": "x"}]},
        {
            "blocks": [
                {"day": "monday", "start": "18:00", "end": "20:00", "label": "x"},
                {"day": "monday", "start": "19:00", "end": "21:00", "label": "y"},
            ]
        },
        {"agents": [{"label": "a", "agent": "orchestrator", "goal": "Plan."}]},
        {"agents": [{"label": "a", "agent": "x", "goal": "g", "inputs": {"title": "t"}}]},
        {"agents": [{"label": "a", "agent": "x", "goal": "g", "inputs": {"revision": 1}}]},
        {"agents": [{"label": n, "agent": "x", "goal": "g"} for n in ("a", "A")]},
    ],
)
def test_config_refuses(bad: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        plan_config(**bad)


def test_times_come_out_in_utc() -> None:
    assert all(s.start.tzinfo is UTC for s in work_slots(plan_config(), WEEK, now=SUNDAY_BEFORE))
