"""First half of the posting e2e run, in its own process (test_posting_e2e.py).

`python posting_e2e_child.py <checkpointer url> <thread id> <params as JSON>`: the stub agent
proposes one post, the run pauses at the gate under the demo policy, and the interrupt's
payload is printed as JSON. Nothing here can publish: the service is a fake, in memory.
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
from typing import Any

from posting_fakes import FakeLinks, FakeService, PostStubAgent, buffer_facts

from measured_ops import Task, initial_ops_state
from measured_ops.checkpoint import open_checkpointer
from measured_ops.policy import load_policy
from measured_ops.posting import ManualPublisher, build_publish_executor
from measured_ops.supervisor import build_supervisor
from measured_ops.tools.executors import Executors
from measured_ops.tools.specs import ToolScope


def supervisor(service: FakeService, links: FakeLinks) -> Any:
    facts = buffer_facts()
    executor = build_publish_executor(
        facts, links=links, publishers={"manual": ManualPublisher(), "buffer": service}
    )
    scope = ToolScope(posting_channels=facts.connectors())
    return build_supervisor(
        [PostStubAgent()], load_policy(), executors=Executors([executor], scope)
    )


async def main(url: str, thread_id: str, params: str) -> None:
    os.environ["LANGGRAPH_STRICT_MSGPACK"] = "true"
    cfg: Any = {"configurable": {"thread_id": thread_id}, "recursion_limit": 40}
    task = Task(agent="poster", goal="Post it.", inputs={"post": json.loads(params)})
    service = FakeService()
    async with open_checkpointer(url) as saver:
        app = supervisor(service, FakeLinks()).compile(checkpointer=saver)
        out = await app.ainvoke(initial_ops_state(task), cfg)
    assert service.calls == []  # nothing is even looked up before the approval
    [intr] = out["__interrupt__"]
    print(json.dumps(intr.value))


if __name__ == "__main__":
    asyncio.run(main(*sys.argv[1:]))
