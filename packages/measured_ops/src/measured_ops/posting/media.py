"""Where a post's video can be fetched (ADR-0027).

The file sits in private storage. The page that queued the job wrote a signed, expiring link
to it in `ops.media`, which this side can read and not write; the worker holds no storage key.
Before anything is sent the link is opened: the file has to be there, a video, and exactly as
long as the one he approved. Errors never show the link: whoever has it can fetch the file.
"""

from __future__ import annotations

import asyncio
import os
import re
from collections.abc import Mapping
from typing import Protocol

import httpx

from measured_ops.pg_logs import _connect
from measured_ops.posting.errors import PublishNotSentError
from measured_ops.tools.errors import ToolConfigError
from measured_ops.tools.specs import PostVideo


class VideoLinks(Protocol):
    async def link(self, video: PostVideo) -> str:
        """An https URL that serves exactly this video now. PublishNotSentError if none does."""
        ...


class NoVideoLinks:
    async def link(self, video: PostVideo) -> str:
        raise ToolConfigError("a video can only be posted by the worker behind /admin")


class PgVideoLinks:
    def __init__(self, url: str, *, transport: httpx.AsyncBaseTransport | None = None) -> None:
        self._url = url
        self._transport = transport

    def _read(self, path: str) -> str | None:
        with _connect(self._url) as conn:
            row = conn.execute(
                "SELECT link FROM ops.media WHERE path = %s AND expires_at > now()", (path,)
            ).fetchone()
        return str(row[0]) if row else None

    async def link(self, video: PostVideo) -> str:
        url = await asyncio.to_thread(self._read, video.path)
        if url is None:
            raise PublishNotSentError(
                "the video's link has expired or isn't there, nothing was sent: queue it again"
            )
        await self._opens(url, video.size)
        return url

    async def _opens(self, url: str, size: int) -> None:
        """One byte is enough: the answer's headers give the type and the whole length."""
        try:
            async with (
                httpx.AsyncClient(transport=self._transport, timeout=20.0) as client,
                client.stream("GET", url, headers={"Range": "bytes=0-0"}) as answer,
            ):
                status, headers = answer.status_code, answer.headers
        except httpx.HTTPError as exc:
            raise PublishNotSentError(
                f"the video can't be opened ({type(exc).__name__}), nothing was sent"
            ) from None
        if status not in (200, 206):
            raise PublishNotSentError(
                f"the video can't be opened (HTTP {status}), nothing was sent"
            )
        if headers.get("content-type", "").split(";")[0].strip() != "video/mp4":
            raise PublishNotSentError("the stored file isn't an MP4 video, nothing was sent")
        ranged = re.search(r"/(\d+)$", headers.get("content-range", ""))
        length = ranged.group(1) if status == 206 and ranged else headers.get("content-length")
        if length != str(size):
            raise PublishNotSentError(
                "the stored video isn't the size that was approved, nothing was sent"
            )


def video_links_from_env(env: Mapping[str, str] | None = None) -> VideoLinks:
    values = os.environ if env is None else env
    url = values.get("MEASURED_OPS_DB_URL", "").strip()
    return PgVideoLinks(url) if url else NoVideoLinks()
