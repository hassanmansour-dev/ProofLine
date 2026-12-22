"""A video on a post (ADR-0027): what he sees, the link, and what Buffer is sent."""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

import httpx
import psycopg
import pytest
from ops_db import OpsDb, ops_database
from posting_fakes import TEXT, VIDEO, FakeLinks, FakeService, buffer_facts, facts, post
from pydantic import ValidationError

from measured_ops.posting import PublishExecutor, PublishNotSentError
from measured_ops.posting.attempts import FileAttempts
from measured_ops.posting.buffer import buffer_from_env
from measured_ops.posting.checks import check_statistic, check_video
from measured_ops.posting.media import NoVideoLinks, PgVideoLinks, video_links_from_env
from measured_ops.tools.errors import ToolConfigError
from measured_ops.tools.specs import PUBLISH_POST, PostVideo

pytestmark = pytest.mark.anyio
SENT = post(connector="buffer", video=VIDEO)
LINK = "https://storage.example.com/sign/demo?token=not-a-real-one"


class Links:
    def __init__(self, error: Exception | None = None) -> None:
        self.error = error

    async def link(self, video: PostVideo) -> str:
        if self.error:
            raise self.error
        return LINK


def _executor(tmp_path: Path, service: FakeService, links: Any) -> PublishExecutor:
    attempts = FileAttempts(tmp_path / "attempts")
    return PublishExecutor(buffer_facts(), FakeLinks(), {"buffer": service}, attempts, links)


def test_the_preview_names_the_video() -> None:
    assert "- Video: episode.mp4 (0.0 MB)" in PUBLISH_POST.preview(SENT)
    assert "Video" not in PUBLISH_POST.preview(post())


@pytest.mark.parametrize("path", ["../other.mp4", "https://example.com/a.mp4", "a.mp4", ""])
def test_a_video_is_only_ever_an_uploaded_one(path: str) -> None:
    with pytest.raises(ValidationError):
        post(video={**VIDEO, "path": path})


async def test_the_video_goes_out_with_the_post(tmp_path: Path) -> None:
    service = FakeService()
    assert (await _executor(tmp_path, service, Links()).run(SENT)).status == "applied"
    assert service.videos == [LINK]


async def test_without_its_video_nothing_is_sent_and_a_retry_can(tmp_path: Path) -> None:
    service = FakeService()
    with pytest.raises(PublishNotSentError):
        await _executor(tmp_path, service, Links(PublishNotSentError("gone"))).run(SENT)
    assert service.posts == []
    assert (await _executor(tmp_path, service, Links()).run(SENT)).status == "applied"


async def test_buffer_gets_the_link_as_the_one_asset() -> None:
    seen: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(json.loads(request.content)["variables"]["input"])
        done = {"__typename": "PostActionSuccess", "post": {"id": "b1"}}
        return httpx.Response(200, json={"data": {"createPost": done}})

    env = {"BUFFER_API_KEY": "k", "BUFFER_ORGANIZATION_ID": "o", "DEMO_CHANNEL_ID": "c"}
    channels = buffer_facts().model_dump()["channels"]
    config = facts(channels=channels, buffer={"enabled": True, "first_comments": False})
    buffer = buffer_from_env(config, env, transport=httpx.MockTransport(handler))
    ref = await buffer.publish("k", "linkedin_personal", TEXT, "Sources", LINK)
    assert seen[0]["assets"] == [{"video": {"url": LINK}}]
    # a plan without first comments: not sent, and he is told
    assert "metadata" not in seen[0]
    assert "by hand" in ref.note
    assert "token" not in ref.note


@pytest.mark.parametrize(
    ("alias", "metadata"),
    [
        ("tiktok", None),
        ("reels", {"instagram": {"type": "reel", "shouldShareToFeed": True}}),
        (
            "youtube",
            {
                "youtube": {
                    "title": "A gate",
                    "categoryId": "27",
                    "privacy": "public",
                    "madeForKids": False,
                }
            },
        ),
    ],
)
async def test_each_platform_gets_what_it_asks_for(alias: str, metadata: Any) -> None:
    seen: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(json.loads(request.content)["variables"]["input"])
        done = {"__typename": "PostActionSuccess", "post": {"id": "b1"}}
        return httpx.Response(200, json={"data": {"createPost": done}})

    env = {"BUFFER_API_KEY": "k", "BUFFER_ORGANIZATION_ID": "o", "DEMO_CHANNEL_ID": "c"}
    channels = facts().model_dump()["channels"]
    channels[alias].update(connector="buffer", channel_id_env="DEMO_CHANNEL_ID")
    config = facts(channels=channels, buffer={"enabled": True})
    buffer = buffer_from_env(config, env, transport=httpx.MockTransport(handler))
    await buffer.publish("k", alias, TEXT, None, LINK, "A gate")
    assert seen[0].get("metadata") == metadata
    assert seen[0]["assets"] == [{"video": {"url": LINK}}]


