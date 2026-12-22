"""Test-only fakes for C6: job queues (in memory and in a file) and a demo plan config.

Fixtures, never evidence: every ticket, title and time here is made up.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from pydantic import JsonValue

from measured_ops.planning.config import PlanConfig


@dataclass(frozen=True)
class Job:
    id: str
    key: str
    agent: str
    goal: str
    inputs: dict[str, JsonValue]
    jira_key: str | None


class MemoryJobQueue:
    """`JobQueue` over a list. `calls` records the order of finds and enqueues."""

    def __init__(self) -> None:
        self.jobs: list[Job] = []
        self.calls: list[str] = []

    async def find(self, key: str) -> str | None:
        self.calls.append("find")
        return next((j.id for j in self.jobs if j.key == key), None)

    async def enqueue(
        self,
        key: str,
        agent: str,
        goal: str,
        inputs: Mapping[str, JsonValue],
        jira_key: str | None,
    ) -> str:
        self.calls.append("enqueue")
        job = Job(f"job-{len(self.jobs) + 1}", key, agent, goal, dict(inputs), jira_key)
        self.jobs.append(job)
        return job.id


class FileJobQueue(MemoryJobQueue):
    """The same queue in one JSON file, so two processes see it (the e2e test)."""

    def __init__(self, path: Path) -> None:
        super().__init__()
        self.path = path

    def _load(self) -> None:
        if self.path.exists():
            self.jobs = [Job(**raw) for raw in json.loads(self.path.read_text("utf-8"))]

    async def find(self, key: str) -> str | None:
        self._load()
        return await super().find(key)

    async def enqueue(self, *args: Any, **kwargs: Any) -> str:
        self._load()
        job_id = await super().enqueue(*args, **kwargs)
        self.path.write_text(json.dumps([vars(j) for j in self.jobs]), "utf-8")
        return job_id


def plan_config(**overrides: Any) -> PlanConfig:
    """Two evenings and a Saturday morning, 4 h 30 min of work blocks; demo values."""
    raw: dict[str, Any] = {
        "version": 1,
        "time_zone": "America/Toronto",
        "calendar": "personal",
        "jql": 'status = "To Do" ORDER BY Rank ASC',
        "block_minutes": 90,
        "max_tasks_per_week": 8,
        "blocks": [
            {"day": "tuesday", "start": "19:00", "end": "20:30", "label": "Build evening"},
            {"day": "thursday", "start": "19:00", "end": "20:30", "label": "Build evening"},
            {"day": "saturday", "start": "09:00", "end": "10:30", "label": "Deep work"},
            {
                "day": "sunday",
                "start": "18:00",
                "end": "19:00",
                "label": "Weekly review",
                "kind": "review",
            },
        ],
        "agents": [
            {"label": "agent-echo", "agent": "echo", "goal": "Draft a post for this ticket."}
        ],
    }
    return PlanConfig.model_validate({**raw, **overrides})
