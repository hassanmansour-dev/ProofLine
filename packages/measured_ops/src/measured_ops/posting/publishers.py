"""The connector port, and the manual connector that publishes nothing (ADR-0025)."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol


@dataclass(frozen=True)
class PublishedRef:
    """A post on the service. `id` None: nothing was published (the manual connector)."""

    id: str | None
    url: str | None = None
    note: str = ""  # one plain sentence for the outcome, e.g. a first comment left to do


@dataclass(frozen=True)
class PostMetric:
    type: str
    name: str
    value: float
    unit: str | None = None


@dataclass(frozen=True)
class PostMetrics:
    metrics: tuple[PostMetric, ...]
    updated_at: str | None  # None until the service has read them once


class Publisher(Protocol):
    async def find(self, key: str, channel: str, text: str) -> PublishedRef | None:
        """The post with this exact text on this channel, or None if the service has none.
        Raises when it can't tell: "I couldn't look" is never None."""
        ...

    async def publish(
        self,
        key: str,
        channel: str,
        text: str,
        first_comment: str | None,
        video_url: str | None = None,
        title: str | None = None,
    ) -> PublishedRef:
        """Publish once. `PublishRejectedError` and `PublishNotSentError` promise that
        nothing went out; any other error means it might have."""
        ...


class MetricsReader(Protocol):
    async def read_metrics(self, ref: PublishedRef) -> PostMetrics | None:
        """The post's numbers, or None when there are none yet."""
        ...


class ManualPublisher:
    """Nothing is sent. The approved text waits in the Ops tab for a human to post it."""

    async def find(self, key: str, channel: str, text: str) -> PublishedRef | None:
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
        also = " Add the first comment too." if first_comment else ""
        return PublishedRef(
            id=None,
            note=f"Nothing was sent. Copy the text from the Ops tab and post it on {channel}, "
            f"then mark it as posted.{also}",
        )
