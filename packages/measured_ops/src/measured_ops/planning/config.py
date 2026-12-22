"""Plan config (C6, ADR-0026): when work may be planned, and who can take which ticket.

`load_plan_config()` reads the public demo bundled with this package. The real one lives in
measured-ops-private and is passed by path, or named by `MEASURED_OPS_PLAN_CONFIG`.

The plan blocks are the only time the planner can use: everything outside them (work hours
included) can't be scheduled, because nothing in the planner produces such a time.
"""

from __future__ import annotations

import os
import re
import tomllib
from collections.abc import Mapping
from datetime import datetime, time, timedelta
from importlib.resources import files
from itertools import pairwise
from pathlib import Path
from typing import Literal, Self
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import BaseModel, ConfigDict, Field, JsonValue, field_validator, model_validator

from measured_ops.contracts import NAME_PATTERN
from measured_ops.tools.errors import ToolConfigError
from measured_ops.tools.specs import LABEL_PATTERN, ONE_LINE, ORCHESTRATOR, AssignParams

DEMO_PLAN = "plan.demo.toml"
ENV_PLAN = "MEASURED_OPS_PLAN_CONFIG"
DAYS = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")
Day = Literal["monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"]
AGENT_TITLE_MAX = 200  # characters of a ticket title handed to an agent
_DUE = re.compile(r"\bdue\s?(?:date)?\b", re.IGNORECASE)


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class PlanBlock(_Model):
    """A weekly time slot, in local time. "work" takes tickets; "review" is only shown."""

    day: Day
    start: time
    end: time
    label: str = Field(min_length=1, max_length=60, pattern=ONE_LINE)
    kind: Literal["work", "review"] = "work"

    @model_validator(mode="after")
    def _same_day(self) -> Self:
        if self.start.tzinfo or self.end.tzinfo:
            raise ValueError("block times are local: the zone is time_zone")
        if self.end <= self.start:
            raise ValueError("a block ends after it starts, on the same day")
        return self


class AgentRoute(_Model):
    """Tickets with `label` go to `agent`, with this goal and these inputs."""

    label: str = Field(pattern=LABEL_PATTERN)
    agent: str = Field(pattern=NAME_PATTERN)
    goal: str = Field(min_length=1, max_length=400, pattern=ONE_LINE)
    title_input: str = Field(default="title", pattern=NAME_PATTERN)
    inputs: dict[str, JsonValue] = Field(default_factory=dict)

    @model_validator(mode="after")
    def _assignable(self) -> Self:
        if self.agent == ORCHESTRATOR:
            raise ValueError("the orchestrator can't be assigned tasks")
        if self.title_input in self.inputs:
            raise ValueError(f"{self.title_input!r} is set by the ticket's title, not by inputs")
        self.params("DEMO-1", "x" * AGENT_TITLE_MAX, "2026-W01")  # fail at load, not on Sunday
        return self

    def params(self, issue: str, title: str, week: str) -> AssignParams:
        """The `assign_task` params for one ticket in one ISO week."""
        return AssignParams(
            agent=self.agent,
            goal=f"{self.goal} ({issue})",
            inputs={**self.inputs, self.title_input: title},
            issue=issue,
            week=week,
        )


class PlanConfig(_Model):
    version: Literal[1]
    time_zone: str = Field(min_length=1, max_length=64)
    calendar: str | None = Field(
        default=None,
        pattern=NAME_PATTERN,
        description="Calendar alias from the tools config. Unset: plan without a calendar.",
    )
    jql: str = Field(min_length=1, max_length=1000)
    block_minutes: int = Field(default=90, ge=15, le=240)
    max_tasks_per_week: int = Field(default=8, ge=1, le=30)
    blocks: tuple[PlanBlock, ...] = Field(min_length=1, max_length=50)
    agents: tuple[AgentRoute, ...] = ()
    blocked_statuses: tuple[str, ...] = ("Blocked",)
    blocked_labels: tuple[str, ...] = ("blocked",)

    @field_validator("time_zone")
    @classmethod
    def _known_zone(cls, name: str) -> str:
        try:
            ZoneInfo(name)
        except (ZoneInfoNotFoundError, ValueError, OSError):
            raise ValueError("time_zone is not a known IANA zone") from None
        return name

    @field_validator("jql")
    @classmethod
    def _order_not_dates(cls, jql: str) -> str:
        if _DUE.search(jql):
            raise ValueError("the plan goes by ticket order, never by due date: remove it from jql")
        return jql

    @model_validator(mode="after")
    def _consistent(self) -> Self:
        for day in DAYS:
            spans = sorted((b.start, b.end) for b in self.blocks if b.day == day)
            if any(nxt[0] < prev[1] for prev, nxt in pairwise(spans)):
                raise ValueError(f"two plan blocks overlap on {day}")
        labels = [r.label.casefold() for r in self.agents]
        if len(labels) != len(set(labels)):
            raise ValueError("two agents share a ticket label")
        return self

    @property
    def tz(self) -> ZoneInfo:
        return ZoneInfo(self.time_zone)

    @property
    def block_length(self) -> timedelta:
        return timedelta(minutes=self.block_minutes)

    @property
    def assignable(self) -> frozenset[str]:
        """The agents `assign_task` may queue work for."""
        return frozenset(r.agent for r in self.agents)

    def local(self, instant: datetime) -> datetime:
        return instant.astimezone(self.tz)


def load_plan_config(path: Path | None = None) -> PlanConfig:
    """Load a plan config. No path = the public demo config bundled with this package."""
    try:
        if path is None:
            raw = files("measured_ops").joinpath("config", DEMO_PLAN).read_text("utf-8")
        else:
            raw = path.read_text(encoding="utf-8")
        return PlanConfig.model_validate(tomllib.loads(raw))
    except (OSError, tomllib.TOMLDecodeError, ValueError) as exc:
        where = "the demo plan config" if path is None else f"plan config {path}"
        raise ToolConfigError(f"{where} is unusable: {exc}") from exc


def plan_config_from_env(env: Mapping[str, str] | None = None) -> PlanConfig | None:
    """The config `MEASURED_OPS_PLAN_CONFIG` names, or None when it's unset (no planning)."""
    raw = (os.environ if env is None else env).get(ENV_PLAN, "").strip()
    return load_plan_config(Path(raw)) if raw else None
