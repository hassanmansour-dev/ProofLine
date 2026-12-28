"""What a post ticket says, read without a model (ADR-0029).

    Platforms: LinkedIn, TikTok
    Post at: 2027-01-05 09:00
    Video: episode 4.mp4
    Language: French
    Title: Only YouTube shows it
    Caption:
    Everything from here to the end, word for word.

Jira keeps a description as a tree. The text is taken from the tree itself, never through
Markdown, which would add marks the author never typed. Anything the tree holds that has no
plain-text form stops the ticket instead of being dropped.
"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Literal
from zoneinfo import ZoneInfo


class TicketProblem(ValueError):
    """The ticket can't be a post as it is. The message is shown to him in /admin."""


@dataclass(frozen=True)
class VideoWish:
    kind: Literal["none", "make", "file"]
    ref: str = ""  # a Drive file id, or a file name


@dataclass(frozen=True)
class PostTicket:
    key: str
    summary: str
    channels: tuple[str, ...]
    text: str
    video: VideoWish
    title: str
    post_at: datetime | None
    language: Literal["en", "fr"] | None = None  # None: not said, so the video's folder may


def _inline(nodes: Any) -> str:
    out = []
    for n in nodes or []:
        kind, attrs = n.get("type"), n.get("attrs") or {}
        if kind == "text":
            out.append(str(n.get("text", "")))
        elif kind == "hardBreak":
            out.append("\n")
        elif kind == "inlineCard" and attrs.get("url"):
            out.append(str(attrs["url"]))
        elif kind in ("emoji", "mention") and attrs.get("text"):
            out.append(str(attrs["text"]))
        else:
            raise TicketProblem(f"The description holds something that isn't text ({kind}).")
    return "".join(out)


def _blocks(nodes: Any) -> list[str]:
    out: list[str] = []
    for n in nodes or []:
        kind, content = n.get("type"), n.get("content")
        if kind in ("paragraph", "heading", "codeBlock"):
            out.append(_inline(content))
        elif kind in ("bulletList", "orderedList"):
            first = (n.get("attrs") or {}).get("order") or 1
            marks = (
                f"{first + i}. " if kind == "orderedList" else "- " for i in range(len(content))
            )
            items = ("\n".join(_blocks(item.get("content"))) for item in content)
            out.append("\n".join(m + item for m, item in zip(marks, items, strict=False)))
        elif kind == "blockCard" and (n.get("attrs") or {}).get("url"):
            out.append(str(n["attrs"]["url"]))
        elif kind in ("blockquote", "panel"):
            out += _blocks(content)
        elif kind == "rule":
            continue
        else:
            raise TicketProblem(f"The description holds something that isn't text ({kind}).")
    return [b for b in out if b.strip()]


def plain_text(description: Mapping[str, Any] | None) -> str:
    """The words as typed: a new paragraph is a blank line, a line break is a line break."""
    return "\n\n".join(_blocks((description or {}).get("content")))


_FIELD = re.compile(
    r"^\s*(platforms?|post at|video|language|title|caption)\s*:[ \t]*(.*)$", re.I | re.S
)
_DRIVE = re.compile(r"^https://(?:drive|docs)\.google\.com/\S*?(?:/d/|[?&]id=)([\w-]{10,})")
_TIMES = ("%Y-%m-%d %H:%M", "%Y-%m-%d %I:%M %p", "%Y-%m-%d %I:%M%p", "%Y-%m-%d %I %p")
_MAKE = ("make it", "make", "create", "create it", "does not exist")


def _fields(text: str) -> tuple[dict[str, str], str]:
    """The lines before the caption, and the caption: everything after its label."""
    found: dict[str, str] = {}
    lines = text.split("\n")
    for i, line in enumerate(lines):
        m = _FIELD.match(line)
        if not m:
            continue
        name = m.group(1).lower().removesuffix("s")
        if name == "caption":
            return found, "\n".join([m.group(2), *lines[i + 1 :]]).strip()
        found[name] = m.group(2).strip()
    raise TicketProblem('Add a line "Caption:" with the words to post under it.')


def _channels(value: str, platforms: Mapping[str, str]) -> tuple[str, ...]:
    names = [n.strip().lower() for n in re.split(r"[,;+&/]|\band\b", value) if n.strip()]
    if unknown := [n for n in names if n not in platforms]:
        raise TicketProblem(
            f"I don't know the platform {', '.join(unknown)}. Use: {', '.join(platforms)}."
        )
    if not names:
        raise TicketProblem('Add a line "Platforms:", for example "Platforms: LinkedIn, TikTok".')
    return tuple(dict.fromkeys(platforms[n] for n in names))


def _when(value: str, zone: ZoneInfo) -> datetime | None:
    if value.lower() in ("", "now", "when approved"):
        return None
    for form in _TIMES:
        try:
            return datetime.strptime(" ".join(value.upper().split()), form).replace(tzinfo=zone)
        except ValueError:
            continue
    raise TicketProblem(f'I can\'t read the time "{value[:40]}". Write it like 2027-01-05 09:00.')


_LANGUAGES: dict[str, Literal["en", "fr"]] = {
    **dict.fromkeys(("english", "anglais", "en"), "en"),
    **dict.fromkeys(("french", "français", "francais", "fr"), "fr"),
}


def language_of(name: str) -> Literal["en", "fr"] | None:
    """The language a word names, on a ticket or as the name of a folder."""
    return _LANGUAGES.get(unicodedata.normalize("NFC", name).strip().lower())


def _language(value: str) -> Literal["en", "fr"] | None:
    if not value:
        return None
    found = language_of(value.rstrip("."))
    if found is None:
        raise TicketProblem(f'I don\'t know the language "{value[:40]}". Write English or French.')
    return found


def _video(value: str) -> VideoWish:
    low = value.lower().rstrip(".")
    if low in ("", "none", "no"):
        return VideoWish("none")
    if low in _MAKE:
        return VideoWish("make")
    if value.startswith("https://"):
        m = _DRIVE.match(value)
        if not m:
            raise TicketProblem("The video link isn't a Google Drive file link.")
        return VideoWish("file", m.group(1))
    return VideoWish("file", value)


def read_ticket(
    key: str,
    summary: str,
    description: Mapping[str, Any] | None,
    platforms: Mapping[str, str],
    zone: ZoneInfo,
) -> PostTicket:
    fields, caption = _fields(plain_text(description))
    if not caption:
        raise TicketProblem('There is nothing under "Caption:" yet.')
    return PostTicket(
        key=key,
        summary=summary,
        channels=_channels(fields.get("platform", ""), platforms),
        text=caption,
        video=_video(fields.get("video", "")),
        title=fields.get("title") or summary,
        post_at=_when(fields.get("post at", ""), zone),
        language=_language(fields.get("language", "")),
    )
