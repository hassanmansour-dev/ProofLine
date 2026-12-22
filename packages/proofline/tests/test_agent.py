"""The content agent (C8, ADR-0019): the pipeline as a Measured Ops agent.

Fake LLM and the stub researcher: no network, no keys. Runs through the real
supervisor with the demo policy and an in-memory checkpointer, strict msgpack.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.checkpoint.serde.jsonplus import JsonPlusSerializer
from langgraph.types import Command

from measured_ops import ApprovalDecision, Task, initial_ops_state, load_policy
from measured_ops.agent import check_agent_graph
from measured_ops.contracts import SERDE_ALLOWLIST
from measured_ops.posting import build_publish_executor, load_posting_facts
from measured_ops.supervisor import build_supervisor
from measured_ops.tools.executors import Executors
from measured_ops.tools.specs import PUBLISH_POST, ToolScope
from proofline.agent import APPROVE_DRAFT, ContentAgent
from tests.fakes import FakeLLM, make_critique, make_deps, make_draft, make_outline

pytestmark = pytest.mark.anyio

TOPIC = "Why every AI loop needs an exit"


@pytest.fixture(autouse=True)
def _strict_serde(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LANGGRAPH_STRICT_MSGPACK", "true")


def _agent(tmp_path: Path, *critic_scores: int) -> ContentAgent:
    llm = FakeLLM().queue(make_outline())
    for score in critic_scores or (9,):
        llm.queue(make_draft(), make_critique(score))
    return ContentAgent(make_deps(tmp_path, llm))


def _app(agent: ContentAgent) -> Any:
    saver = InMemorySaver(serde=JsonPlusSerializer(allowed_msgpack_modules=SERDE_ALLOWLIST))
    executors = None
    if agent.channels:  # the demo posting config: every channel is manual
        facts = load_posting_facts()
        scope = ToolScope(posting_channels=facts.connectors())
        executors = Executors([build_publish_executor(facts)], scope)
    return build_supervisor([agent], load_policy(), executors=executors).compile(checkpointer=saver)


def _task(**inputs: Any) -> Task:
    return Task(
        agent="content",
        goal="Draft a post and a clip script.",
        inputs={"topic": TOPIC, "audience": "developers new to AI", **inputs},
    )


VIDEO = {
    "path": "00000000-0000-4000-8000-000000000001.mp4",
    "name": "episode.mp4",
    "size": 1000,
}
CFG: Any = {"configurable": {"thread_id": "c1"}, "recursion_limit": 40}


def test_content_agent_meets_the_agent_contract(tmp_path: Path) -> None:
    agent = _agent(tmp_path)
    assert agent.name == "content"
    check_agent_graph(agent.build())


async def test_one_topic_pauses_at_the_gate_with_one_approve_draft(tmp_path: Path) -> None:
    out = await _app(_agent(tmp_path)).ainvoke(initial_ops_state(_task()), CFG)

    [intr] = out["__interrupt__"]
    assert intr.value["type"] == APPROVE_DRAFT == "approve_draft"
    assert intr.value["target"] == "manual paste: linkedin"
    preview = intr.value["preview"]
    for heading in ("## LinkedIn post", "## Clip script", "## Lesson outline"):
        assert heading in preview
    assert intr.value["eval"] is not None  # scored by the eval node, not the agent
    [result] = out["results"]
    assert result.status == "succeeded"
    assert [a.eval_scores for a in result.actions] == [None]


async def test_the_critic_loop_runs_inside_the_agent(tmp_path: Path) -> None:
    agent = _agent(tmp_path, 6, 9)  # first draft below threshold, second passes
    out = await _app(agent).ainvoke(initial_ops_state(_task()), CFG)

    assert "critic 9.0 after 1 revision" in out["results"][0].summary
    roles = [c.role for c in agent.deps.llm.calls]  # type: ignore[attr-defined]
    assert roles == ["planner", "writer", "critic", "writer", "critic"]


async def test_approve_draft_never_publishes_approval_only_marks_it_ready(
    tmp_path: Path,
) -> None:
    # ADR-0019: approving moves the action to `ready` and nothing else. No executor is
    # ever registered for approve_draft; Hassan pastes the post himself.
    assert load_policy().decide_type(APPROVE_DRAFT) == "approval"
    app = _app(_agent(tmp_path))
    out = await app.ainvoke(initial_ops_state(_task()), CFG)
    action_id = out["__interrupt__"][0].value["action_id"]

    decision = ApprovalDecision(action_id=action_id, approved=True)
    done = await app.ainvoke(Command(resume=decision.model_dump()), CFG)

    assert [a.type for a in done["ready"]] == [APPROVE_DRAFT]
    assert done["blocked"] == []
    assert done["pending_actions"] == []
    assert len(done["results"]) == 1  # approving never runs the agent again


@pytest.mark.parametrize(
    "inputs",
    [{"topic": ""}, {"topic": 3}, {"audience": None}],
)
async def test_bad_inputs_fail_the_result_with_a_reason(
    tmp_path: Path, inputs: dict[str, Any]
) -> None:
    out = await _app(_agent(tmp_path)).ainvoke(initial_ops_state(_task(**inputs)), CFG)

    [result] = out["results"]
    assert result.status == "failed"
    assert result.error is not None
    assert "topic" in result.error or "audience" in result.error
    assert out["ready"] == out["pending_actions"] == []


async def test_a_revision_task_brings_feedback_and_the_previous_preview_to_the_writer(
    tmp_path: Path,
) -> None:
    agent = _agent(tmp_path)
    first = _task()
    revision = Task(
        agent="content",
        goal=first.goal,
        inputs={**first.inputs, "previous_preview": "## LinkedIn post\n\nOld hook.", "revision": 1},
        feedback="Make the hook concrete.",
        parent_id=first.id,
    )

    await _app(agent).ainvoke(initial_ops_state(revision), CFG)

    writer_prompt = next(c for c in agent.deps.llm.calls if c.role == "writer").prompt.user  # type: ignore[attr-defined]
    assert "Old hook." in writer_prompt
    assert "Make the hook concrete." in writer_prompt


async def test_previous_preview_must_be_text(tmp_path: Path) -> None:
    out = await _app(_agent(tmp_path)).ainvoke(
        initial_ops_state(_task(previous_preview=["not", "text"])), CFG
    )
    [result] = out["results"]
    assert result.status == "failed"
    assert "previous_preview" in (result.error or "")


async def test_the_agent_logs_critic_scores_by_action_id_and_nothing_else(
    tmp_path: Path,
) -> None:
    import json

    from measured_ops.judge_log import JsonlJudgeLog

    path = tmp_path / "judge.jsonl"
    llm = FakeLLM().queue(make_outline(), make_draft(), make_critique(9))
    agent = ContentAgent(make_deps(tmp_path, llm), judge_log=JsonlJudgeLog(path))

    out = await _app(agent).ainvoke(initial_ops_state(_task()), CFG)

    [line] = [json.loads(x) for x in path.read_text().splitlines()]
    assert set(line) == {"kind", "action_id", "critic"}
    assert line["action_id"] == out["__interrupt__"][0].value["action_id"]
    assert line["critic"]["overall"] == make_critique(9).overall
    assert len(line["critic"]) == len(make_critique(9).scores) + 1
    raw = path.read_text()
    assert make_draft().title not in raw
    assert "linkedin" not in raw


async def test_a_judge_log_that_cannot_write_does_not_fail_the_run(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    # Review finding: a full disk must not throw away a paid pipeline run.
    class BrokenLog:
        def record_critic(self, action_id: str, scores: Any) -> None:
            raise OSError("disk full")

        def record_decision(self, action_id: str, eval_scores: Any, approved: bool) -> None:
            raise OSError("disk full")

    llm = FakeLLM().queue(make_outline(), make_draft(), make_critique(9))
    agent = ContentAgent(make_deps(tmp_path, llm), judge_log=BrokenLog())

    out = await _app(agent).ainvoke(initial_ops_state(_task()), CFG)

    assert out["results"][0].status == "succeeded"
    assert out["__interrupt__"]
    assert "couldn't write the judge log" in caplog.text


async def test_the_nested_pipeline_inherits_the_supervisors_tracer_and_thread(
    tmp_path: Path,
) -> None:
    # The masked tracer passed to the supervisor run must see the pipeline's runs, and
    # the finalizer keys its outputs by the supervisor's thread id (ADR-0018, ADR-0019).
    from langchain_core.callbacks import BaseCallbackHandler

    class Marker(BaseCallbackHandler):
        def __init__(self) -> None:
            self.names: list[str] = []

        def on_chain_start(self, serialized: Any, inputs: Any, **kwargs: Any) -> None:
            self.names.append(str(kwargs.get("name")))

    marker = Marker()
    agent = _agent(tmp_path)
    cfg: Any = {**CFG, "callbacks": [marker]}

    await _app(agent).ainvoke(initial_ops_state(_task()), cfg)

    assert "agent:content" in marker.names
    assert "content-pipeline" in marker.names
    assert "finalizer" in marker.names
    assert (agent.deps.settings.output_dir / "c1" / "script.md").exists()


async def test_a_judge_log_that_cannot_be_set_up_fails_before_any_model_call(
    tmp_path: Path,
) -> None:
    # Review 2: with log errors swallowed at write time, a misconfigured Postgres log would
    # otherwise lose every critic line silently. Setup runs once, first, and raises.
    from measured_ops import Task, run_agent

    class BrokenLog:
        def setup(self) -> None:
            raise ConnectionError("database is not there")

        def record_critic(self, action_id: str, scores: Any) -> None:
            raise AssertionError("unreachable")

        def record_decision(self, action_id: str, eval_scores: Any, approved: bool) -> None:
            raise AssertionError("unreachable")

    llm = FakeLLM()
    agent = ContentAgent(make_deps(tmp_path, llm), judge_log=BrokenLog())
    task = Task(agent="content", goal="Draft.", inputs={"topic": "T", "audience": "A"})

    with pytest.raises(ConnectionError, match="not there"):
        await run_agent(agent, agent.build(), task)
    assert llm.calls == []


# ── publish_post (ADR-0025) ───────────────────────────────────────────────────


def _posting_agent(tmp_path: Path, **draft: Any) -> ContentAgent:
    llm = FakeLLM().queue(make_outline(), make_draft(**draft), make_critique(9))
    return ContentAgent(make_deps(tmp_path, llm), channels={"linkedin_page": "manual"})


async def test_with_a_channel_it_proposes_one_plain_text_post(tmp_path: Path) -> None:
    out = await _app(_posting_agent(tmp_path)).ainvoke(
        initial_ops_state(_task(channel="linkedin_page")), CFG
    )

    [result] = out["results"]
    [action] = result.actions
    assert (action.type, action.target) == ("publish_post", "post:linkedin_page")
    params = PUBLISH_POST.check(action)
    assert (params.connector, params.language, params.kind) == ("manual", "en", "post")
    assert params.text == (
        "Your agent crashed at step nine. With a checkpointer, you lose one step.\n\n"
        "Long runs fail midway.\n\n"
        "State is saved after each step.\n\n"
        "Call it again with the same thread id.\n\n"
        "Add a SQLite checkpointer to one graph today."
    )
    assert params.first_comment is not None
    assert params.first_comment.startswith("Sources:\nhttps://")
    assert out["__interrupt__"][0].value["preview"] == action.preview  # it waits for approval


async def test_without_a_channel_nothing_changes(tmp_path: Path) -> None:
    out = await _app(_posting_agent(tmp_path)).ainvoke(initial_ops_state(_task()), CFG)
    assert out["__interrupt__"][0].value["type"] == APPROVE_DRAFT


@pytest.mark.parametrize(
    ("inputs", "reason"),
    [
        ({"channel": "elsewhere"}, "not a configured channel"),
        ({"channel": 3}, "must be a string"),
        ({"channel": "linkedin_page", "language": "de"}, "not valid"),
        ({"channel": "linkedin_page", "kind": "episode"}, "episode number"),
        ({"channel": "linkedin_page", "video": {"path": "x"}}, "not valid"),
        ({"video": VIDEO}, "needs a channel"),
        ({"text": "Mine."}, "needs a channel"),
        ({"channel": "linkedin_page", "text": " "}, "can't be a post"),
    ],
)
async def test_bad_post_inputs_fail_before_any_model_call(
    tmp_path: Path, inputs: dict[str, Any], reason: str
) -> None:
    agent = _posting_agent(tmp_path)
    out = await _app(agent).ainvoke(initial_ops_state(_task(**inputs)), CFG)
    [result] = out["results"]
    assert result.status == "failed"
    assert reason in (result.error or "")
    assert agent.deps.llm.calls == []  # type: ignore[attr-defined]


async def test_his_own_words_go_out_as_written_and_no_model_runs(tmp_path: Path) -> None:
    agent = _posting_agent(tmp_path)
    text = "First line.\n\nSecond line, exactly as I wrote it."
    at = "2027-01-05T09:00:00-05:00"
    inputs = {"channel": "linkedin_page", "text": text, "video": VIDEO, "post_at": at}
    task = Task(agent="content", goal="Post it.", inputs=inputs)
    out = await _app(agent).ainvoke(initial_ops_state(task), CFG)
    params = PUBLISH_POST.check(out["results"][0].actions[0])
    assert (params.text, params.first_comment, params.post_at) == (text, None, at)
    assert params.video is not None
    assert params.video.name == "episode.mp4"
    assert out["__interrupt__"]  # it still waits for his yes
    assert agent.deps.llm.calls == []  # type: ignore[attr-defined]

    asked = task.model_copy(update={"feedback": "shorter"})
    again = await _app(agent).ainvoke(
        initial_ops_state(asked), {"configurable": {"thread_id": "2"}}
    )
    assert "no agent rewrites it" in (again["results"][0].error or "")


async def test_a_written_post_carries_its_video(tmp_path: Path) -> None:
    out = await _app(_posting_agent(tmp_path)).ainvoke(
        initial_ops_state(_task(channel="linkedin_page", video=VIDEO)), CFG
    )
    params = PUBLISH_POST.check(out["results"][0].actions[0])
    assert params.video is not None


async def test_a_french_post_is_asked_for_in_french(tmp_path: Path) -> None:
    agent = _posting_agent(tmp_path)
    task = _task(channel="linkedin_page", language="fr", kind="episode", episode=2)
    out = await _app(agent).ainvoke(initial_ops_state(task), CFG)
    params = PUBLISH_POST.check(out["results"][0].actions[0])
    assert (params.language, params.episode) == ("fr", 2)
    writer = next(c for c in agent.deps.llm.calls if c.role == "writer")  # type: ignore[attr-defined]
    assert "write every part in French" in writer.prompt.user
