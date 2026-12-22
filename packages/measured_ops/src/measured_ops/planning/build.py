"""Wiring for the orchestrator (C6, ADR-0026)."""

from __future__ import annotations

from dataclasses import replace

from measured_ops.planning.agent import OrchestratorAgent
from measured_ops.planning.config import PlanConfig
from measured_ops.tools.config import ToolsConfig
from measured_ops.tools.errors import ToolConfigError
from measured_ops.tools.executors import AssignTaskExecutor, Executors
from measured_ops.tools.ports import JobQueue, JobReads
from measured_ops.tools.specs import ToolScope


def build_orchestrator(
    config: ToolsConfig, plan: PlanConfig, *, jobs: JobReads | None = None
) -> OrchestratorAgent:
    """The orchestrator over the configured MCP servers, with read clients only. Needs the
    `tools` extra. Pass the job queue as `jobs` so it can see what's already queued."""
    from measured_ops.tools.mcp import build_read_tools  # the extra, only when wiring

    reads = build_read_tools(config)
    if reads.jira is None:
        raise ToolConfigError("the orchestrator needs a [jira] section in the tools config")
    if plan.calendar is None:
        return OrchestratorAgent(plan, reads.jira, None, jobs=jobs)
    if reads.calendar is None or plan.calendar not in config.scope().calendars:
        raise ToolConfigError(f"plan calendar {plan.calendar!r} is not in the tools config")
    return OrchestratorAgent(plan, reads.jira, reads.calendar, jobs=jobs)


def with_task_assignment(
    executors: Executors | None, queue: JobQueue, plan: PlanConfig
) -> Executors:
    """`executors` plus the one that queues tasks, for the plan config's agents only."""
    base = executors or Executors([], ToolScope())
    return base.extended(AssignTaskExecutor(queue), replace(base.scope, agents=plan.assignable))
