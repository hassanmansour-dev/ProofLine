"""The posting config (ADR-0025): channels, approved facts and limits, from one TOML file.

`load_posting_facts()` reads the public demo bundled with this package. The real file is
private; `MEASURED_OPS_POSTING_CONFIG` names it. No secret and no channel id is ever written
in it: `[buffer]` and each Buffer channel **name** the environment variables that hold them.
"""

from __future__ import annotations

import os
import re
import tomllib
from collections.abc import Mapping
from importlib.resources import files
from pathlib import Path
from typing import Literal, Self

from pydantic import BaseModel, ConfigDict, Field, model_validator

from measured_ops.contracts import NAME_PATTERN
from measured_ops.posting.figures import Figure, find_figures
from measured_ops.tools.config import ENV_NAME, ENV_POSTING
from measured_ops.tools.errors import ScopeError, ToolConfigError

DEMO_POSTING = "posting.demo.toml"

Platform = Literal["linkedin", "tiktok", "reels", "youtube", "email"]
Connector = Literal["manual", "buffer"]


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class Channel(_Model):
    platform: Platform
    connector: Connector = "manual"
    personal: bool = Field(
        default=False,
        description="His own profile: business offers don't go here. LinkedIn channels say it.",
    )
    channel_id_env: str | None = Field(
        default=None, pattern=ENV_NAME, description="Env var with the channel's id in Buffer."
    )

    @model_validator(mode="after")
    def _says_whose(self) -> Self:
        if self.platform == "linkedin" and "personal" not in self.model_fields_set:
            raise ValueError("a linkedin channel says personal = true or false")
        return self


class Author(_Model):
    title: str = Field(min_length=1, max_length=120)
    name: str | None = Field(default=None, max_length=120)
    banned_titles: tuple[str, ...] = ()


class Statistic(_Model):
    """One approved figure. With `context`, it is approved only in a text that has one of
    those words: 35% of one thing isn't 35% of another."""

    figure: str = Field(min_length=1, max_length=60)
    source: str = Field(min_length=1, max_length=500)
    context: tuple[str, ...] = ()

    @property
    def parsed(self) -> Figure:
        [figure] = find_figures(self.figure)
        return figure

    @model_validator(mode="after")
    def _one_figure(self) -> Self:
        if len(find_figures(self.figure)) != 1:
            raise ValueError(f"{self.figure!r} isn't one figure the statistic check reads")
        return self


class Book(_Model):
    title: str | None = Field(default=None, min_length=1, max_length=200)
    price: str | None = Field(default=None, max_length=40)
    price_approved: bool = False

    @model_validator(mode="after")
    def _priced(self) -> Self:
        if self.price_approved and not self.price:
            raise ValueError("an approved book price says which price")
        if self.price and [f.key[0] for f in find_figures(self.price)] != ["money"]:
            raise ValueError("the book price is one amount, e.g. $20")
        return self


class Episode(_Model):
    number: int = Field(ge=1, le=10_000)
    built: bool = False
    approved: bool = False
    published_on: tuple[str, ...] = Field(default=(), description="Channel aliases.")


class Email(_Model):
    mailing_address: str = Field(min_length=1, max_length=300)


class Limits(_Model):
    characters: int = Field(gt=0)
    hashtags: int = Field(ge=0)


DEFAULT_LIMITS: dict[Platform, Limits] = {
    "linkedin": Limits(characters=3000, hashtags=3),
    "tiktok": Limits(characters=2200, hashtags=5),
    "reels": Limits(characters=2200, hashtags=10),
    "youtube": Limits(characters=5000, hashtags=5),
}


class BufferConfig(_Model):
    enabled: bool = False
    api_key_env: str = Field(default="BUFFER_API_KEY", pattern=ENV_NAME)
    organization_id_env: str = Field(default="BUFFER_ORGANIZATION_ID", pattern=ENV_NAME)
    first_comments: bool = Field(
        default=True, description="false on a plan without them: he adds the comment by hand."
    )


class PostingFacts(_Model):
    version: Literal[1]
    channels: dict[str, Channel] = Field(min_length=1)
    author: Author
    statistics: tuple[Statistic, ...] = ()
    book: Book = Book()
    # A post with one of these words is a business offer: company channels only.
    business_terms: tuple[str, ...] = ()
    episodes: tuple[Episode, ...] = ()
    email: Email | None = None
    limits: dict[Platform, Limits] = Field(default_factory=dict)
    buffer: BufferConfig = BufferConfig()

    @model_validator(mode="after")
    def _consistent(self) -> Self:
        bad = [a for a in self.channels if not re.match(NAME_PATTERN, a)]
        if bad:
            raise ValueError(f"channel aliases are snake_case: {bad}")
        for alias, channel in self.channels.items():
            if channel.connector != "buffer":
                continue
            if not self.buffer.enabled:
                raise ValueError(f"channel {alias}: buffer is off ([buffer] enabled = false)")
            if not channel.channel_id_env:
                raise ValueError(f"channel {alias}: a buffer channel needs channel_id_env")
            if channel.platform == "email":
                raise ValueError(f"channel {alias}: buffer doesn't send email")
        numbers = [e.number for e in self.episodes]
        if len(numbers) != len(set(numbers)):
            raise ValueError("episode numbers are unique")
        unknown = {a for e in self.episodes for a in e.published_on} - set(self.channels)
        if unknown:
            raise ValueError(f"episodes published on unknown channels: {sorted(unknown)}")
        return self

    def channel(self, alias: str) -> Channel:
        try:
            return self.channels[alias]
        except KeyError:
            raise ScopeError(f"channel {alias!r} is not in the posting config") from None

    def connectors(self) -> dict[str, str]:
        """Channel alias → connector: the posting part of `ToolScope`, and what an agent that
        proposes posts is given."""
        return {alias: c.connector for alias, c in self.channels.items()}

    def limits_for(self, platform: Platform) -> Limits | None:
        return self.limits.get(platform) or DEFAULT_LIMITS.get(platform)


def load_posting_facts(path: Path | None = None) -> PostingFacts:
    """Load a posting config. No path = the public demo bundled with this package."""
    try:
        if path is None:
            raw = files("measured_ops").joinpath("config", DEMO_POSTING).read_text("utf-8")
        else:
            raw = path.read_text(encoding="utf-8")
        return PostingFacts.model_validate(tomllib.loads(raw))
    except (OSError, tomllib.TOMLDecodeError, ValueError) as exc:
        where = "the demo posting config" if path is None else f"posting config {path}"
        raise ToolConfigError(f"{where} is unusable: {exc}") from exc


def posting_facts_from_env(env: Mapping[str, str] | None = None) -> PostingFacts | None:
    """The config in force: `MEASURED_OPS_POSTING_CONFIG`, else the tools config's `[posting]`
    section. None when neither is set (no posting)."""
    from measured_ops.tools.config import tools_config_from_env

    values = os.environ if env is None else env
    raw = values.get(ENV_POSTING, "").strip()
    if raw:
        return load_posting_facts(Path(raw))
    config = tools_config_from_env(values)
    if config is None or config.posting is None:
        return None
    return load_posting_facts(Path(config.posting.config))
