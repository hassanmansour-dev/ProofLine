"""Publish through Buffer's GraphQL API (ADR-0025). Off unless a channel is set to it.

Read in Buffer's own developer docs through a search tool on 2026-12-22 (the pages can't be
opened from the build environment, and nothing here has run against the real API):
- `createPost(input: CreatePostInput!)` with `text`, `channelId`, `schedulingType: automatic`,
  `mode: shareNow`; the answer is a union, `PostActionSuccess { post { id } }` or a type with
  `MutationError`'s `message`;
- `metadata: { linkedin: { firstComment } }`, a string of at most 1,250 characters. Buffer's
  help center says it is a paid feature;
- `posts(first:, after:, input: PostsInput!)` with `organizationId`, `filter.channelIds`,
  `filter.status` (a list) and `sort`; nodes have `id`, `text`, `externalLink`; the statuses
  are draft, needs_approval, scheduled, sending, sent and error;
- `post(input: { id })` with `metrics { type name value unit }` and `metricsUpdatedAt`,
  personal API keys only, refreshed about once a day, called early and experimental;
- there is no idempotency key, and the docs say to look for the post before a retry;
- error codes UNAUTHORIZED, FORBIDDEN, NOT_FOUND, UNEXPECTED, RATE_LIMIT_EXCEEDED.

- a video is `assets: [{ video: { url } }]`, one per post. Buffer fetches the URL itself when it
  publishes. Its blog says URLs are deprecated and stop on 2027-04-14, replaced by an upload
  that returns an asset id; the upload call isn't documented where it could be read, so this
  has to be changed before that date.

- TikTok needs nothing more. An Instagram post says its `type` (post, reel, story) and
  `shouldShareToFeed`; a YouTube one its `title` and `categoryId` (27 is Education), and
  `type` is short unless it says regularVideo.

The guides call `text`, `channelId` and `schedulingType` required and `assets` optional.

Not confirmed: whether `needsApproval`, marked required in the reference but left out of
every example, can be left out; what a plan without first comments does with one;
whether Buffer changes the text it stores (it may shorten links), which would hide a post from
`find`. The attempt record covers that last one: an unfound attempt is never sent again.
"""

from __future__ import annotations

import json
import os
import re
from collections.abc import Mapping
from typing import Any

import httpx

from measured_ops.posting.errors import PublishNotSentError, PublishRejectedError
from measured_ops.posting.facts import PostingFacts
from measured_ops.posting.publishers import PostMetric, PostMetrics, PublishedRef
from measured_ops.tools.errors import ToolConfigError, ToolError, ToolUnavailableError

URL = "https://api.buffer.com"
PAGE = 20
MAX_PAGES = 5  # newest first: a retry looks for a post made moments ago
EDUCATION = "27"  # YouTube's category id
LIVE = ["sent", "sending", "scheduled", "needs_approval"]
# Refused before anything ran: Buffer's documented codes and GraphQL servers' usual ones.
REFUSED_CODES = frozenset(
    {
        "UNAUTHORIZED",
        "FORBIDDEN",
        "NOT_FOUND",
        "RATE_LIMIT_EXCEEDED",
        "BAD_USER_INPUT",
        "GRAPHQL_PARSE_FAILED",
        "GRAPHQL_VALIDATION_FAILED",
    }
)
REFUSED_TYPES = frozenset(
    {"InvalidInputError", "LimitReachedError", "NotFoundError", "UnauthorizedError"}
)

CREATE = """mutation CreatePost($input: CreatePostInput!) {
  createPost(input: $input) {
    __typename
    ... on PostActionSuccess { post { id } }
    ... on MutationError { message }
  }
}"""
POSTS = f"""query Posts($input: PostsInput!, $after: String) {{
  posts(first: {PAGE}, after: $after, input: $input) {{
    edges {{ node {{ id text externalLink }} }}
    pageInfo {{ hasNextPage endCursor }}
  }}
}}"""
ORGANIZATIONS = "query { account { organizations { id } } }"
_ID = re.compile(r"^[A-Za-z0-9_-]{1,128}$")


def _same_text(a: str, b: str) -> bool:
    return " ".join(a.split()) == " ".join(b.split())


