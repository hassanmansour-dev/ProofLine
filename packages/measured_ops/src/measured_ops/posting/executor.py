"""`publish_post`'s executor (ADR-0025): check again, look, then publish at most once.

0. A post with a time isn't sent before it, whoever asks (the bridge is what waits).
1. A post whose success is on record is "already_applied"; nothing else runs.
2. The checks run again: the config, or a link, may have changed since the approval.
   Any "hold" raises `PostHeldError` and nothing is sent.
3. A manual channel sends nothing: the outcome is "manual", a human posts it.
4. Look before writing: a post with this text on this channel is "already_applied".
5. An open attempt that step 4 couldn't find may still be out there: `PublishUncertainError`,
   and nothing is sent until a human has looked (`python -m measured_ops.posting forget`).
6. A post with a video: its link must serve that exact file now, else nothing is sent.
7. Record the attempt, then publish. Only an error that promises nothing went out removes
   the record; after any other the next try starts at step 4.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any

from measured_ops.posting.attempts import PublishAttempts, attempts_from_env
from measured_ops.posting.buffer import buffer_from_env
from measured_ops.posting.checks import check_post, held
from measured_ops.posting.errors import (
    PostHeldError,
    PublishNotSentError,
    PublishRejectedError,
    PublishUncertainError,
)
from measured_ops.posting.facts import PostingFacts
from measured_ops.posting.links import HttpLinkChecker, LinkChecker
from measured_ops.posting.media import NoVideoLinks, VideoLinks, video_links_from_env
from measured_ops.posting.publishers import ManualPublisher, PublishedRef, Publisher
from measured_ops.tools.errors import ScopeError, ToolConfigError
from measured_ops.tools.executors import Execution
from measured_ops.tools.specs import PUBLISH_POST, ActionSpec, PublishParams

log = logging.getLogger("measured_ops.posting")


class PublishExecutor:
    spec: ActionSpec[Any] = PUBLISH_POST

    def __init__(
        self,
        facts: PostingFacts,
        links: LinkChecker,
        publishers: Mapping[str, Publisher],
        attempts: PublishAttempts,
        videos: VideoLinks | None = None,
    ) -> None:
        self.facts = facts
        self.links = links
        self.publishers = dict(publishers)
        self.attempts = attempts
        self.videos: VideoLinks = videos or NoVideoLinks()

    async def run(self, params: Any) -> Execution:
        p: PublishParams = params
        if p.due is not None and p.due > datetime.now(UTC):
            raise PublishNotSentError("its time hasn't come, nothing was sent")
        connector = self.facts.channel(p.channel).connector
        if connector != p.connector:
            raise ScopeError(f"channel {p.channel!r} uses connector {connector}, not {p.connector}")
        publisher = self.publishers.get(connector)
        if publisher is None:
            raise ToolConfigError(f"no {connector} connector is set up for {p.channel}")
        key = PUBLISH_POST.key(p)
        sends = connector != "manual"
        prior = await asyncio.to_thread(self.attempts.get, key) if sends else None
        if prior is not None and prior.finished:
            return _already(p.channel, PublishedRef(prior.ref))

        holds = held(await check_post(p, self.facts, self.links))
        if holds:
            raise PostHeldError(f"not published on {p.channel}, held by: {', '.join(holds)}")
        if not sends:
            ref = await publisher.publish(key, p.channel, p.text, p.first_comment)
            return Execution("manual", ref.note)

        found = await publisher.find(key, p.channel, p.text)
        if found is not None:
            await self._finish(key, found)
            return _already(p.channel, found)
        # Before the attempt is recorded: a video that can't be fetched has sent nothing.
        video_url = await self.videos.link(p.video) if p.video and prior is None else None
        if prior is not None or not await asyncio.to_thread(self.attempts.start, key):
            raise PublishUncertainError(
                f"an earlier try on {p.channel} may have gone out and it can't be found there. "
                "Nothing was sent again. Look at the channel: if the post is missing, run "
                f"`python -m measured_ops.posting forget {key}`, then retry"
            )
        try:
            ref = await publisher.publish(
                key, p.channel, p.text, p.first_comment, video_url, p.title
            )
        except (PublishRejectedError, PublishNotSentError):
            await asyncio.to_thread(self.attempts.clear, key)
            raise
        await self._finish(key, ref)
        return Execution("applied", _detail(f"Published on {p.channel}.", ref), ref.id)

    async def _finish(self, key: str, ref: PublishedRef) -> None:
        if ref.id is None:
            return
        try:
            await asyncio.to_thread(self.attempts.finish, key, ref.id)
        except Exception:
            # The post is out and the outcome is about to be saved. The open attempt stays,
            # so losing this line can stop a later retry but never send a second post.
            log.exception("posting: couldn't record a published post")


def _detail(text: str, ref: PublishedRef) -> str:
    return " ".join(x for x in (text, ref.note, ref.url or "") if x)


def _already(channel: str, ref: PublishedRef) -> Execution:
    return Execution("already_applied", _detail(f"Already published on {channel}.", ref), ref.id)


def build_publish_executor(
    facts: PostingFacts,
    *,
    env: Mapping[str, str] | None = None,
    links: LinkChecker | None = None,
    attempts: PublishAttempts | None = None,
    publishers: Mapping[str, Publisher] | None = None,
    videos: VideoLinks | None = None,
) -> PublishExecutor:
    """The executor for a posting config. Buffer is set up, and its environment variables are
    read, only if a channel uses it. The keyword arguments replace parts in tests."""
    if publishers is None:
        publishers = {"manual": ManualPublisher()}
        if "buffer" in facts.connectors().values():
            publishers = {**publishers, "buffer": buffer_from_env(facts, env)}
    return PublishExecutor(
        facts,
        links or HttpLinkChecker(),
        publishers,
        attempts or attempts_from_env(env),
        videos or video_links_from_env(env),
    )
