"""Test-only pieces for the admin worker (ADR-0024): settings, a tracker kept in a file so
two processes share it, and executors that need approval."""

from __future__ import annotations

import json
import os
import signal
from datetime import time
from pathlib import Path
from zoneinfo import ZoneInfo

from tool_fakes import FakeJira, fake_executors

from measured_evals.budget import Budget
from measured_ops import ApprovalPolicy, load_policy
from measured_ops.admin_worker import WorkerSettings
from measured_ops.prices import load_model_prices
from measured_ops.tools.executors import Executors


class FileJira(FakeJira):
    """A `FakeJira` whose issues and write log live in a file."""

    def __init__(self, path: Path, *, die_after_write: bool = False) -> None:
        super().__init__()
        self.path = path
        self.die_after_write = die_after_write
        if path.exists():
            saved = json.loads(path.read_text())
            self.issues, self.writes = saved["issues"], saved["writes"]

    async def transition(self, key: str, transition_id: str) -> None:
        await super().transition(key, transition_id)
        self.path.write_text(json.dumps({"issues": self.issues, "writes": self.writes}))
        if self.die_after_write:
            os.kill(os.getpid(), signal.SIGKILL)


def triage_executors(jira: FakeJira) -> Executors:
    return fake_executors(jira)


def approval_policy(**rows: str) -> ApprovalPolicy:
    """The demo policy with moving a ticket set to "approval", so a run pauses on it."""
    demo = load_policy()
    actions = {**demo.actions, "triage_ticket": "approval", **rows}
    return ApprovalPolicy.model_validate({"version": 1, "actions": actions})


def worker_settings(url: str) -> WorkerSettings:
    return WorkerSettings(
        db_url=url,
        budget=Budget(max_calls=10),
        policy=approval_policy(),
        prices=load_model_prices(),
        times=(time(7), time(21)),
        tz=ZoneInfo("America/Toronto"),
    )