class BufferPublisher:
    """`Publisher` and `MetricsReader`. `channel_ids`: channel alias → its id in Buffer."""

    def __init__(
        self,
        api_key: str,
        organization_id: str,
        channel_ids: Mapping[str, str],
        *,
        platforms: Mapping[str, str] | None = None,
        first_comment_on: frozenset[str] = frozenset(),
        transport: httpx.AsyncBaseTransport | None = None,
        timeout_s: float = 20.0,
    ) -> None:
        self._key = api_key
        self._organization_id = organization_id
        self._channel_ids = dict(channel_ids)
        self._platforms = dict(platforms or {})
        self._first_comment_on = first_comment_on  # the LinkedIn channels
        self._transport = transport
        self._timeout_s = timeout_s

    def __repr__(self) -> str:
        return f"BufferPublisher(channels={sorted(self._channel_ids)})"

    def _channel_id(self, channel: str) -> str:
        try:
            return self._channel_ids[channel]
        except KeyError:
            raise ToolConfigError(f"no Buffer channel id for {channel}") from None

    async def _post(self, query: str, variables: Mapping[str, Any]) -> httpx.Response:
        async with httpx.AsyncClient(
            transport=self._transport, timeout=self._timeout_s, follow_redirects=False
        ) as client:
            return await client.post(
                URL,
                json={"query": query, "variables": variables},
                headers={"Authorization": f"Bearer {self._key}"},
            )

    async def _read(self, query: str, variables: Mapping[str, Any]) -> dict[str, Any]:
        """A query's `data`. Anything else raises: a failed look is never "no such post"."""
        try:
            response = await self._post(query, variables)
        except httpx.HTTPError as exc:
            raise ToolUnavailableError(f"buffer: can't look ({type(exc).__name__})") from None
        if response.status_code == 429 or response.status_code >= 500:
            raise ToolUnavailableError(f"buffer: can't look (HTTP {response.status_code})")
        body = _json(response)
        codes = _codes(body)
        if response.status_code != 200 or codes or not isinstance(body.get("data"), dict):
            why = ", ".join(codes) or f"HTTP {response.status_code}"
            raise ToolError(f"buffer: can't look ({why})")
        data: dict[str, Any] = body["data"]
        return data

    async def find(self, key: str, channel: str, text: str) -> PublishedRef | None:
        found = await self._search(channel, text, LIVE)
        if found is not None:
            return found
        if await self._search(channel, text, ["error"]) is not None:
            raise ToolError(
                f"buffer: this post is on {channel} in Buffer, marked as failed. Fix or delete "
                "it there, then retry"
            )
        return None

    async def _search(self, channel: str, text: str, status: list[str]) -> PublishedRef | None:
        query_input = {
            "organizationId": self._organization_id,
            "filter": {"channelIds": [self._channel_id(channel)], "status": status},
            "sort": [{"field": "createdAt", "direction": "desc"}],
        }
        after: str | None = None
        for _ in range(MAX_PAGES):
            data = await self._read(POSTS, {"input": query_input, "after": after})
            try:
                page = data["posts"]
                for edge in page["edges"]:
                    node = edge["node"]
                    if _same_text(node["text"] or "", text):
                        return PublishedRef(str(node["id"]), node.get("externalLink") or None)
                more, after = page["pageInfo"]["hasNextPage"], page["pageInfo"]["endCursor"]
            except (KeyError, TypeError, AttributeError):
                raise ToolError("buffer: can't look (unexpected answer)") from None
            if not more or not after:
                break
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
        post: dict[str, Any] = {
            "text": text,
            "channelId": self._channel_id(channel),
            "schedulingType": "automatic",
            "mode": "shareNow",
        }
        note = "Buffer has it and is sending it now."
        if video_url:
            post["assets"] = [{"video": {"url": video_url}}]
            note = "Buffer has it and is preparing the video. Look at the channel in a few minutes."
        platform = self._platforms.get(channel)
        if platform == "reels":
            post["metadata"] = {"instagram": {"type": "reel", "shouldShareToFeed": True}}
        elif platform == "youtube":
            video = {"title": title, "categoryId": EDUCATION, "privacy": "public"}
            post["metadata"] = {"youtube": {**video, "madeForKids": False}}
        if first_comment and channel in self._first_comment_on:
            post["metadata"] = {"linkedin": {"firstComment": first_comment}}
            note += " Check that the first comment is there."
        elif first_comment:
            note += " Add the first comment by hand."
        try:
            response = await self._post(CREATE, {"input": post})
        except (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout):
            raise PublishNotSentError("buffer: can't connect, nothing was sent") from None
        except httpx.HTTPError as exc:
            raise ToolUnavailableError(
                f"buffer: no answer ({type(exc).__name__}), the post may have gone out"
            ) from None
        return PublishedRef(
            self._published(response, (text, first_comment or "", video_url or "", title or "")),
            note=note,
        )

    def _published(self, response: httpx.Response, private: tuple[str, ...]) -> str:
        """The new post's id, or an error that says whether anything can have gone out."""
        status = response.status_code
        body = _json(response)
        data = body.get("data")
        result = data.get("createPost") if isinstance(data, dict) else None
        if isinstance(result, dict):
            post = result.get("post")
            if isinstance(post, dict) and post.get("id"):
                return str(post["id"])
            kind = str(result.get("__typename"))
            if kind in REFUSED_TYPES:
                why = self._safe(str(result.get("message") or ""), private)
                raise PublishRejectedError(f"buffer refused the post ({kind}): {why}")
        codes = _codes(body)
        if codes and set(codes) <= REFUSED_CODES and result is None:
            raise PublishRejectedError(f"buffer refused the post ({', '.join(codes)})")
        if 400 <= status < 500 and status != 408 and result is None:
            raise PublishRejectedError(f"buffer refused the post (HTTP {status})")
        raise ToolUnavailableError(
            f"buffer: unclear answer (HTTP {status}), the post may have gone out"
        )

    def _safe(self, message: str, private: tuple[str, ...]) -> str:
        """Buffer's message on one short line, dropped if it quotes the key or the post."""
        message = " ".join(message.split())
        quoted = [self._key, *(line.strip() for text in private for line in text.splitlines())]
        if any(q and (q in message or (len(message) > 20 and message in q)) for q in quoted):
            return "its message quotes the post, so it isn't shown"
        words = message.split()
        own = " ".join(" ".join(private).split())
        if any(" ".join(words[i : i + 5]) in own for i in range(len(words) - 4)):
            return "its message quotes the post, so it isn't shown"
        return message[:200] or "no reason given"

    async def live_link(self, post_id: str) -> str | None:
        """Where a post Buffer took can be seen. None until the network has it."""
        if not _ID.match(post_id):
            return None
        query = (
            f"query PostLink {{ post(input: {{ id: {json.dumps(post_id)} }}) {{ externalLink }} }}"
        )
        post = (await self._read(query, {})).get("post")
        link = post.get("externalLink") if isinstance(post, dict) else None
        return link if isinstance(link, str) and link.startswith("https://") else None

    async def read_metrics(self, ref: PublishedRef) -> PostMetrics | None:
        if ref.id is None or not _ID.match(ref.id):
            return None
        query = (
            f"query PostMetrics {{ post(input: {{ id: {json.dumps(ref.id)} }}) "
            "{ metrics { type name value unit } metricsUpdatedAt } }"
        )
        post = (await self._read(query, {})).get("post")
        if not isinstance(post, dict) or not isinstance(post.get("metrics"), list):
            return None
        try:
            metrics = tuple(
                PostMetric(str(m["type"]), str(m["name"]), float(m["value"]), m.get("unit"))
                for m in post["metrics"]
                if m["value"] is not None
            )
        except (KeyError, TypeError, ValueError):
            raise ToolError("buffer: can't read the metrics (unexpected answer)") from None
        return PostMetrics(metrics, post.get("metricsUpdatedAt"))


