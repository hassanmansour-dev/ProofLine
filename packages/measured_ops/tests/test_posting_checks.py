"""The pre-publish checks (ADR-0025), each passing and failing, on the demo config."""

from __future__ import annotations

from typing import Any

import pytest
from ops_fakes import make_action
from posting_fakes import VIDEO, FakeLinks, facts, post
from pydantic import ValidationError

from measured_ops.checks import build_action_checks
from measured_ops.posting import LinkResult, PostCheck, check_post
from measured_ops.posting.facts import Channel
from measured_ops.posting.figures import find_figures
from measured_ops.tools.errors import ScopeError
from measured_ops.tools.specs import PUBLISH_POST

pytestmark = pytest.mark.anyio
IDS = [
    "email_footer",
    "statistic",
    "title",
    "link",
    "book_price",
    "episode",
    "length",
    "hashtags",
    "french",
    "channel",
    "video",
]


async def _check(
    id_: str, facts_: Any = None, links: FakeLinks | None = None, **params: Any
) -> PostCheck:
    checks = await check_post(post(**params), facts_ or facts(), links or FakeLinks())
    assert [c.id for c in checks] == IDS  # all of them, every time, in order
    assert all(c.note for c in checks)
    assert not any("\u2014" in c.note or "!" in c.note for c in checks)
    return next(c for c in checks if c.id == id_)


async def test_a_clean_post_passes_everything() -> None:
    assert {c.level for c in await check_post(post(), facts(), FakeLinks())} == {"ok"}


@pytest.mark.parametrize(
    ("params", "level"),
    [
        ({}, "ok"),
        ({"video": VIDEO}, "warn"),  # his to watch
        ({"video": {**VIDEO, "size": 200_000_001}}, "hold"),
        ({"video": VIDEO, "channel": "newsletter"}, "hold"),
    ],
)
async def test_video(params: dict[str, Any], level: str) -> None:
    checks = {c.id: c for c in await check_post(post(**params), facts(), FakeLinks())}
    assert checks["video"].level == level


FOOTER = "1 Demo Street, Exampleville\nhttps://example.com/unsubscribe"


@pytest.mark.parametrize(
    ("params", "level"),
    [
        ({"text": "Hi."}, "ok"),  # not an email
        ({"text": f"Hi.\n{FOOTER}", "channel": "newsletter"}, "ok"),
        ({"text": "Hi.", "channel": "newsletter"}, "hold"),
        ({"text": "Hi.\n1 Demo Street, Exampleville", "channel": "newsletter"}, "hold"),
        ({"text": "Hi.\nhttps://example.com/unsubscribe", "channel": "newsletter"}, "hold"),
    ],
)
async def test_email_footer(params: dict[str, Any], level: str) -> None:
    assert (await _check("email_footer", **params)).level == level


@pytest.mark.parametrize(
    ("text", "level"),
    [
        ("No figures here, in 2026, with 3 agents on Python 3.12.", "ok"),
        ("The pilot saved 35% of the time.", "ok"),
        ("The pilot saved 35 percent of the time.", "ok"),
        ("Le projet pilote a gagné 35 % du temps.", "ok"),
        ("We saved 35% of the time.", "hold"),  # approved for the pilot only
        ("The pilot saved 36% of the time.", "hold"),
        ("The pilot saved thirty percent.", "hold"),
        ("3 in 10 teams test their agents.", "ok"),
        ("4 in 10 teams test their agents.", "hold"),
        ("It cut the bill by $1,200.", "hold"),
        ("It is 3x faster.", "hold"),
        ("Used by 5k people.", "hold"),
        ("Used by 12,000 people.", "hold"),
    ],
)
async def test_statistic(text: str, level: str) -> None:
    assert (await _check("statistic", text=text)).level == level


async def test_a_figure_in_the_first_comment_is_checked_too() -> None:
    assert (await _check("statistic", first_comment="It was 80%.")).level == "hold"


def test_two_spellings_of_a_figure_are_the_same_figure() -> None:
    def keys(text: str) -> list[tuple[str, str]]:
        return [f.key for f in find_figures(text)]

    assert keys("$1,200") == keys("1 200 $") == keys("1\u202f200 dollars") == [("money", "$1200")]
    assert keys("3.5%") == keys("3,5 %") == keys("3,5 pour cent")
    assert keys("2 million users") == keys("2M users") == [("number", "2000000")]
    assert keys("See https://example.com/90%25 #100 and v2.1") == []


