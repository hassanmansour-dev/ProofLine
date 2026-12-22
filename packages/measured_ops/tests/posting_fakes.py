"""Test-only posting fakes (ADR-0025): links that always answer, a posting service that keeps
its posts in memory, a stub agent that proposes one post. Every fact here is made up."""

from __future__ import annotations

from typing import Any, TypedDict

from langgraph.graph import END, START, StateGraph

from measured_ops import AgentGraph, AgentInput, AgentOutput, AgentResult, Task
from measured_ops.posting import LinkResult, PostingFacts, PublishedRef, load_posting_facts
from measured_ops.tools.specs import PUBLISH_POST, PublishParams

TEXT = "A gate stops the run.\n\nYou read it, then you decide."
VIDEO = {
    "path": "00000000-0000-4000-8000-000000000001.mp4",
    "name": "episode.mp4",
    "size": 1000,
}
COMMENT = "Sources:\nhttps://example.com/page"


def post(**overrides: Any) -> PublishParams:
    fields: dict[str, Any] = {"channel": "linkedin_personal", "connector": "manual", "text": TEXT}
    return PublishParams.model_validate({**fields, **overrides})


def facts(**overrides: Any) -> PostingFacts:
    """The demo config, with some sections replaced."""
    demo = load_posting_facts().model_dump()
    return PostingFacts.model_validate({**demo, **overrides})


def buffer_facts() -> PostingFacts:
    """The demo config with its first channel on Buffer."""
    channels = load_posting_facts().model_dump()["channels"]
    channels["linkedin_personal"].update(connector="buffer", channel_id_env="DEMO_CHANNEL_ID")
    return facts(channels=channels, buffer={"enabled": True})


class FakeLinks:
    def __init__(self) -> None:
        self.results: dict[str, LinkResult] = {}
        self.default = LinkResult("ok")
        self.checked: list[str] = []

    async def check(self, url: str) -> LinkResult:
        self.checked.append(url)
        return self.results.get(url, self.default)


class FakeService:
    """A `Publisher` over a list. `fail_after`: publish, then raise it once (the answer was
    lost). `fail_before`: raise it once without publishing. `listed=False`: posts exist but
    `find` can't see them yet."""

    def __init__(self) -> None:
        self.posts: list[tuple[str, str, str | None]] = []
        self.calls: list[str] = []
        self.videos: list[str | None] = []
        self.fail_after: BaseException | None = None
        self.fail_before: BaseException | None = None
        self.fail_find: BaseException | None = None
        self.listed = True

    async def find(self, key: str, channel: str, text: str) -> PublishedRef | None:
        self.calls.append("find")
        if self.fail_find:
            raise self.fail_find
        for i, (where, what, _) in enumerate(self.posts):
            if self.listed and (where, what) == (channel, text):
                return PublishedRef(f"post-{i}")
        return None

    async def publish(
        self,
        key: str,
        channel: str,
        text: str,
        first_comment: str | None,
        video_url: str | None = None,
        title: str | None = None,
    ) -> PublishedRef:
        self.calls.append("publish")
        self.videos.append(video_url)
        if self.fail_before:
            error, self.fail_before = self.fail_before, None
            raise error
        self.posts.append((channel, text, first_comment))
        if self.fail_after:
            error, self.fail_after = self.fail_after, None
            raise error
        return PublishedRef(f"post-{len(self.posts) - 1}", "https://example.com/post")


class _State(TypedDict, total=False):
    task: Task
    result: AgentResult


class PostStubAgent:
    """Proposes one `publish_post` with the params in the task."""

    name = "poster"

    def build(self) -> AgentGraph:
        async def propose(state: _State) -> dict[str, Any]:
            task = state["task"]
            action = PUBLISH_POST.propose(
                task.id, PUBLISH_POST.parse(task.inputs["post"]), risk_level="high"
            )
            result = AgentResult(
                task_id=task.id,
                agent="poster",
                status="succeeded",
                summary="One post.",
                actions=(action,),
            )
            return {"result": result}

        builder = StateGraph(_State, input_schema=AgentInput, output_schema=AgentOutput)
        builder.add_node("propose", propose)
        builder.add_edge(START, "propose")
        builder.add_edge("propose", END)
        return builder.compile()
