"""First half of the C6 e2e run, in its own process (test_plan_e2e.py).

`python plan_e2e_child.py <checkpointer url> <thread id> <queue file>`

The orchestrator reads the demo tracker and calendar over MCP (stdio), plans the sample
week and proposes it. Tasks for agents are queued at once (policy: auto). The run pauses on
the plan draft; this process approves the draft, which runs nothing, and exits with the run
paused on the first calendar block. Prints both interrupt payloads as JSON.
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
from datetime import datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from langgraph.types import Command
from plan_fakes import FileJobQueue, plan_config

from measured_ops import ApprovalDecision, Task, initial_ops_state, load_policy
from measured_ops.checkpoint import open_checkpointer
from measured_ops.planning import build_orchestrator, with_task_assignment
from measured_ops.supervisor import build_supervisor
from measured_ops.tools.config import load_tools_config
from measured_ops.tools.mcp import build_executors

NOW = datetime(2026, 11, 29, 18, 0, tzinfo=ZoneInfo("America/Toronto"))  # a Sunday evening


def supervisor(queue: FileJobQueue) -> Any:
    tools, plan = load_tools_config(), plan_config()
    agent = build_orchestrator(tools, plan, jobs=queue)
    agent.clock = lambda: NOW
    executors = with_task_assignment(build_executors(tools), queue, plan)
    return build_supervisor([agent], load_policy(), executors=executors)


def plan_task() -> Any:
    return initial_ops_state(Task(agent="orchestrator", goal="Plan the week."))


async def main(url: str, thread_id: str, queue_file: str) -> None:
    os.environ["LANGGRAPH_STRICT_MSGPACK"] = "true"
    cfg: Any = {"configurable": {"thread_id": thread_id}, "recursion_limit": 40}
    async with open_checkpointer(url) as saver:
        app = supervisor(FileJobQueue(Path(queue_file))).compile(checkpointer=saver)
        out = await app.ainvoke(plan_task(), cfg)
        draft = out["__interrupt__"][0].value
        yes = ApprovalDecision(action_id=draft["action_id"], approved=True)
        out = await app.ainvoke(Command(resume=yes.model_dump()), cfg)
    print(json.dumps({"draft": draft, "block": out["__interrupt__"][0].value}))


if __name__ == "__main__":
    asyncio.run(main(*sys.argv[1:]))
