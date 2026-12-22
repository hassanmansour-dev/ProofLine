"""Executable action types (C5, ADR-0022): their params, target and preview. Pure: no
tool calls, no I/O, no MCP import, so agents, the supervisor and tests use them freely.

An agent proposes an executable action with `spec.propose(task_id, params)`: the target
and the preview are rendered here from the params. The supervisor's eval node re-checks
every executable action with `spec.check(action)`, so an agent can't show the human one
thing and have the executor run another: what's approved is exactly what runs.

Two types in C5, both from docs/PLAN.md, and one for posting:
- `triage_ticket` (policy: auto in the demo): move a Jira issue to a status, add or
  remove labels, set its priority. Only issues of the configured projects.
- `schedule_calendar_block` (policy: approval, per C3): put one block on a configured
  calendar. Personal calendars only: the config holds aliases for them, never work ones.
- `publish_post` (policy: approval, and no table can say auto; ADR-0025): publish one text on
  one configured channel. The preview holds every character that would be sent.

From C6 (ADR-0026):
- `assign_task` (policy: auto): queue one task for one configured agent. Internal work
  only: whatever that agent proposes still goes through the policy on its own.
"""

from __future__ import annotations

import builtins
import hashlib
import json
import re
import unicodedata
from abc import ABC, abstractmethod
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any, Literal, Self

from pydantic import (
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    JsonValue,
    field_validator,
    model_validator,
)

from measured_ops.agent import AgentContractError
from measured_ops.contracts import NAME_PATTERN, PendingAction, RiskLevel
from measured_ops.tools.errors import ScopeError

ISSUE_KEY_RE = re.compile(r"^([A-Z][A-Z0-9_]{1,9})-[1-9][0-9]{0,8}$")
LABEL_PATTERN = r"^[A-Za-z0-9_.:-]{1,50}$"
ONE_LINE = r"^[^\r\n]+$"
MAX_BLOCK = timedelta(hours=12)

APPROVE_DRAFT = "approve_draft"  # never executed (ADR-0019): no spec, no executor, ever
APPROVE_PLAN = "approve_plan"  # the weekly plan draft: a human reads it, nothing runs (ADR-0026)

ORCHESTRATOR = "orchestrator"  # the only agent that may assign tasks, and never to itself
WEEK_PATTERN = r"^\d{4}-W(0[1-9]|[1-4]\d|5[0-3])$"
MAX_INPUTS_JSON = 6000
RESERVED_INPUTS = frozenset({"revision", "previous_preview"})  # the supervisor writes these


@dataclass(frozen=True)
class ToolScope:
    """What the executors may touch, from config: Jira projects, calendar aliases, posting
    channels and assignable agents."""

    jira_projects: frozenset[str] = frozenset()
    calendars: frozenset[str] = frozenset()
    # posting channel alias → its connector (ADR-0025): both are what the human approved
    posting_channels: Mapping[str, str] = field(default_factory=dict)
    agents: frozenset[str] = frozenset()  # who `assign_task` may queue work for (ADR-0026)


class _Params(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, str_strip_whitespace=True)


class TriageParams(_Params):
    """A ticket move and/or label and priority changes on one issue."""

    issue: str = Field(pattern=ISSUE_KEY_RE.pattern, description="Issue key, e.g. DEMO-3.")
    to_status: str | None = Field(default=None, max_length=60, pattern=ONE_LINE)
    add_labels: tuple[str, ...] = Field(default=(), max_length=10)
    remove_labels: tuple[str, ...] = Field(default=(), max_length=10)
    priority: str | None = Field(default=None, max_length=60, pattern=ONE_LINE)
    reason: str = Field(min_length=1, max_length=300, description="Why, for the human.")

    @model_validator(mode="after")
    def _a_real_change(self) -> Self:
        if not (self.to_status or self.add_labels or self.remove_labels or self.priority):
            raise ValueError("a triage changes something: status, labels or priority")
        bad = [x for x in (*self.add_labels, *self.remove_labels) if not re.match(LABEL_PATTERN, x)]
        if bad:
            raise ValueError(f"labels are 1-50 letters, digits or _.:- (got {len(bad)} invalid)")
        both = set(self.add_labels) & set(self.remove_labels)
        if both:
            raise ValueError("a label can't be both added and removed")
        return self

    @property
    def project(self) -> str:
        match = ISSUE_KEY_RE.match(self.issue)
        assert match is not None  # the field pattern guarantees it
        return match.group(1)


