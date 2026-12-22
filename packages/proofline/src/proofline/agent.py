"""The content agent (C8, ADR-0019): the pipeline as a Measured Ops agent.

    Task(agent="content", inputs={topic, audience}) ──▶ planner → researcher →
    writer ⇄ critic → finalizer ──▶ AgentResult(actions=[approve_draft])

With `channel` in the inputs it proposes one `publish_post` instead (ADR-0025): the plain
LinkedIn text, with the sources' links as the first comment. That one is published by its
executor once Hassan approves it. The agent is given the channels and their connectors; it
reads no config itself.

With `text` as well, the words are his: they are proposed exactly as given and no model runs.
`video` goes with either: the post's one uploaded video, and `title` its title on YouTube.

Without a channel: one action per topic, `approve_draft`, whose preview holds the LinkedIn post, the
1-minute clip script and the lesson outline (`render.approve_draft_preview`). It
**never publishes**: approving it only moves it to `ready`; no executor is ever
registered for this type, and Hassan pastes the post himself (ADR-0019).

The critic's score is this agent's own quality loop. The supervisor's eval node writes
`eval_scores` (ADR-0008); this agent never does.

Dependencies come through the constructor (`Deps`: settings, LLM, researcher), so the
supervisor needs nothing agent-specific. The pipeline runs nested in the supervisor's
thread: it inherits the thread id (outputs are keyed by it) and the supervisor's
callbacks, including the masked tracer (ADR-0018).
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Mapping
from typing import Any, TypedDict

from langchain_core.runnables import RunnableConfig
from langgraph.graph import END, START, StateGraph
from pydantic import ValidationError

from measured_ops import AgentResult, PendingAction, Task
from measured_ops.agent import AgentGraph, AgentInput, AgentOutput
from measured_ops.judge_log import JudgeLog, NullJudgeLog, setup_log
from measured_ops.tools.specs import PUBLISH_POST, PublishParams
from proofline.context import Deps
from proofline.graph import build_graph
from proofline.render import approve_draft_preview, post_text, sources_comment
from proofline.research.named import MAX_TEXT_CHARS, SourcesUnreadableError, check_links
from proofline.state import initial_state

log = logging.getLogger("proofline.agent")

AGENT_NAME = "content"
APPROVE_DRAFT = "approve_draft"
TARGET = "manual paste: linkedin"


class _State(TypedDict, total=False):
    task: Task
    result: AgentResult


def _optional_text_input(task: Task, key: str) -> str | None:
    value = task.inputs.get(key)
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError(f"task input {key!r} must be a string")
    return value


def _text_input(task: Task, key: str) -> str:
    value = task.inputs.get(key)
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"task input {key!r} must be a non-empty string")
    return value.strip()


def _post_settings(task: Task, channels: Mapping[str, str]) -> dict[str, Any] | None:
    """The `publish_post` params the task sets, checked before anything is paid for. None
    without a `channel`: the draft is pasted by hand (`approve_draft`)."""
    channel = _optional_text_input(task, "channel")
    if channel is None:
        if task.inputs.get("video") is not None:
            raise ValueError("a video needs a channel to go to")
        return None
    if channel not in channels:
        raise ValueError(f"task input 'channel' is not a configured channel: {channel!r}")
    optional = {
        k: task.inputs[k]
        for k in ("language", "kind", "episode", "video", "title", "post_at")
        if k in task.inputs
    }
    try:
        params = PublishParams.model_validate(
            {"channel": channel, "connector": channels[channel], "text": "x", **optional}
        )
    except ValidationError as exc:
        reasons = "; ".join(e["msg"] for e in exc.errors(include_input=False))
        raise ValueError(f"task inputs for the post are not valid: {reasons}") from None
    return params.model_dump(exclude={"text", "first_comment"})


def _own_words(task: Task, text: str, channels: Mapping[str, str]) -> AgentResult:
    """A post he wrote himself. A revision would have to change his words, so there is none."""
    if task.feedback:
        raise ValueError("this text is yours, so no agent rewrites it: queue the new version")
    post = _post_settings(task, channels)
    if post is None:
        raise ValueError("a post in your own words needs a channel to go to")
    try:
        params = PublishParams(**post, text=text)
    except ValidationError as exc:
        reasons = "; ".join(e["msg"] for e in exc.errors(include_input=False))
        raise ValueError(f"the text can't be a post: {reasons}") from None
    return AgentResult(
        task_id=task.id,
        agent=AGENT_NAME,
        status="succeeded",
        summary="A post in his own words. No model was called.",
        actions=(PUBLISH_POST.propose(task.id, params, risk_level="high"),),
    )


IN_FRENCH = "French-speaking readers: write every part in French, as French written first"


class ContentAgent:
    """Conforms to `measured_ops.Agent`. `channels`: posting channel alias → its connector
    (`PostingFacts.connectors()`); empty means it only proposes `approve_draft`."""

    name = AGENT_NAME

    def __init__(
        self,
        deps: Deps,
        judge_log: JudgeLog | None = None,
        *,
        channels: Mapping[str, str] | None = None,
    ) -> None:
        self.deps = deps
        self.channels = dict(channels or {})
        self.judge_log: JudgeLog = NullJudgeLog() if judge_log is None else judge_log

    def build(self) -> AgentGraph:
        deps = self.deps
        judge_log = self.judge_log
        channels = self.channels
        # No checkpoints of its own: its state types aren't in the supervisor's serde
        # allowlist, so a cut-off run must restart, not resume from an unreadable
        # checkpoint. It still gets the thread id and callbacks from the supervisor.
        pipeline = build_graph().compile(checkpointer=False)

        log_ready = False

        async def draft(state: _State) -> dict[str, Any]:
            nonlocal log_ready
            task = state["task"]
            if not log_ready:
                # Before anything is paid for: a judge log that can't be set up raises here
                # (a later write error is only logged, so it must not be the first sign).
                await setup_log(judge_log)
                log_ready = True
            try:
                own_text = _optional_text_input(task, "text")
                if own_text is not None:
                    return {"result": _own_words(task, own_text, channels)}
                topic = _text_input(task, "topic")
                audience = _text_input(task, "audience")
                previous_preview = _optional_text_input(task, "previous_preview")
                post = _post_settings(task, channels)
                links = check_links(task.inputs.get("sources"))
                source_text = _optional_text_input(task, "source_text")
                if source_text is not None and len(source_text) > MAX_TEXT_CHARS:
                    raise ValueError("task input 'source_text' is too long")
                only = task.inputs.get("sources_only", False)
                if not isinstance(only, bool):
                    raise ValueError("task input 'sources_only' must be true or false")
            except ValueError as exc:
                return {"result": _failed(task, str(exc))}

            if post is not None and post["language"] == "fr":
                audience = f"{audience}. {IN_FRENCH}"

            settings = deps.settings
            inputs = initial_state(
                topic,
                audience,
                settings.run_config(),
                feedback=task.feedback,
                previous_preview=previous_preview,
                sources=links,
                source_text=source_text,
                sources_only=only,
            )
            # No `configurable` and no `callbacks`: the thread id and the masked tracer
            # come from the supervisor's run.
            cfg = RunnableConfig(
                run_name="content-pipeline",
                recursion_limit=settings.recursion_limit,
                metadata={"task_id": task.id},
            )
            try:
                out = await pipeline.ainvoke(inputs, cfg, context=deps)
            except SourcesUnreadableError as exc:
                return {"result": _failed(task, str(exc))}

            final = out["final_script"]
            if post is None:
                action = PendingAction(
                    task_id=task.id,
                    type=APPROVE_DRAFT,
                    target=TARGET,
                    preview=approve_draft_preview(
                        out["draft"], out["research_notes"], out["outline"]
                    ),
                    risk_level="medium",
                )
            else:
                try:
                    params = PublishParams(
                        **post,
                        text=post_text(out["draft"]),
                        first_comment=sources_comment(out["draft"], out["research_notes"]),
                    )
                except ValidationError as exc:
                    reasons = "; ".join(e["msg"] for e in exc.errors(include_input=False))
                    return {"result": _failed(task, f"the draft can't be a post: {reasons}")}
                action = PUBLISH_POST.propose(task.id, params, risk_level="high")
            revisions = final.revision_count
            score = (
                "no critic score"
                if final.final_score is None
                else f"critic {final.final_score:.1f}"
            )
            summary = (
                f"Drafted “{final.title}”: {final.word_count} words, {score} after "
                f"{revisions} revision{'' if revisions == 1 else 's'}."
            )
            log.info("content: task %s → action %s (%s)", task.id, action.id, score)
            critique = out.get("critique")
            if critique is not None:  # ids and scores only, never the draft (ADR-0019)
                scores: dict[str, float] = {c.criterion: c.score for c in critique.scores}
                try:
                    # in a thread: the log may be Postgres (C10), and this is an async node
                    await asyncio.to_thread(
                        judge_log.record_critic, action.id, {**scores, "overall": critique.overall}
                    )
                except Exception:  # a file error or a database error
                    # the draft is paid for and stands; a lost log line must not undo it
                    log.exception("content: couldn't write the judge log for %s", action.id)
            return {
                "result": AgentResult(
                    task_id=task.id,
                    agent=AGENT_NAME,
                    status="succeeded",
                    summary=summary,
                    actions=(action,),
                )
            }

        builder = StateGraph(_State, input_schema=AgentInput, output_schema=AgentOutput)
        builder.add_node("draft", draft)
        builder.add_edge(START, "draft")
        builder.add_edge("draft", END)
        return builder.compile()


def _failed(task: Task, error: str) -> AgentResult:
    return AgentResult(task_id=task.id, agent=AGENT_NAME, status="failed", summary="", error=error)
