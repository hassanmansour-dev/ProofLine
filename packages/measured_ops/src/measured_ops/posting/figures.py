"""Find the figures in a text, in a form two spellings of the same figure share (ADR-0025).

`35%`, `35 percent` and `35 pour cent` are one figure; so are `$1,200` and `1 200 $`. Pure.

Covered: percentages (digits or words), money, multipliers (`3x`, `3 times`), ratios
(`3 in 10`, `3 sur 10`, `8/10`, `2/3`), and large numbers (1,000 and up, `5k`, `2 million`; not a
year). Not covered, on purpose: small counts and durations (`3 agents`, `10 minutes`) and
plain decimals, which are usually versions. The human reads those.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from decimal import Decimal

_S = "[ \u00a0\u2009\u202f]"  # a space, or the no-break ones French uses
_NUM = rf"(?<![\w.,])(?:\d{{1,3}}(?:(?:,|{_S})\d{{3}})+(?![\d])(?:[.]\d+)?|\d+(?:[.,]\d+)?)"
_MAG = r"thousand|millions?|billions?|milliards?|mille"
_MAGNITUDE = {
    "k": 10**3,
    "thousand": 10**3,
    "mille": 10**3,
    "m": 10**6,
    "million": 10**6,
    "b": 10**9,
    "billion": 10**9,
    "milliard": 10**9,
}
_SCALE = rf"(?:(?P<short>[kKMB])(?!\w)|{_S}?(?P<long>{_MAG})\b)?"
_CURRENCY = {
    "$": "$",
    "€": "€",
    "£": "£",
    "usd": "$",
    "dollar": "$",
    "dollars": "$",
    "cad": "cad",
    "eur": "€",
    "euro": "€",
    "euros": "€",
}
_PERCENT = r"(?:%|percent\b|per[ -]cent\b|pct\b|pc\b|pour cent\b|percentage points?\b|points? de pourcentage\b)"

_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (  # the low end of a range: 70-80%, 70 to 80 percent
        "percent",
        re.compile(
            rf"(?P<n>{_NUM})(?={_S}?(?:[-\u2013]|\b(?:to|and|or|à|et|ou)\b){_S}?"
            rf"\d+(?:[.,]\d+)?(?:{_S}|-)?{_PERCENT})",
            re.I,
        ),
    ),
    ("percent", re.compile(rf"(?P<n>{_NUM})(?:{_S}|-)?{_PERCENT}", re.I)),
    (
        "percent_words",
        re.compile(r"\b(?P<w>[^\W\d_]+(?:-[^\W\d_]+)*)[ -](?:percent|per cent|pour cent)\b", re.I),
    ),
    ("money", re.compile(rf"(?P<c>[$€£]|\b(?:USD|CAD|EUR)\b){_S}?(?P<n>{_NUM}){_SCALE}")),
    (
        "money",
        re.compile(
            rf"(?P<n>{_NUM}){_SCALE}(?:{_S}de)?{_S}?"
            r"(?P<c>[$€£]|\b(?:USD|CAD|EUR|[Dd]ollars?|[Ee]uros?)\b)"
        ),
    ),
    (
        "times",
        re.compile(
            rf"(?P<n>{_NUM})(?:{_S}?[x\u00d7](?!\w)|(?:{_S}|-)?(?:times|fold|fois)\b(?!{_S}(?:a|per|par)\b))",
            re.I,
        ),
    ),
    (
        "ratio",
        re.compile(
            rf"(?P<n>{_NUM}){_S}(?:in|out of|of|sur){_S}(?P<d>(?!(?:19|20)\d\d\b)\d+)\b", re.I
        ),
    ),
    ("ratio", re.compile(r"(?<![\w./])(?P<n>\d+(?:[.,]\d+)?)/(?P<d>3|4|5|10|100)(?![\w/])")),
    ("number", re.compile(rf"(?P<n>{_NUM}){_SCALE}(?![\w])")),
)
_IGNORED = re.compile(r"https?://\S+|www\.\S+|(?<!\w)#\w+", re.I)
_YEARS = range(1900, 2101)


@dataclass(frozen=True)
class Figure:
    shown: str  # as written, for the note
    key: tuple[str, str]  # (kind, value): what two spellings of one figure share


def _value(raw: str) -> Decimal:
    text = re.sub(_S, "", raw)
    text = re.sub(r",(?=\d{3}(?:\D|$))", "", text)
    return Decimal(text.replace(",", "."))


def _plain(value: Decimal) -> str:
    return format(value.normalize(), "f")


def _key(kind: str, m: re.Match[str]) -> tuple[str, str] | None:
    groups = m.groupdict()
    if kind == "percent_words":
        return "percent", m["w"].casefold()
    value = _value(m["n"])
    scale = groups.get("short") or groups.get("long")
    if scale:
        value *= _MAGNITUDE[scale.casefold().removesuffix("s")]
    if kind == "money":
        return "money", _CURRENCY[m["c"].casefold()] + _plain(value)
    if kind == "ratio":
        return "ratio", f"{_plain(value)}/{m['d']}"
    if kind == "number":
        grouped = not m["n"].isdigit()
        if value < 1000 or (not scale and not grouped and int(value) in _YEARS):
            return None
    return kind, _plain(value)


def find_figures(text: str) -> list[Figure]:
    """The figures in `text`, in order, each part of the text read once."""
    left = _IGNORED.sub(lambda m: "\n" * len(m.group(0)), text)
    found: list[tuple[int, Figure]] = []
    for kind, pattern in _PATTERNS:
        for m in list(pattern.finditer(left)):
            key = _key(kind, m)
            if key is None:
                continue
            found.append((m.start(), Figure(m.group(0).strip(), key)))
            left = left[: m.start()] + "\n" * (m.end() - m.start()) + left[m.end() :]
    return [figure for _, figure in sorted(found, key=lambda f: f[0])]