class BlockParams(_Params):
    """One time block on one configured calendar."""

    calendar: str = Field(pattern=NAME_PATTERN, description="Calendar alias from the config.")
    title: str = Field(min_length=1, max_length=120, pattern=ONE_LINE)
    start: AwareDatetime
    end: AwareDatetime
    description: str | None = Field(default=None, max_length=1000)

    @model_validator(mode="after")
    def _sane_span(self) -> Self:
        if self.end <= self.start:
            raise ValueError("a block ends after it starts")
        if self.end - self.start > MAX_BLOCK:
            raise ValueError(f"a block is at most {MAX_BLOCK.seconds // 3600} hours")
        return self


class AssignParams(_Params):
    """One task for one agent. `goal` and `inputs` are exactly what its `Task` gets."""

    agent: str = Field(pattern=NAME_PATTERN)
    goal: str = Field(min_length=1, max_length=500, pattern=ONE_LINE)
    inputs: dict[str, JsonValue] = Field(default_factory=dict)
    issue: str | None = Field(default=None, pattern=ISSUE_KEY_RE.pattern)
    week: str | None = Field(default=None, pattern=WEEK_PATTERN, description="e.g. 2026-W48")

    @model_validator(mode="after")
    def _plain_inputs(self) -> Self:
        if len(json.dumps(self.inputs)) > MAX_INPUTS_JSON:
            raise ValueError(f"inputs are at most {MAX_INPUTS_JSON} characters of JSON")
        if RESERVED_INPUTS & set(self.inputs):
            raise ValueError(f"the supervisor sets {sorted(RESERVED_INPUTS)}, not a proposal")
        return self


class ActionSpec[P: _Params](ABC):
    """One executable action type: how its params become a target and a preview."""

    type: str
    params_model: builtins.type[P]

    def parse(self, params: Mapping[str, Any]) -> P:
        return self.params_model.model_validate(dict(params))

    @abstractmethod
    def target(self, params: P) -> str: ...

    @abstractmethod
    def preview(self, params: P) -> str: ...

    @abstractmethod
    def identity(self, params: P) -> dict[str, Any]:
        """What the action changes, without the explanation: two proposals with the same
        identity are the same change (a revision re-proposing an approved action)."""

    @abstractmethod
    def check_scope(self, params: P, scope: ToolScope) -> None:
        """Raise ScopeError if the action touches anything outside `scope`."""

    def key(self, params: P) -> str:
        blob = json.dumps({"type": self.type, **self.identity(params)}, sort_keys=True)
        return hashlib.sha256(blob.encode()).hexdigest()

    def propose(
        self, task_id: str, params: P, *, risk_level: RiskLevel = "medium"
    ) -> PendingAction:
        """The PendingAction for `params`, with its target and preview rendered here."""
        return PendingAction(
            task_id=task_id,
            type=self.type,
            target=self.target(params),
            preview=self.preview(params),
            params=params.model_dump(mode="json"),
            risk_level=risk_level,
        )

    def check(self, action: PendingAction) -> P:
        """The action's params, if its target and preview are the ones they render to.
        Raises AgentContractError otherwise: the human would approve something else."""
        if action.type != self.type:
            raise AgentContractError(f"action {action.id} is {action.type}, not {self.type}")
        try:
            params = self.parse(action.params)
        except ValueError as exc:  # pydantic's ValidationError is a ValueError
            raise AgentContractError(
                f"action {action.id} ({self.type}) has invalid params: {_fields(exc)}"
            ) from exc
        if action.target != self.target(params) or action.preview != self.preview(params):
            raise AgentContractError(
                f"action {action.id} ({self.type}): its target or preview doesn't match its "
                "params; propose it with the action spec so the human sees what runs"
            )
        return params


def _fields(exc: ValueError) -> str:
    """Which fields failed, and how, without the values (they may be personal)."""
    errors = getattr(exc, "errors", None)
    if not callable(errors):
        return "invalid"
    return "; ".join(
        f"{'.'.join(str(p) for p in e.get('loc', ())) or 'params'}: {e.get('type', 'invalid')}"
        for e in errors()
    )


