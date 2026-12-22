"""Sources someone names for a piece (ADR-0031): first, or only. No network: the reader and
the search are fakes."""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

import pytest

from measured_ops import Task, initial_ops_state
from proofline.agent import ContentAgent
from proofline.nodes import researcher
from proofline.research.named import PASTED_URL, SourcesUnreadableError, check_links
from proofline.schemas import ExtractedFindings, Finding
from proofline.search import SearchResult
from tests.fakes import (
    FakeLLM,
    FakeSearch,
    base_state,
    make_critique,
    make_deps,
    make_draft,
    make_outline,
    make_result,
    run_node,
)
from tests.test_agent import CFG, _app

pytestmark = pytest.mark.anyio

A, B = "https://example.com/a", "https://example.org/b?x=1"


@dataclass
class FakeReader:
    pages: dict[str, str]
    asked: list[list[str]] = field(default_factory=list)

    async def read(self, urls: list[str]) -> list[SearchResult]:
        self.asked.append(urls)
        return [
            SearchResult(url=u, title=f"Page {u}", content=self.pages[u])
            for u in urls
            if u in self.pages
        ]


def found(*ids: str) -> ExtractedFindings:
    return ExtractedFindings(
        findings=[Finding(claim=f"From {i}.", source_ids=[i], confidence="high") for i in ids],
        gaps=[],
    )


async def notes(
    tmp_path: Path,
    reader: FakeReader | None,
    search: FakeSearch | None,
    most: int = 8,
    **given: Any,
) -> Any:
    llm = FakeLLM().queue(found("S1"))
    deps = replace(make_deps(tmp_path, llm, search, max_sources=most), reader=reader)
    state = base_state(deps.settings, outline=make_outline(), **given)
    update = await run_node("researcher", researcher, state, deps)
    return update["research_notes"], llm


async def test_only_these_reads_nothing_else(tmp_path: Path) -> None:
    search = FakeSearch(default=[make_result(1)])
    reader = FakeReader({A: "a" * 50_000})
    got, llm = await notes(
        tmp_path, reader, search, sources=[A], source_text=" His own notes. ", sources_only=True
    )
    assert search.queries == []
    assert [(s.id, s.url) for s in got.sources] == [("S1", A), ("S2", PASTED_URL)]
    assert len(got.sources[0].content) == 12_000  # three times a search result's room
    assert got.sources[1].content == "His own notes."
    [call] = llm.calls
    assert "His own notes." in call.prompt.user
    assert "<source" in call.prompt.user


async def test_these_first_keeps_them_first_and_the_search_fills_the_rest(tmp_path: Path) -> None:
    search = FakeSearch(default=[make_result(1, url=A + "/"), make_result(2), make_result(3)])
    got, _ = await notes(tmp_path, FakeReader({A: "named"}), search, most=2, sources=[A])
    assert search.queries  # it did search
    assert [(s.id, s.url) for s in got.sources] == [("S1", A), ("S2", "https://example.com/doc2")]
    assert got.sources[0].content == "named"  # the named page, not the search's copy of it


async def test_a_link_that_cannot_be_read_stops_only_these_and_is_a_gap_otherwise(
    tmp_path: Path,
) -> None:
    reader = FakeReader({A: "named"})
    with pytest.raises(SourcesUnreadableError, match=r"example\.org/b"):
        await notes(tmp_path, reader, None, sources=[A, B], sources_only=True)
    search = FakeSearch(default=[make_result(2)])
    got, _ = await notes(tmp_path, reader, search, sources=[A, B])
    assert [s.url for s in got.sources] == [A, "https://example.com/doc2"]
    assert got.gaps[-1] == f"A named source couldn't be read: {B}"
    with pytest.raises(SourcesUnreadableError, match="can't open links"):
        await notes(tmp_path, None, search, sources=[A])


async def test_without_a_search_these_first_works_from_them_alone(tmp_path: Path) -> None:
    got, llm = await notes(tmp_path, None, None, source_text="Only this text.")
    assert [s.url for s in got.sources] == [PASTED_URL]
    assert len(llm.calls) == 1


@pytest.mark.parametrize(
    "links",
    [
        "https://example.com",
        [3],
        ["http://example.com/a"],
        ["https://localhost/a"],
        ["https://user:pw@example.com/a"],
        ["https://example.com/a b"],
        [f"https://example.com/{n}" for n in range(6)],
        ["https://example.com/" + "a" * 500],
    ],
)
def test_a_source_must_be_a_plain_https_link(links: Any) -> None:
    with pytest.raises(ValueError, match="source"):
        check_links(links)


def test_links_are_trimmed_and_named_once() -> None:
    assert check_links([f" {A} ", A, "", B]) == [A, B]
    assert check_links(None) == []


def _agent(tmp_path: Path, reader: FakeReader | None) -> tuple[ContentAgent, FakeLLM]:
    llm = FakeLLM().queue(make_outline(), found("S1"), make_draft(), make_critique(9))
    return ContentAgent(replace(make_deps(tmp_path, llm), reader=reader)), llm


def _task(**inputs: Any) -> Task:
    base = {"topic": "Why every AI loop needs an exit", "audience": "developers new to AI"}
    return Task(agent="content", goal="Draft a post.", inputs={**base, **inputs})


async def test_the_agent_works_from_the_sources_a_task_names(tmp_path: Path) -> None:
    agent, llm = _agent(tmp_path, FakeReader({A: "The named page."}))
    out = await _app(agent).ainvoke(initial_ops_state(_task(sources=[A], sources_only=True)), CFG)
    assert [r.status for r in out["results"]] == ["succeeded"]
    assert len(out["pending_actions"]) == 1
    assert "The named page." in llm.calls_for("researcher")[0].prompt.user


@pytest.mark.parametrize(
    ("inputs", "says"),
    [
        ({"sources": ["ftp://example.com/a"]}, "https link"),
        ({"source_text": "x" * 20_001}, "too long"),
        ({"sources_only": "yes"}, "true or false"),
        ({"sources": [B], "sources_only": True}, "couldn't be read"),
    ],
)
async def test_sources_that_cannot_be_used_fail_the_task_and_say_why(
    tmp_path: Path, inputs: dict[str, Any], says: str
) -> None:
    agent, llm = _agent(tmp_path, FakeReader({}))
    out = await _app(agent).ainvoke(initial_ops_state(_task(**inputs)), CFG)
    [result] = out["results"]
    assert result.status == "failed"
    assert says in (result.error or "")
    assert llm.calls_for("writer") == []