@pytest.mark.parametrize(
    ("text", "level"),
    [
        ("No title at all.", "ok"),
        ("I'm a Senior Demo Engineer and I test agents.", "ok"),
        ("Alex Demo, Senior Demo Engineer", "ok"),
        ("I'm a fan of every engineer who tests.", "ok"),
        ("Ask an engineer.", "ok"),
        ("I'm a Lead Demo Engineer.", "hold"),
        ("I am a consultant.", "hold"),
        ("As a data scientist, I test agents.", "hold"),
        ("Je suis architecte.", "hold"),
        ("Alex Demo | Demo Architect", "hold"),
        ("By the Principal Demo Engineer of the lab.", "hold"),
        ("Your demo guru is back.", "hold"),  # banned, any case
    ],
)
async def test_title(text: str, level: str) -> None:
    assert (await _check("title", text=text)).level == level


@pytest.mark.parametrize(
    ("result", "level"),
    [
        (LinkResult("ok"), "ok"),
        (LinkResult("blocked", "refuses"), "warn"),
        (LinkResult("bad", "it can't be reached"), "hold"),
    ],
)
async def test_link(result: LinkResult, level: str) -> None:
    links = FakeLinks()
    links.results["https://example.com/a"] = result
    check = await _check(
        "link",
        links=links,
        text="Read https://example.com/a.",
        first_comment="Also (https://example.com/b)",
    )
    assert check.level == level
    assert links.checked == ["https://example.com/a", "https://example.com/b"]


async def test_no_links_and_too_many_links() -> None:
    assert (await _check("link")).level == "ok"
    many = " ".join(f"https://example.com/{i}" for i in range(11))
    assert (await _check("link", text=many)).level == "hold"


@pytest.mark.parametrize(
    ("params", "level"),
    [
        ({"text": "Your bill is $5."}, "ok"),  # not the book (the statistic check holds it)
        ({"text": "The book is out."}, "ok"),
        ({"text": "The book is $20."}, "hold"),
        ({"text": "Le livre est à 20 $."}, "hold"),
        ({"text": "The Demo Handbook, now at a new price."}, "hold"),
        ({"text": "It is on sale.", "kind": "book"}, "hold"),
    ],
)
async def test_book_price_is_blocked_until_the_flag_is_on(
    params: dict[str, Any], level: str
) -> None:
    assert (await _check("book_price", **params)).level == level


async def test_an_approved_book_price_passes_and_another_amount_does_not() -> None:
    on = facts(book={"title": "The Demo Handbook", "price": "$20", "price_approved": True})
    text = "The book is $20."
    assert (await _check("book_price", on, text=text)).level == "ok"
    assert (await _check("statistic", on, text=text)).level == "ok"
    assert (await _check("statistic", on, text="The book is $15.")).level == "hold"


@pytest.mark.parametrize(
    ("channel", "episode", "level", "note"),
    [
        ("linkedin_personal", 1, "ok", "next"),
        ("linkedin_page", 2, "ok", "next"),
        ("linkedin_page", 1, "hold", "already out"),
        ("linkedin_personal", 2, "hold", "Episode 1 goes out first"),
        ("linkedin_page", 3, "hold", "not approved"),
        ("linkedin_page", 9, "hold", "not in the config"),
    ],
)
async def test_episode(channel: str, episode: int, level: str, note: str) -> None:
    check = await _check("episode", channel=channel, kind="episode", episode=episode)
    assert check.level == level
    assert note in check.note


@pytest.mark.parametrize(
    ("channel", "count", "level"),
    [
        ("linkedin_personal", 3000, "ok"),
        ("tiktok", 2200, "ok"),
        ("tiktok", 2201, "hold"),
        ("reels", 2201, "hold"),
    ],
)
async def test_length(channel: str, count: int, level: str) -> None:
    assert (await _check("length", channel=channel, text="a" * count)).level == level


async def test_an_emoji_counts_as_two_characters() -> None:
    assert (await _check("length", channel="tiktok", text="\U0001f600" * 1101)).level == "hold"


@pytest.mark.parametrize(
    ("channel", "count", "level"),
    [
        ("linkedin_personal", 3, "ok"),
        ("linkedin_personal", 4, "warn"),
        ("tiktok", 5, "ok"),
        ("tiktok", 6, "warn"),
        ("reels", 11, "warn"),
    ],
)
async def test_hashtags(channel: str, count: int, level: str) -> None:
    text = "Ticket #12. " + " ".join(f"#tag{i}" for i in range(count))
    assert (await _check("hashtags", channel=channel, text=text)).level == level


