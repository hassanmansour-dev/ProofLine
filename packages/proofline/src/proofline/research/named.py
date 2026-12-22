"""Sources someone named for a piece (ADR-0031): links, and text they pasted.

"These first": they take the first ids and more room than a search result, and the search
fills what is left. "Only these": nothing else is read. Either way their text reaches the
model the way a search result does, as untrusted data inside `<source>` tags (ADR-0007).
"""

from __future__ import annotations

import logging
from urllib.parse import urlsplit

from proofline.context import Deps
from proofline.research.web import extract_findings, normalize_url
from proofline.schemas import Outline, ResearchNotes, RunConfig, Source

log = logging.getLogger("proofline.research.named")

MAX_LINKS = 5
MAX_LINK_CHARS = 500
MAX_TEXT_CHARS = 20_000
ROOM = 3  # a named page gets this many times a search result's room
PASTED_URL = "pasted:text"  # not a link: it is never put in a post's sources


class SourcesUnreadableError(Exception):
    """What he named can't be worked from. The message is shown to him."""


def check_links(links: object) -> list[str]:
    """The links as given, or ValueError saying which rule one breaks. Before anything is
    paid for."""
    if links is None:
        return []
    if not isinstance(links, list) or not all(isinstance(x, str) for x in links):
        raise ValueError("task input 'sources' must be a list of links")
    found = list(dict.fromkeys(x.strip() for x in links if x.strip()))
    if len(found) > MAX_LINKS:
        raise ValueError(f"at most {MAX_LINKS} source links")
    for link in found:
        parts = urlsplit(link)
        if parts.scheme != "https" or "." not in parts.netloc or len(link) > MAX_LINK_CHARS:
            raise ValueError(f"a source must be an https link: {link[:80]!r}")
        if parts.username or parts.password or any(c.isspace() for c in link):
            raise ValueError(f"a source must be a plain https link: {link[:80]!r}")
    return found


async def research_named(
    deps: Deps,
    links: list[str],
    text: str | None,
    only: bool,
    topic: str,
    outline: Outline,
    run_config: RunConfig,
) -> ResearchNotes:
    room = run_config.max_source_chars * ROOM
    found: list[tuple[str, str, str]] = []  # url, title, content
    unread: list[str] = []
    if links:
        if deps.reader is None:
            raise SourcesUnreadableError("This worker can't open links: no reader is set up.")
        pages = {normalize_url(p.url): p for p in await deps.reader.read(links)}
        for link in links:
            page = pages.get(normalize_url(link))
            if page is None:
                unread.append(link)
            else:
                found.append((link, page.title, page.content[:room]))
    if text and text.strip():
        found.append((PASTED_URL, "Text given with the request", text.strip()[:MAX_TEXT_CHARS]))
    if unread:
        log.warning("named sources: %d of %d links couldn't be read", len(unread), len(links))
    if only and (unread or not found):
        raise SourcesUnreadableError(
            "These sources couldn't be read, and nothing else may be used: "
            + ", ".join(unread or ["none was given"])
        )
    first = [
        Source(id=f"S{i}", url=url, title=title, content=content)
        for i, (url, title, content) in enumerate(found, 1)
    ]
    gaps = [f"A named source couldn't be read: {u}" for u in unread]
    searcher = getattr(deps.researcher, "research_with", None)
    if not only and searcher is not None:
        notes: ResearchNotes = await searcher(first, topic, outline, run_config)
        return notes.model_copy(update={"gaps": [*notes.gaps, *gaps]})
    if not first:
        return ResearchNotes(sources=[], findings=[], gaps=[*outline.key_questions, *gaps])
    extracted = await extract_findings(deps.llm, topic, outline, first, run_config)
    return ResearchNotes(sources=first, findings=extracted.findings, gaps=[*extracted.gaps, *gaps])