@pytest.mark.parametrize(
    ("change", "level"),
    [
        ({"channel": "tiktok"}, "hold"),
        ({"channel": "tiktok", "video": VIDEO}, "warn"),
        ({"channel": "youtube", "video": VIDEO}, "hold"),
        ({"channel": "youtube", "video": VIDEO, "title": "A gate"}, "warn"),
        ({"channel": "youtube", "video": VIDEO, "title": "A gate", "text": "a > b"}, "hold"),
    ],
)
def test_a_video_channel_needs_a_video_and_youtube_a_title(change: Any, level: str) -> None:
    assert check_video(post(**change), facts()).level == level


def test_the_title_is_read_and_checked_like_the_text() -> None:
    p = post(channel="youtube", video=VIDEO, title="Why 48% of teams fail")
    assert "- Title: Why 48% of teams fail" in PUBLISH_POST.preview(p)
    assert check_statistic(p, facts()).level == "hold"
    with pytest.raises(ValidationError):
        post(title="a <b>")


async def test_only_the_worker_can_reach_a_video() -> None:
    assert isinstance(video_links_from_env({}), NoVideoLinks)
    with pytest.raises(ToolConfigError):
        await NoVideoLinks().link(PostVideo.model_validate(VIDEO))


def _stored(status: int, **headers: str) -> httpx.MockTransport:
    names = {k.replace("_", "-"): v for k, v in headers.items()}
    return httpx.MockTransport(lambda _: httpx.Response(status, headers=names))


@pytest.mark.parametrize(
    ("transport", "problem"),
    [
        (_stored(206, content_type="video/mp4", content_range="bytes 0-0/1000"), None),
        (_stored(200, content_type="video/mp4", content_length="1000"), None),
        (_stored(206, content_type="video/mp4", content_range="bytes 0-0/999"), "size"),
        (_stored(206, content_type="text/html", content_range="bytes 0-0/1000"), "MP4"),
        (_stored(400), "HTTP 400"),
    ],
)
async def test_the_link_is_opened_before_anything_is_sent(
    transport: httpx.MockTransport, problem: str | None
) -> None:
    links = PgVideoLinks("postgresql://unused", transport=transport)
    if problem is None:
        await links._opens(LINK, 1000)
        return
    with pytest.raises(PublishNotSentError, match=problem) as error:
        await links._opens(LINK, 1000)
    assert "token" not in str(error.value)


# ── the table, with the worker's real rights ────────────────────────────────────────────


@pytest.fixture
def db() -> Any:
    url = os.environ.get("MEASURED_OPS_TEST_DATABASE_URL")
    if not url:
        if os.environ.get("CI"):
            pytest.fail("the Postgres case can't be skipped in CI")
        pytest.skip("set MEASURED_OPS_TEST_DATABASE_URL to run the Postgres case")
    with ops_database(url) as opened:
        yield opened


def _add(db: OpsDb, seconds: int) -> None:
    db.rpc("ops_add_media(%s, %s, %s, %s, %s)", VIDEO["path"], "a.mp4", 1000, LINK, seconds)


async def test_the_worker_reads_a_live_link_and_can_change_nothing(db: OpsDb) -> None:
    video = PostVideo.model_validate(VIDEO)
    ok = _stored(206, content_type="video/mp4", content_range="bytes 0-0/1000")
    links = PgVideoLinks(db.worker_url, transport=ok)
    with pytest.raises(PublishNotSentError, match="expired or isn't there"):
        await links.link(video)
    _add(db, 0)
    with pytest.raises(PublishNotSentError, match="expired"):
        await links.link(video)
    _add(db, 600)
    assert await links.link(video) == LINK
    with (
        psycopg.connect(db.worker_url, autocommit=True) as conn,
        pytest.raises(psycopg.errors.InsufficientPrivilege),
    ):
        conn.execute("update ops.media set link = 'https://example.com/other'")