@pytest.mark.parametrize(
    ("text", "note"),
    [
        ("Voici la règle : on teste d'abord, puis on publie. Et vous?", None),
        ("Il a dit « on teste » hier.", None),
        ("Voici la règle: on teste.", "colon"),
        ("On gagne 35% du temps.", "%"),
        ("Il a dit «on teste» hier.", "« »"),
        ('Il a dit "on teste" hier.', "quotation"),
        ("On teste the agent and on publie.", "English words"),
        ("Ça ne va pas faire du sens.", "turns of phrase"),
        ("on teste les agents avant de publier et on lit le texte " * 2, "no accents"),
    ],
)
async def test_french(text: str, note: str | None) -> None:
    check = await _check("french", text=text, language="fr")
    assert check.level == ("ok" if note is None else "warn")
    assert note is None or note in check.note


async def test_french_rules_leave_an_english_post_alone() -> None:
    assert (await _check("french", text='Rule: "test" 5% more.')).level == "ok"


@pytest.mark.parametrize(
    ("channel", "text", "level"),
    [
        ("linkedin_personal", "Our next workshop has two seats left.", "hold"),
        ("linkedin_personal", "Workshopping an idea tonight.", "ok"),
        ("linkedin_page", "Our next workshop has two seats left.", "ok"),
    ],
)
async def test_a_workshop_goes_on_the_company_page(channel: str, text: str, level: str) -> None:
    found = await _check("channel", channel=channel, text=text)
    assert found.level == level


async def test_an_unknown_channel_is_refused() -> None:
    with pytest.raises(ScopeError):
        await check_post(post(channel="elsewhere"), facts(), FakeLinks())


async def test_action_checks_hook_covers_posts_and_nothing_else() -> None:
    checks = build_action_checks(facts(), FakeLinks())
    items = await checks(PUBLISH_POST.propose("t1", post()))
    assert [i["id"] for i in items] == IDS
    assert set(items[0]) == {"id", "level", "note"}
    assert await checks(make_action("t1", type="approve_draft")) == []
    assert await build_action_checks(None)(PUBLISH_POST.propose("t1", post())) == []


@pytest.mark.parametrize(
    "change",
    [
        {"statistics": [{"figure": "a lot", "source": "x"}]},
        {"statistics": [{"figure": "35%", "source": ""}]},
        {"book": {"price_approved": True}},
        {"channels": {"Bad-Alias": {"platform": "linkedin"}}},
        {"channels": {"li": {"platform": "linkedin", "connector": "buffer"}}},
        {"buffer": {"api_key": "x"}},  # a secret has no place to go
    ],
)
def test_a_bad_posting_config_is_refused(change: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        facts(**{"episodes": (), **change})


async def test_a_curly_apostrophe_or_a_hidden_joiner_does_not_get_past_the_channel() -> None:
    demo = facts().model_copy(update={"business_terms": ("L'IA au travail", "workshop")})
    for text in (
        "L\u2019IA au travail revient.",
        "L'IA\u00a0au travail revient.",
        "A work\u200dshop.",
    ):
        found = await _check("channel", demo, channel="linkedin_personal", text=text)
        assert found.level == "hold", text


@pytest.mark.parametrize("char", ["\u00ad", "\u061c", "\u2028", "\u2062", "\u180e", "\U000e0041"])
def test_characters_he_cannot_see_are_refused(char: str) -> None:
    with pytest.raises(ValidationError, match="can't be reviewed"):
        post(text=f"A work{char}shop.")


def test_an_emoji_made_of_several_characters_is_fine() -> None:
    assert post(text="\U0001f469\u200d\U0001f4bb \u2764\ufe0f")


@pytest.mark.parametrize(
    ("text", "keys"),
    [
        ("70-80% of runs", [("percent", "70"), ("percent", "80")]),
        ("70 to 80 percent", [("percent", "70"), ("percent", "80")]),
        ("40 pct, 40pc, 40 per-cent", [("percent", "40")] * 3),
        ("2/3 of teams", [("ratio", "2/3")]),
    ],
)
def test_figures_written_in_other_ways(text: str, keys: list[tuple[str, str]]) -> None:
    assert [f.key for f in find_figures(text)] == keys


def test_a_linkedin_channel_says_whose_it_is() -> None:
    with pytest.raises(ValidationError, match="personal = true or false"):
        Channel(platform="linkedin")
    assert not Channel(platform="tiktok").personal
