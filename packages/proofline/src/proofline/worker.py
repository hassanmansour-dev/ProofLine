"""What `proofline worker` runs (ADR-0024): which agents, tools and checks this deployment
has, read from its config. A part that isn't configured is left out, not faked: no posting
config, no `publish_post`; no plan config, no orchestrator."""

from __future__ import annotations

import logging

from measured_ops.admin_worker import Wire, Wiring
from measured_ops.agent import Agent
from measured_ops.checks import build_action_checks
from measured_ops.intake import intake_from_env
from measured_ops.judge_log import JudgeLog, judge_log_from_env
from measured_ops.ops_store import AgentRow, PgOpsStore
from measured_ops.planning import build_orchestrator, plan_config_from_env, with_task_assignment
from measured_ops.posting import posting_facts_from_env
from measured_ops.posting.buffer import buffer_channels, buffer_from_env
from measured_ops.tools.config import tools_config_from_env
from measured_ops.tools.errors import ToolConfigError
from measured_ops.tools.mcp import executors_from_env
from measured_ops.tools.specs import ORCHESTRATOR
from proofline.agent import AGENT_NAME, ContentAgent
from proofline.context import Deps

log = logging.getLogger("proofline.worker")


def log_buffer_channels() -> None:
    """With a Buffer key, say which channels it reaches and their ids, for the config's
    variables. It never stops the start."""
    try:
        for line in buffer_channels():
            log.info("buffer: %s", line)
    except Exception as exc:  # the class only: a message could quote the request
        log.warning("buffer: the channels could not be listed (%s)", type(exc).__name__)


def build_wiring(deps: Deps) -> tuple[Wire, list[AgentRow], JudgeLog]:
    """Reads and checks the config now, so a mistake stops the start and not a run."""
    facts = posting_facts_from_env()
    if facts is not None:
        log_buffer_channels()
    tools = tools_config_from_env()
    plan = plan_config_from_env()
    if plan is not None and tools is None:
        raise ToolConfigError("a plan config needs MEASURED_OPS_TOOLS_CONFIG: it reads tickets")
    if plan is not None and tools is not None:
        build_orchestrator(tools, plan)  # only to check it: a missing part stops the start
        if unknown := plan.assignable - {AGENT_NAME}:
            raise ToolConfigError(f"the plan gives tickets to unknown agents: {sorted(unknown)}")
    executors = executors_from_env()
    judge_log = judge_log_from_env()
    content = ContentAgent(deps, judge_log=judge_log, channels=facts.connectors() if facts else {})
    rows = [
        AgentRow(
            AGENT_NAME, "Content", "agent", model=deps.settings.writer_model, tools=("web.search",)
        )
    ]
    if plan is not None:
        rows.append(AgentRow(ORCHESTRATOR, "Orchestrator", "agent"))

    intake = intake_from_env(facts)
    buffer = (
        buffer_from_env(facts)
        if intake is not None and facts is not None and "buffer" in facts.connectors().values()
        else None
    )

    def wire(store: PgOpsStore) -> Wiring:
        agents: list[Agent] = [content]
        runs = executors
        if plan is not None and tools is not None:
            agents.append(build_orchestrator(tools, plan, jobs=store))
            runs = with_task_assignment(executors, store, plan)
        chore = None if intake is None else intake(store, buffer.live_link if buffer else None).run
        return Wiring(agents, runs, build_action_checks(facts), chore)

    return wire, rows, judge_log
