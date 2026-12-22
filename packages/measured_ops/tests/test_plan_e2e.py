"""C6 end to end (GROW-85's done-when): a sample week in, a plan out, tasks sent to a stub
agent, a calendar block approved in another process and applied once. Over the real MCP
client path (stdio, the demo servers), on SQLite and Postgres, strict msgpack on.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest
from langgraph.types import Command
from plan_e2e_child import plan_task, supervisor
from plan_fakes import FileJobQueue

from measured_ops import ApprovalDecision, Task, initial_ops_state, load_policy
from measured_ops.checkpoint import open_checkpointer
from measured_ops.echo import EchoAgent
from measured_ops.supervisor import build_supervisor
from measured_ops.tools.demo_servers import DEMO_CALENDAR, STATE_ENV, DemoState

pytestmark = pytest.mark.anyio
CHILD = Path(__file__).with_name("plan_e2e_child.py")

SAMPLE_WEEK: dict[str, Any] = {
    "jira": {
        "issues": {
            "DEMO-1": {"summary": "Draft the weekly plan", "status": "To Do", "labels": []},
            "DEMO-2": {
                "summary": "Announce the eval report",
                "status": "To Do",
                "labels": ["agent-echo"],
            },
            "DEMO-3": {"summary": "Write the eval report", "status": "To Do", "labels": []},
            "DEMO-4": {"summary": "Record the demo", "status": "To Do", "labels": ["blocked"]},
            "DEMO-5": {"summary": "Tidy the backlog", "status": "To Do", "labels": []},
            "DEMO-6": {"summary": "Already done", "status": "Done", "labels": []},
        }
    },
    "calendar": {
        "events": {
            DEMO_CALENDAR: [
                {
                    "id": "busy-1",
                    "summary": "Private dinner",
                    "start": "2026-12-03T19:00:00-05:00",
                    "end": "2026-12-03T21:00:00-05:00",
                }
            ]
        }
    },
}


@pytest.fixture
def demo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> DemoState:
    state = DemoState(tmp_path / "demo_tools.json")
    state.save(json.loads(json.dumps(SAMPLE_WEEK)))
    monkeypatch.setenv(STATE_ENV, str(state.path))
    monkeypatch.setenv("LANGGRAPH_STRICT_MSGPACK", "true")
    return state


def _blocks(demo: DemoState) -> list[tuple[str, str]]:
    events = demo.load()["calendar"]["events"][DEMO_CALENDAR]
    return [(e["summary"], e["start"]) for e in events if e["id"] != "busy-1"]


def _cfg(thread_id: str) -> Any:
    return {"configurable": {"thread_id": thread_id}, "recursion_limit": 40}


def _child(url: str, thread_id: str, queue_file: Path) -> dict[str, Any]:
    proc = subprocess.run(
        [sys.executable, str(CHILD), url, thread_id, str(queue_file)],
        capture_output=True,
        text=True,
        timeout=180,
        check=False,
        env={**os.environ},
    )
    assert proc.returncode == 0, proc.stderr[-3000:]
    out: dict[str, Any] = json.loads(proc.stdout.strip().splitlines()[-1])
    return out


async def test_sample_week_to_plan_to_agents_to_calendar(
    checkpointer_url: str, demo: DemoState, tmp_path: Path
) -> None:
    thread_id = f"plan-{uuid4().hex}"
    queue = FileJobQueue(tmp_path / "jobs.json")
    paused = _child(checkpointer_url, thread_id, queue.path)

    # 1. the plan: in ticket order, around the busy evening, the rest moved
    plan = paused["draft"]["preview"]
    assert paused["draft"]["type"] == "approve_plan"
    assert "- Tue Dec 1, 19:00 to 20:30: **DEMO-1** Draft the weekly plan" in plan
    assert "- Sat Dec 5, 09:00 to 10:30: **DEMO-3** Write the eval report" in plan
    assert "- **DEMO-2** Announce the eval report (echo)" in plan
    assert "- **DEMO-5** Tidy the backlog: no whole block is left" in plan
    assert "## Blocked, waiting on something else\n\n- **DEMO-4** Record the demo" in plan
    assert "DEMO-6" not in plan
    assert "dinner" not in plan

    # 2. the agent's task is queued, and a stub agent runs it through the supervisor
    assert await queue.find("missing") is None  # loads the file the other process wrote
    [job] = queue.jobs
    assert (job.agent, job.jira_key) == ("echo", "DEMO-2")
    async with open_checkpointer(checkpointer_url) as saver:
        stub = build_supervisor([EchoAgent("draft_content")], load_policy())
        done = await stub.compile(checkpointer=saver).ainvoke(
            initial_ops_state(Task(agent=job.agent, goal=job.goal, inputs=job.inputs)),
            _cfg(f"job-{thread_id}"),
        )
    assert [r.status for r in done["results"]] == ["succeeded"]
    assert done["results"][0].actions[0].preview == f"Draft post: {job.goal}"

    # 3. no block is on the calendar until it's approved, here, in another process
    assert _blocks(demo) == []
    block = paused["block"]
    assert (block["type"], block["target"]) == ("schedule_calendar_block", "calendar:personal")
    async with open_checkpointer(checkpointer_url) as saver:
        app = supervisor(queue).compile(checkpointer=saver)
        assert (await app.aget_state(_cfg(thread_id))).next == ("gate",)
        yes = ApprovalDecision(action_id=block["action_id"], approved=True)
        out = await app.ainvoke(Command(resume=yes.model_dump()), _cfg(thread_id))
        first = [("DEMO-1 Draft the weekly plan [2026-W49]", "2026-12-01T19:00:00-05:00")]
        assert _blocks(demo) == first

        # the second block is refused and never lands
        no = ApprovalDecision(action_id=out["__interrupt__"][0].value["action_id"], approved=False)
        out = await app.ainvoke(Command(resume=no.model_dump()), _cfg(thread_id))
        assert "__interrupt__" not in out
        assert sorted((o.type, o.status) for o in out["executed"]) == [
            ("approve_plan", "manual"),
            ("assign_task", "applied"),
            ("schedule_calendar_block", "applied"),
        ]

        # 4. planning the same week again repeats neither the block nor the task
        again = await app.ainvoke(plan_task(), _cfg(f"again-{thread_id}"))
        assert [a.type for a in again["pending_actions"]] == [
            "approve_plan",
            "schedule_calendar_block",
        ]
        draft, only = again["pending_actions"]
        assert "**DEMO-1** Draft the weekly plan (already on the calendar)" in draft.preview
        assert "(echo, already queued)" in draft.preview
        assert only.params["title"].startswith("DEMO-3 ")
    assert _blocks(demo) == first
    await queue.find("reload")
    assert len(queue.jobs) == 1
