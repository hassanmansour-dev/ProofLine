"""The pre-publish checks (ADR-0025): pure functions over the params and the posting
config, and the link check through a port. `check_post` runs them all, always, in order, so
the human sees the full list. "hold" means it can't be published; "warn" is his call.

They are nets, not proof: the text still ends with his reading and his tap.
"""

from __future__ import annotations

import asyncio
import re
import unicodedata
from typing import Literal

from pydantic import BaseModel, ConfigDict

from measured_ops.posting.facts import PostingFacts
from measured_ops.posting.figures import find_figures
from measured_ops.posting.links import LinkChecker, find_links
from measured_ops.tools.specs import PublishParams, megabytes

Level = Literal["ok", "warn", "hold"]
MAX_LINKS = 10
SHOWN = 5


class PostCheck(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    id: str
    level: Level
    note: str


def _all_text(params: PublishParams) -> str:
    """What the checks read: without the invisible characters an emoji may contain, so
    none of them can split a word or a figure."""
    text = "\n\n".join(t for t in (params.title, params.text, params.first_comment) if t)
    return "".join(c for c in text if unicodedata.category(c) != "Cf")


def _folded(text: str) -> str:
    """One spelling for typographic variants: a curly apostrophe is an apostrophe."""
    return re.sub("[\u2018\u2019\u02bc\u0060\u00b4]", "'", unicodedata.normalize("NFKC", text))


def _list(items: list[str]) -> str:
    unique = list(dict.fromkeys(items))
    more = f" and {len(unique) - SHOWN} more" if len(unique) > SHOWN else ""
    return ", ".join(unique[:SHOWN]) + more


def _has_word(text: str, phrase: str) -> bool:
    words = r"\s+".join(re.escape(w) for w in _folded(phrase).split())
    return bool(re.search(rf"(?<!\w){words}(?!\w)", _folded(text), re.I))


# 1 ── email footer ──────────────────────────────────────────────────────────────────────

_UNSUBSCRIBE = re.compile(r"https://\S*(?:unsubscribe|desabonn|désabonn)", re.I)


def check_email_footer(params: PublishParams, facts: PostingFacts) -> PostCheck:
    if facts.channel(params.channel).platform != "email":
        return PostCheck(id="email_footer", level="ok", note="Not an email.")
    missing = []
    if facts.email is None:
        missing.append("a mailing address in the posting config")
    elif " ".join(facts.email.mailing_address.split()) not in " ".join(params.text.split()):
        missing.append("the mailing address")
    if not _UNSUBSCRIBE.search(params.text):
        missing.append("an https unsubscribe link")
    if missing:
        return PostCheck(id="email_footer", level="hold", note=f"Missing: {' and '.join(missing)}.")
    return PostCheck(id="email_footer", level="ok", note="Mailing address and unsubscribe link.")


# 2 ── statistic ─────────────────────────────────────────────────────────────────────────


def check_statistic(params: PublishParams, facts: PostingFacts) -> PostCheck:
    text = _all_text(params)
    figures = find_figures(text)
    approved = {
        s.parsed.key
        for s in facts.statistics
        if not s.context or any(_has_word(text, word) for word in s.context)
    }
    if facts.book.price_approved and facts.book.price and _about_book(params, facts):
        approved.add(find_figures(facts.book.price)[0].key)
    unknown = [f.shown for f in figures if f.key not in approved]
    if unknown:
        note = f"Not on the approved list for this text: {_list(unknown)}."
        return PostCheck(id="statistic", level="hold", note=note)
    note = f"Approved: {_list([f.shown for f in figures])}." if figures else "No figures."
    return PostCheck(id="statistic", level="ok", note=note)


# 3 ── title string ──────────────────────────────────────────────────────────────────────

_ROLES = [
    "developer",
    "engineer",
    "architect",
    "scientist",
    "researcher",
    "consultant",
    "analyst",
    "founder",
    "co-founder",
    "director",
    "manager",
    "president",
    "ceo",
    "cto",
    "lead",
    "head",
    "specialist",
    "expert",
    "développeur",
    "développeuse",
    "ingénieur",
    "ingénieure",
    "architecte",
    "consultante",
    "fondateur",
    "directeur",
    "gestionnaire",
    "scientifique",
    "analyste",
    "spécialiste",
]
# words that show the capture is a sentence, not a title: "I'm a fan of every engineer"
_NOT_A_TITLE = frozenset(
    [
        "of",
        "who",
        "that",
        "with",
        "to",
        "for",
        "and",
        "or",
        "not",
        "every",
        "any",
        "your",
        "our",
        "their",
        "de",
        "qui",
        "que",
        "avec",
        "pour",
        "et",
        "pas",
        "les",
        "des",
        "votre",
        "notre",
    ]
)


def _claimed_titles(text: str, facts: PostingFacts) -> list[str]:
    """Phrases that read as the author's job title, as written."""
    title = facts.author.title
    roles = "|".join(re.escape(r) for r in dict.fromkeys([*_ROLES, title.split()[-1].casefold()]))
    phrase = rf"(?P<t>(?:[\w\u2019'/+-]+[ ]+){{0,6}}?(?:{roles}))(?!\w)"
    first_person = (
        r"\b(?:I am|I['\u2019]m|I work as|I worked as|my (?:job|title|role) is|je suis|"
        r"je travaille comme|mon (?:poste|titre) est)\s+(?:(?:an?|the|un|une|le|la)\s+)?" + phrase
    )
    as_a = rf"\b(?:as an?|en tant que|comme)\s+{phrase}\s*,\s*(?:I\b|je\b|j['\u2019])"
    claims = [m["t"] for p in (first_person, as_a) for m in re.finditer(p, text, re.I)]
    if facts.author.name:
        name = r"\s+".join(re.escape(w) for w in facts.author.name.split())
        signed = rf"{name}\s*[,|·\u2013\u2014:-]\s*{phrase}"
        claims += [m["t"] for m in re.finditer(signed, text, re.I)]
    # A near miss anywhere: "Lead Demo Engineer" when the title is "Senior Demo Engineer".
    own = title.split()
    rest = text.replace(title, "\n")
    for m in re.finditer(rf"(?:[A-Z][\w-]*[ ]+){{1,6}}{re.escape(own[-1])}(?!\w)", rest):
        if set(m.group(0).split()[:-1]) & set(own[:-1]):
            claims.append(m.group(0))
    return [c for c in claims if not _NOT_A_TITLE & set(c.casefold().split())]


def check_title(params: PublishParams, facts: PostingFacts) -> PostCheck:
    text = _all_text(params)
    banned = [t for t in facts.author.banned_titles if _has_word(text, t)]
    if banned:
        return PostCheck(id="title", level="hold", note=f"Never used: {_list(banned)}.")
    claims = _claimed_titles(text, facts)
    wrong = [c for c in claims if c != facts.author.title]
    if wrong:
        note = f'The title is exactly "{facts.author.title}", not: {_list(wrong)}.'
        return PostCheck(id="title", level="hold", note=note)
    note = "The title is right." if facts.author.title in text else "No job title."
    return PostCheck(id="title", level="ok", note=note)


# 4 ── links ─────────────────────────────────────────────────────────────────────────────


async def check_links(params: PublishParams, links: LinkChecker) -> PostCheck:
    urls = find_links(_all_text(params))
    if not urls:
        return PostCheck(id="link", level="ok", note="No links.")
    if len(urls) > MAX_LINKS:
        return PostCheck(id="link", level="hold", note=f"More than {MAX_LINKS} links.")
    results = await asyncio.gather(*(links.check(u) for u in urls))
    bad = [f"{u} ({r.reason})" for u, r in zip(urls, results, strict=True) if r.status == "bad"]
    if bad:
        return PostCheck(id="link", level="hold", note=f"Doesn't work: {_list(bad)}.")
    blocked = [u for u, r in zip(urls, results, strict=True) if r.status == "blocked"]
    if blocked:
        note = f"Open it yourself, the site refuses automated visits: {_list(blocked)}."
        return PostCheck(id="link", level="warn", note=note)
    return PostCheck(id="link", level="ok", note=f"Every link answers ({len(urls)}).")


# 5 ── book price ────────────────────────────────────────────────────────────────────────

_BOOK = re.compile(r"\b(?:e-?books?|books?|livres?|paperback|hardcover|kindle)\b", re.I)
_PRICE = re.compile(
    r"\b(?:prices?|priced|pricing|discount(?:ed|s)?|free cop(?:y|ies)|free download|half price|"
    r"on sale|prix|rabais|soldes?|gratuite?s?|gratuitement)\b|%\s*off\b",
    re.I,
)


def _about_book(params: PublishParams, facts: PostingFacts) -> bool:
    text = _all_text(params)
    named = bool(facts.book.title) and _has_word(text, facts.book.title or "")
    return params.kind == "book" or named or bool(_BOOK.search(text))


def check_book_price(params: PublishParams, facts: PostingFacts) -> PostCheck:
    if not _about_book(params, facts):
        return PostCheck(id="book_price", level="ok", note="Not about the book.")
    text = _all_text(params)
    amounts = [f.shown for f in find_figures(text) if f.key[0] == "money"]
    claims = amounts + [m.group(0) for m in _PRICE.finditer(text)]
    if not claims:
        return PostCheck(id="book_price", level="ok", note="No price.")
    if not facts.book.price_approved:
        note = f"No book price until it is approved in the config: {_list(claims)}."
        return PostCheck(id="book_price", level="hold", note=note)
    return PostCheck(id="book_price", level="ok", note="The book price is approved.")


# 6 ── episode order ─────────────────────────────────────────────────────────────────────


def check_episode(params: PublishParams, facts: PostingFacts) -> PostCheck:
    def hold(note: str) -> PostCheck:
        return PostCheck(id="episode", level="hold", note=note)

    if params.kind != "episode":
        return PostCheck(id="episode", level="ok", note="Not an episode.")
    waiting = sorted(e.number for e in facts.episodes if params.channel not in e.published_on)
    episode = next((e for e in facts.episodes if e.number == params.episode), None)
    if episode is None:
        return hold(f"Episode {params.episode} is not in the config.")
    if episode.number not in waiting:
        return hold(f"Episode {episode.number} is already out on {params.channel}.")
    missing = [
        w for w, done in (("built", episode.built), ("approved", episode.approved)) if not done
    ]
    if missing:
        return hold(f"Episode {episode.number} is not {' and not '.join(missing)} yet.")
    if episode.number != waiting[0]:
        return hold(f"Episode {waiting[0]} goes out first on {params.channel}.")
    return PostCheck(
        id="episode", level="ok", note=f"Episode {episode.number} is built, approved and next."
    )


# 7, 8 ── length and hashtags ────────────────────────────────────────────────────────────

_HASHTAG = re.compile(r"(?<![\w&/#])#\w*[^\W\d_]\w*")


def _units(text: str) -> int:
    """UTF-16 units, the way platforms count: an emoji is at least 2. Never under-counts."""
    return len(text.encode("utf-16-le")) // 2


def check_length(params: PublishParams, facts: PostingFacts) -> PostCheck:
    platform = facts.channel(params.channel).platform
    limits = facts.limits_for(platform)
    count = _units(params.text)
    if limits is None:
        return PostCheck(id="length", level="ok", note=f"No limit for {platform}.")
    level: Level = "hold" if count > limits.characters else "ok"
    return PostCheck(
        id="length", level=level, note=f"{count} of {limits.characters} characters on {platform}."
    )


def check_hashtags(params: PublishParams, facts: PostingFacts) -> PostCheck:
    platform = facts.channel(params.channel).platform
    limits = facts.limits_for(platform)
    count = len(_HASHTAG.findall(_all_text(params)))
    if limits is None:
        return PostCheck(id="hashtags", level="ok", note=f"No limit for {platform}.")
    level: Level = "warn" if count > limits.hashtags else "ok"
    return PostCheck(
        id="hashtags",
        level=level,
        note=f"{count} hashtags, at most {limits.hashtags} on {platform}.",
    )


# 9 ── French ────────────────────────────────────────────────────────────────────────────

_ENGLISH = frozenset(
    [
        "the",
        "and",
        "with",
        "your",
        "you",
        "is",
        "are",
        "was",
        "were",
        "this",
        "that",
        "these",
        "those",
        "from",
        "have",
        "has",
        "will",
        "what",
        "when",
        "which",
        "because",
        "about",
        "how",
        "we",
        "they",
        "it",
        "of",
        "for",
    ]
)
_CALQUES = (
    "faire du sens",
    "à la fin de la journée",
    "adresser le problème",
    "adresser un problème",
    "prendre avantage de",
    "en termes de",
    "délivrer de la valeur",
)


def french_problems(text: str) -> list[str]:
    """Obvious signs that a French text was translated or typed as English. A cheap
    heuristic. The rules hold in Quebec and in France: a space before : and % and inside
    « »; the space before ; ? is left alone, since Quebec usage has none."""
    prose = re.sub(r"https?://\S+|(?<!\w)#\w+|`[^`]*`", " ", text)
    problems = []
    if re.search(r"[^\W\d_]:(?=\s|$)", prose):
        problems.append("no space before a colon")
    if re.search(r"\d%", prose):
        problems.append("no space before %")
    if re.search(r"«\S|\S»", prose):
        problems.append("no space inside « »")
    if re.search(r"[\"“”]", prose):
        problems.append("English quotation marks instead of « »")
    words = re.findall(r"[^\W\d_]+", prose.casefold())
    english = [w for w in words if w in _ENGLISH]
    if len(set(english)) >= 2 or len(english) >= 3:
        problems.append(f"English words: {_list(english)}")
    if len(words) >= 20 and not re.search(r"[àâçéèêëîïôùûüœæ]", prose, re.I):
        problems.append("no accents")
    calques = [c for c in _CALQUES if _has_word(prose, c)]
    if calques:
        problems.append(f"translated turns of phrase: {_list(calques)}")
    return problems


def check_french(params: PublishParams, facts: PostingFacts) -> PostCheck:
    del facts
    if params.language != "fr":
        return PostCheck(id="french", level="ok", note="Not in French.")
    problems = french_problems(_all_text(params))
    if problems:
        return PostCheck(
            id="french", level="warn", note=f"Check the French: {'; '.join(problems)}."
        )
    return PostCheck(id="french", level="ok", note="No obvious problem. Read it aloud once.")


# 10 ── right channel ────────────────────────────────────────────────────────────────────


def check_channel(params: PublishParams, facts: PostingFacts) -> PostCheck:
    """A workshop is the company's offer, so a post about one never goes on his own profile."""
    if not facts.channel(params.channel).personal:
        return PostCheck(id="channel", level="ok", note="A company channel.")
    found = [t for t in facts.business_terms if _has_word(_all_text(params), t)]
    if found:
        note = f"Mentions {_list(found)}: this goes on a company channel, not a personal one."
        return PostCheck(id="channel", level="hold", note=note)
    return PostCheck(id="channel", level="ok", note="No business offer in the text.")


# 11 ── video ────────────────────────────────────────────────────────────────────────────

# Buffer's help center: MP4, up to 200 MB on LinkedIn. The other platforms allow more.
VIDEO_MAX = 200_000_000
# What Buffer sends without his phone. Outside it, Buffer leaves the post as a reminder.
_SHAPE = {
    "tiktok": "On TikTok: 3 seconds to 10 minutes.",
    "reels": "On Instagram: vertical, 5 seconds to 15 minutes.",
    "youtube": "On YouTube: vertical (1080 x 1920) or square, 3 minutes at most.",
}


def check_video(params: PublishParams, facts: PostingFacts) -> PostCheck:
    """Only what the file's size and the channel say. What is in it is his to watch."""
    platform = facts.channel(params.channel).platform
    if params.video is None:
        if platform in _SHAPE:
            return PostCheck(id="video", level="hold", note="This channel needs a video.")
        return PostCheck(id="video", level="ok", note="No video.")
    if platform == "youtube" and not params.title:
        return PostCheck(id="video", level="hold", note="A YouTube video needs a title.")
    if platform == "youtube" and re.search("[<>]", params.text):
        return PostCheck(id="video", level="hold", note="YouTube refuses < and > in the text.")
    if platform == "email":
        return PostCheck(id="video", level="hold", note="An email can't carry a video.")
    size = megabytes(params.video.size)
    if params.video.size > VIDEO_MAX:
        note = f"{size}, over the {megabytes(VIDEO_MAX)} limit."
        return PostCheck(id="video", level="hold", note=note)
    note = f"{size}. Nothing here checks what is in it: watch it before you approve."
    if platform in _SHAPE:
        note += f" {_SHAPE[platform]}"
    return PostCheck(id="video", level="warn", note=note)


async def check_post(
    params: PublishParams, facts: PostingFacts, links: LinkChecker
) -> list[PostCheck]:
    """The nine checks in the brief's order, then the channel's own. ScopeError if it
    isn't configured."""
    return [
        check_email_footer(params, facts),
        check_statistic(params, facts),
        check_title(params, facts),
        await check_links(params, links),
        check_book_price(params, facts),
        check_episode(params, facts),
        check_length(params, facts),
        check_hashtags(params, facts),
        check_french(params, facts),
        check_channel(params, facts),
        check_video(params, facts),
    ]


def held(checks: list[PostCheck]) -> list[str]:
    return [c.id for c in checks if c.level == "hold"]