class TriageSpec(ActionSpec[TriageParams]):
    type = "triage_ticket"
    params_model = TriageParams

    def target(self, params: TriageParams) -> str:
        return f"jira:{params.issue}"

    def preview(self, params: TriageParams) -> str:
        lines = [f"Ticket triage: {params.issue}"]
        if params.to_status:
            lines.append(f"- Move to: {params.to_status}")
        if params.add_labels:
            lines.append(f"- Add labels: {', '.join(params.add_labels)}")
        if params.remove_labels:
            lines.append(f"- Remove labels: {', '.join(params.remove_labels)}")
        if params.priority:
            lines.append(f"- Priority: {params.priority}")
        lines.append(f"Why: {params.reason}")
        return "\n".join(lines)

    def identity(self, params: TriageParams) -> dict[str, Any]:
        return {
            "issue": params.issue,
            "to_status": params.to_status,
            "add_labels": sorted(params.add_labels),
            "remove_labels": sorted(params.remove_labels),
            "priority": params.priority,
        }

    def check_scope(self, params: TriageParams, scope: ToolScope) -> None:
        if params.project not in scope.jira_projects:
            raise ScopeError(f"{params.issue} is not in a configured Jira project")


class CalendarBlockSpec(ActionSpec[BlockParams]):
    type = "schedule_calendar_block"
    params_model = BlockParams

    def target(self, params: BlockParams) -> str:
        return f"calendar:{params.calendar}"

    def preview(self, params: BlockParams) -> str:
        minutes = int((params.end - params.start).total_seconds() // 60)
        span = f"{minutes // 60} h {minutes % 60:02d} min"
        lines = [
            f"Calendar block: {params.calendar}",
            f"- What: {params.title}",
            f"- Start: {params.start.isoformat()}",
            f"- End: {params.end.isoformat()} ({span})",
        ]
        if params.description:
            lines.append(f"- Notes: {params.description}")
        return "\n".join(lines)

    def identity(self, params: BlockParams) -> dict[str, Any]:
        return {
            "calendar": params.calendar,
            "title": params.title,
            "start": params.start.astimezone(UTC).isoformat(),
            "end": params.end.astimezone(UTC).isoformat(),
        }

    def check_scope(self, params: BlockParams, scope: ToolScope) -> None:
        if params.calendar not in scope.calendars:
            raise ScopeError(f"calendar {params.calendar!r} is not in the config")


POST_TEXT_MAX = 3000
FIRST_COMMENT_MAX = 1250  # LinkedIn's limit for a first comment, in Buffer's reference
# Two invisible characters that emoji are made of; the checks read past them.
_IN_EMOJI = "\u200d\ufe0f"


def _unseen(text: str) -> bool:
    """Control, invisible, line-separator and text-direction characters (but newline and
    tab): text he can't see, or sees in another order than the reader does."""
    return any(
        unicodedata.category(c) in ("Cc", "Cf", "Zl", "Zp", "Cn", "Co", "Cs")
        for c in text
        if c not in "\n\t" + _IN_EMOJI
    )


class PostVideo(_Params):
    """One uploaded video. `path` is its object in private storage, which nothing can
    overwrite, so the file he watched is the file that goes out."""

    path: str = Field(pattern=r"^[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}\.mp4$")
    name: str = Field(min_length=1, max_length=200, pattern=ONE_LINE)
    size: int = Field(gt=0, description="Bytes.")


class PublishParams(_Params):
    """One post on one configured channel, exactly as it goes out (ADR-0025)."""

    channel: str = Field(pattern=NAME_PATTERN, description="Channel alias from the config.")
    connector: Literal["manual", "buffer"]
    text: str = Field(min_length=1, max_length=POST_TEXT_MAX)
    first_comment: str | None = Field(default=None, min_length=1, max_length=FIRST_COMMENT_MAX)
    language: Literal["en", "fr"] = "en"
    kind: Literal["post", "episode", "book"] = "post"
    episode: int | None = Field(default=None, ge=1, le=10_000)
    video: PostVideo | None = None
    title: str | None = Field(
        default=None,
        min_length=1,
        max_length=100,
        pattern=r"^[^\r\n<>]+$",
        description="The video's title, for a platform that shows one (YouTube).",
    )
    post_at: str | None = Field(
        default=None, max_length=40, description="ISO time with its offset; unset: after his yes."
    )

    @property
    def due(self) -> datetime | None:
        """When it may go out, or None: right after the approval."""
        return datetime.fromisoformat(self.post_at) if self.post_at else None

    @field_validator("post_at")
    @classmethod
    def _a_moment(cls, value: str | None) -> str | None:
        if value is not None and datetime.fromisoformat(value).utcoffset() is None:
            raise ValueError("the time to post needs its UTC offset")
        return value

    @model_validator(mode="after")
    def _publishable(self) -> Self:
        if (self.kind == "episode") != (self.episode is not None):
            raise ValueError("an episode post has an episode number, and no other post does")
        if any(_unseen(t or "") for t in (self.text, self.first_comment, self.title)):
            raise ValueError("control, zero-width or text-direction characters can't be reviewed")
        return self


def megabytes(size: int) -> str:
    return f"{size / 1_000_000:.1f} MB"


class PublishPostSpec(ActionSpec[PublishParams]):
    type = "publish_post"
    params_model = PublishParams

    def target(self, params: PublishParams) -> str:
        return f"post:{params.channel}"

    def preview(self, params: PublishParams) -> str:
        kind = f"episode {params.episode}" if params.kind == "episode" else params.kind
        how = {
            "manual": "manual (nothing is sent, you copy and post it)",
            "buffer": "buffer (published right after approval)"
            if params.due is None
            else "buffer (published at the time below, once approved)",
        }[params.connector]
        lines = [
            f"Post to {params.channel}",
            f"- Connector: {how}",
            f"- Language: {'French' if params.language == 'fr' else 'English'}",
            f"- Kind: {kind}",
            f"- Length: {len(params.text)} characters",
            f"- First comment: {'yes, below' if params.first_comment else 'none'}",
            *(
                [f"- Video: {params.video.name} ({megabytes(params.video.size)})"]
                if params.video
                else []
            ),
            *([f"- Title: {params.title}"] if params.title else []),
            *([f"- Goes out: {params.due:%A %Y-%m-%d %H:%M (%Z)}"] if params.due else []),
            "",
            "## Text",
            "",
            params.text,
        ]
        if params.first_comment:
            lines += ["", "## First comment", "", params.first_comment]
        return "\n".join(lines)

    def identity(self, params: PublishParams) -> dict[str, Any]:
        # The same text on the same channel is the same post: a new first comment or a new
        # connector must not publish it a second time.
        return {"channel": params.channel, "text": params.text}

    def check_scope(self, params: PublishParams, scope: ToolScope) -> None:
        connector = scope.posting_channels.get(params.channel)
        if connector is None:
            raise ScopeError(f"channel {params.channel!r} is not in the posting config")
        if connector != params.connector:
            raise ScopeError(
                f"channel {params.channel!r} uses connector {connector}, not {params.connector}"
            )


class AssignTaskSpec(ActionSpec[AssignParams]):
    type = "assign_task"
    params_model = AssignParams

    def target(self, params: AssignParams) -> str:
        return f"agent:{params.agent}"

    def preview(self, params: AssignParams) -> str:
        lines = [f"Assign a task: {params.agent}"]
        if params.issue:
            lines.append(f"- Ticket: {params.issue}")
        if params.week:
            lines.append(f"- Week: {params.week}")
        # Ticket text is untrusted. As JSON in a code block it can't add lines or Markdown,
        # and it stays as written, so the eval node's injection check still sees it.
        gets = {"goal": params.goal, "inputs": params.inputs}
        body = json.dumps(gets, indent=2, ensure_ascii=False)
        return "\n".join([*lines, "", "What the agent gets:", "```json", body, "```"])

    def identity(self, params: AssignParams) -> dict[str, Any]:
        # A ticket goes to an agent once a week, even if its title changed since.
        if params.issue and params.week:
            return {"agent": params.agent, "issue": params.issue, "week": params.week}
        return params.model_dump(mode="json")

    def check_scope(self, params: AssignParams, scope: ToolScope) -> None:
        if params.agent == ORCHESTRATOR:
            raise ScopeError("the orchestrator can't be assigned tasks")
        if params.agent not in scope.agents:
            raise ScopeError(f"agent {params.agent!r} is not assignable in the config")
        if params.issue and params.issue.split("-", 1)[0] not in scope.jira_projects:
            raise ScopeError(f"{params.issue} is not in a configured Jira project")


TRIAGE = TriageSpec()
CALENDAR_BLOCK = CalendarBlockSpec()
PUBLISH_POST = PublishPostSpec()
ASSIGN_TASK = AssignTaskSpec()

# Every executable type. A type here never runs without a configured executor (the
# supervisor fails loudly); a type not here is never executed ("manual" outcome).
SPECS: dict[str, ActionSpec[Any]] = {
    TRIAGE.type: TRIAGE,
    CALENDAR_BLOCK.type: CALENDAR_BLOCK,
    PUBLISH_POST.type: PUBLISH_POST,
    ASSIGN_TASK.type: ASSIGN_TASK,
}
assert APPROVE_DRAFT not in SPECS  # ADR-0019
assert APPROVE_PLAN not in SPECS  # ADR-0026
