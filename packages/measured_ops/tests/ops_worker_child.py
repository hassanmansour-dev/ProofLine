"""The admin worker in its own process, so a test can kill it (ADR-0024).

`python ops_worker_child.py <ops_worker url> <file> [die]`: runs the echo-style agent whose
action appends a line to <file>. With `die`, the process kills itself right after that
write, before the outcome is saved: the worst moment to crash.
"""

from __future__ import annotations

import asyncio
import os
import sys
from pathlib import Path

from tool_fakes import TriageStubAgent
from worker_fakes import FileJira, triage_executors, worker_settings

from measured_ops.admin_worker import serve
from measured_ops.judge_log import NullJudgeLog
from measured_ops.ops_store import AgentRow

if __name__ == "__main__":
    os.environ["LANGGRAPH_STRICT_MSGPACK"] = "true"
    url, path, *rest = sys.argv[1:]
    jira = FileJira(Path(path), die_after_write="die" in rest)
    raise SystemExit(
        asyncio.run(
            serve(
                worker_settings(url),
                [TriageStubAgent(jira)],
                rows=[AgentRow("ops", "Ops stub", "agent")],
                executors_for=lambda _: triage_executors(jira),
                judge_log=NullJudgeLog(),
                poll_s=0.1,
                retry_s=0.2,
            )
        )
    )
