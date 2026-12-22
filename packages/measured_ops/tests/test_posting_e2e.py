"""Posting end to end (ADR-0025): propose, pause, approve in another process, publish once.

The first half runs in posting_e2e_child.py, so the resume can only come from the
checkpoint. On SQLite and Postgres. The posting service is a fake: nothing is published.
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
from posting_e2e_child import supervisor
from posting_fakes import COMMENT, TEXT, FakeLinks, FakeService, post

from measured_ops import ApprovalDecision
from measured_ops.checkpoint import open_checkpointer
from measured_ops.posting import LinkResult, PostHeldError, PublishUncertainError
from measured_ops.tools.errors import ToolUnavailableError

pytestmark = pytest.mark.anyio
CHILD = Path(__file__).with_name("posting_e2e_child.py")
POST = post(connector="buffer", first_comment=COMMENT)


@pytest.fixture(autouse=True)
def _strict(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LANGGRAPH_STRICT_MSGPACK", "true")


def _cfg(thread_id: str) -> Any:
    return {"configurable": {"thread_id": thread_id}, "recursion_limit": 40}


def _pause(url: str, thread_id: str, params: Any = POST) -> dict[str, Any]:
    proc = subprocess.run(
        [sys.executable, str(CHILD), url, thread_id, params.model_dump_json()],
        capture_output=True,
        text=True,
        timeout=180,
        check=False,
        env={**os.environ},
    )
    assert proc.returncode == 0, proc.stderr[-3000:]
    out: dict[str, Any] = json.loads(proc.stdout.strip().splitlines()[-1])
    return out


async def _go(
    url: str,
    thread_id: str,
    command: Any,
    service: FakeService,
    links: FakeLinks | None = None,
) -> dict[str, Any]:
    async with open_checkpointer(url) as saver:
        app = supervisor(service, links or FakeLinks()).compile(checkpointer=saver)
        done: dict[str, Any] = await app.ainvoke(command, _cfg(thread_id))
    return done


def _decide(paused: dict[str, Any], approved: bool = True) -> Any:
    decision = ApprovalDecision(action_id=paused["action_id"], approved=approved)
    return Command(resume=decision.model_dump())


async def test_propose_pause_approve_in_another_process_publishes_once(
    checkpointer_url: str,
) -> None:
    thread_id, service = f"post-{uuid4().hex}", FakeService()
    paused = _pause(checkpointer_url, thread_id)
    assert (paused["type"], paused["target"]) == ("publish_post", "post:linkedin_personal")
    assert TEXT in paused["preview"]
    assert COMMENT in paused["preview"]

    done = await _go(checkpointer_url, thread_id, _decide(paused), service)

    [outcome] = done["executed"]
    assert (outcome.status, outcome.ref) == ("applied", "post-0")
    assert service.posts == [("linkedin_personal", TEXT, COMMENT)]
    assert outcome.detail == "Published on linkedin_personal. https://example.com/post"

    # the same post, proposed and approved again, is not published again
    again = f"post-{uuid4().hex}"
    paused = _pause(checkpointer_url, again)
    done = await _go(checkpointer_url, again, _decide(paused), service)
    assert [o.status for o in done["executed"]] == ["already_applied"]
    assert len(service.posts) == 1


async def test_a_rejected_post_is_never_published(checkpointer_url: str) -> None:
    thread_id, service = f"post-{uuid4().hex}", FakeService()
    paused = _pause(checkpointer_url, thread_id)
    done = await _go(checkpointer_url, thread_id, _decide(paused, approved=False), service)
    assert done["executed"] == []
    assert service.calls == []


async def test_a_hold_after_the_approval_refuses_then_a_retry_publishes_once_fixed(
    checkpointer_url: str,
) -> None:
    thread_id, service, links = f"post-{uuid4().hex}", FakeService(), FakeLinks()
    paused = _pause(checkpointer_url, thread_id)
    links.default = LinkResult("bad", "it answers with an error (404)")

    with pytest.raises(PostHeldError, match="held by: link"):
        await _go(checkpointer_url, thread_id, _decide(paused), service, links)
    assert service.calls == []

    # the approval is saved: once the link works, a plain retry publishes
    done = await _go(checkpointer_url, thread_id, None, service)
    assert [o.status for o in done["executed"]] == ["applied"]
    assert len(service.posts) == 1


async def test_a_crash_after_publishing_then_a_retry_posts_once(checkpointer_url: str) -> None:
    thread_id, service = f"post-{uuid4().hex}", FakeService()
    paused = _pause(checkpointer_url, thread_id)
    service.fail_after = RuntimeError("the process died before the answer was saved")
    with pytest.raises(RuntimeError, match="process died"):
        await _go(checkpointer_url, thread_id, _decide(paused), service)

    done = await _go(checkpointer_url, thread_id, None, service)

    assert [o.status for o in done["executed"]] == ["already_applied"]
    assert len(service.posts) == 1


async def test_a_lost_answer_is_looked_up_by_the_automatic_retry(checkpointer_url: str) -> None:
    thread_id, service = f"post-{uuid4().hex}", FakeService()
    paused = _pause(checkpointer_url, thread_id)
    service.fail_after = ToolUnavailableError("no answer")
    done = await _go(checkpointer_url, thread_id, _decide(paused), service)
    assert [o.status for o in done["executed"]] == ["already_applied"]
    assert service.calls == ["find", "publish", "find"]
    assert len(service.posts) == 1


async def test_a_lost_post_that_cant_be_found_stops_instead_of_posting_twice(
    checkpointer_url: str,
) -> None:
    thread_id, service = f"post-{uuid4().hex}", FakeService()
    paused = _pause(checkpointer_url, thread_id)
    service.fail_after, service.listed = ToolUnavailableError("no answer"), False
    with pytest.raises(PublishUncertainError):
        await _go(checkpointer_url, thread_id, _decide(paused), service)
    with pytest.raises(PublishUncertainError):
        await _go(checkpointer_url, thread_id, None, service)
    assert service.calls.count("publish") == 1


async def test_a_manual_channel_sends_nothing(checkpointer_url: str) -> None:
    thread_id, service = f"post-{uuid4().hex}", FakeService()
    paused = _pause(checkpointer_url, thread_id, post(channel="linkedin_page"))
    done = await _go(checkpointer_url, thread_id, _decide(paused), service)
    [outcome] = done["executed"]
    assert outcome.status == "manual"
    assert "Ops tab" in outcome.detail
    assert service.calls == []