def buffer_channels(
    env: Mapping[str, str] | None = None, *, transport: httpx.BaseTransport | None = None
) -> list[str]:
    """One line per channel the key can post to: what the config's variables need. Read only.
    Empty without a key. The worker logs it when it starts."""
    values = os.environ if env is None else env
    key = values.get("BUFFER_API_KEY", "").strip()
    if not key:
        return []
    found = []
    with httpx.Client(transport=transport, timeout=20.0) as client:

        def ask(query: str) -> dict[str, Any]:
            response = client.post(
                URL,
                json={"query": query},
                headers={"Authorization": f"Bearer {key}"},
            )
            body = _json(response)
            if response.status_code != 200 or not isinstance(body.get("data"), dict):
                why = ", ".join(_codes(body)) or f"HTTP {response.status_code}"
                raise ToolError(f"buffer: can't list the channels ({why})")
            data: dict[str, Any] = body["data"]
            return data

        for organization in ask(ORGANIZATIONS)["account"]["organizations"]:
            wanted = json.dumps(str(organization["id"]))
            channels = ask(
                f"query {{ channels(input: {{ organizationId: {wanted} }}) {{ id name service }} }}"
            )["channels"]
            found += [
                f"organization {organization['id']}, channel {c['id']}: {c['service']}, {c['name']}"
                for c in channels
            ]
    return found


def _json(response: httpx.Response) -> dict[str, Any]:
    try:
        body = response.json()
    except ValueError:
        return {}
    return body if isinstance(body, dict) else {}


def _codes(body: Mapping[str, Any]) -> list[str]:
    """The GraphQL errors' codes; "UNKNOWN" for one without a code we can show."""
    errors = body.get("errors")
    if not errors:
        return []
    codes = []
    for error in errors if isinstance(errors, list) else [None]:
        extensions = error.get("extensions") if isinstance(error, dict) else None
        code = extensions.get("code") if isinstance(extensions, dict) else None
        codes.append(code if isinstance(code, str) and re.match(r"^\w{1,60}$", code) else "UNKNOWN")
    return list(dict.fromkeys(codes))


def buffer_from_env(
    facts: PostingFacts,
    env: Mapping[str, str] | None = None,
    *,
    transport: httpx.AsyncBaseTransport | None = None,
) -> BufferPublisher:
    """The client for the config's Buffer channels, from the variables the config names."""
    values = os.environ if env is None else env

    def need(name: str) -> str:
        value = values.get(name, "").strip()
        if not value:
            raise ToolConfigError(f"the posting config uses Buffer, and {name} is not set")
        return value

    channels = {a: c for a, c in facts.channels.items() if c.connector == "buffer"}
    return BufferPublisher(
        need(facts.buffer.api_key_env),
        need(facts.buffer.organization_id_env),
        {alias: need(c.channel_id_env or "") for alias, c in channels.items()},
        platforms={alias: c.platform for alias, c in channels.items()},
        first_comment_on=frozenset(
            a
            for a, c in channels.items()
            if c.platform == "linkedin" and facts.buffer.first_comments
        ),
        transport=transport,
    )
