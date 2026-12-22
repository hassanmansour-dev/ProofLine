"""Ticket text is untrusted data (ADR-0021): bounded and kept to one line everywhere, and
shown so it can't become Markdown. Nothing here reads it for meaning."""

from __future__ import annotations

import re
import unicodedata

_MARKUP = re.compile(r"([\\`*_\[\]<>|~#&!])")
_LINK = re.compile(r"\S*(?:://|\bwww\.)\S*", re.IGNORECASE)


def one_line(text: str, limit: int) -> str:
    """`text` on one line, without control or invisible characters, at most `limit` long."""
    kept = "".join(" " if c.isspace() else c for c in text if c.isspace() or _visible(c))
    line = " ".join(kept.split())
    return line if len(line) <= limit else line[: limit - 1].rstrip() + "…"


def _visible(char: str) -> bool:
    return not unicodedata.category(char).startswith("C")


def escape_md(text: str) -> str:
    """One line of text, shown literally in Markdown: no emphasis, links, code or HTML."""
    escaped = _MARKUP.sub(r"\\\1", text)
    # renderers also link bare URLs
    return escaped.replace("://", "\\://").replace("www.", "www\\.")


def plain(text: str, limit: int) -> str:
    """For a calendar title, which is written as is: links and markup characters dropped."""
    return one_line(_MARKUP.sub(" ", _LINK.sub("(link)", text)), limit)
