"""The link checker never reaches a private address (ADR-0025). No network: a fake DNS and
a fake transport."""

from __future__ import annotations

import asyncio
from collections.abc import Callable

import httpx
import pytest

from measured_ops.posting.links import HttpLinkChecker, LinkResult, find_links, is_public

pytestmark = pytest.mark.anyio
PUBLIC = "93.184.216.34"


def _checker(
    answer: Callable[[httpx.Request], httpx.Response],
    dns: dict[str, list[str]] | None = None,
    timeout_s: float = 10.0,
) -> tuple[HttpLinkChecker, list[httpx.Request]]:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return answer(request)

    async def resolver(host: str) -> list[str]:
        return (dns or {}).get(host, [PUBLIC])

    transport = httpx.MockTransport(handler)
    return HttpLinkChecker(resolver=resolver, transport=transport, timeout_s=timeout_s), seen


@pytest.mark.parametrize(
    ("status", "expected"),
    [
        (200, "ok"),
        (204, "ok"),
        (401, "blocked"),
        (403, "blocked"),
        (429, "blocked"),
        (999, "blocked"),
        (404, "bad"),
        (410, "bad"),
        (500, "bad"),
    ],
)
async def test_status(status: int, expected: str) -> None:
    checker, seen = _checker(lambda _: httpx.Response(status))
    assert (await checker.check("https://example.com/a?b=c")).status == expected
    [request] = seen
    # connected to the address that was checked, for the name that was asked
    assert str(request.url) == f"https://{PUBLIC}/a?b=c"
    assert request.headers["host"] == "example.com"
    assert request.extensions["sni_hostname"] == "example.com"


@pytest.mark.parametrize(
    "url",
    [
        "http://example.com/",
        "ftp://example.com/",
        "www.example.com",
        "https://127.0.0.1/",
        "https://[::1]/",
        "https://2130706433/",
        "https://0x7f.1/",
        "https://localhost/",
        "https://user:pw@example.com/",
        "https://example.com:8443/",
        "https:///nothing",
    ],
)
async def test_a_url_that_isnt_plain_public_https_is_never_requested(url: str) -> None:
    checker, seen = _checker(lambda _: httpx.Response(200))
    assert (await checker.check(url)).status == "bad"
    assert seen == []


@pytest.mark.parametrize(
    "address",
    [
        "127.0.0.1",
        "10.0.0.8",
        "172.16.0.1",
        "192.168.1.1",
        "169.254.169.254",
        "100.64.0.1",
        "0.0.0.0",
        "224.0.0.1",
        "::1",
        "fe80::1",
        "fd00::1",
        "ff02::1",
        "::ffff:10.0.0.8",
        "64:ff9b::a00:8",
        "2002:a00:8::1",
        "not an address",
    ],
)
async def test_a_name_with_any_private_address_is_never_requested(address: str) -> None:
    assert not is_public(address)
    checker, seen = _checker(
        lambda _: httpx.Response(200), {"inside.example.com": [PUBLIC, address]}
    )
    result = await checker.check("https://inside.example.com/")
    assert result == LinkResult("bad", "its address isn't on the public internet")
    assert seen == []


def test_public_addresses() -> None:
    assert is_public(PUBLIC)
    assert is_public("2606:4700:4700::1111")


async def test_redirects_are_followed_and_checked_again() -> None:
    def answer(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/old":
            return httpx.Response(301, headers={"location": "/new"})
        return httpx.Response(200)

    checker, seen = _checker(answer)
    assert (await checker.check("https://example.com/old")).status == "ok"
    assert [r.url.path for r in seen] == ["/old", "/new"]


@pytest.mark.parametrize(
    "location",
    ["https://inside.example.com/", "http://example.com/", "https://169.254.169.254/latest"],
)
async def test_a_redirect_to_a_private_place_stops_there(location: str) -> None:
    checker, seen = _checker(
        lambda _: httpx.Response(302, headers={"location": location}),
        {"inside.example.com": ["10.0.0.8"]},
    )
    assert (await checker.check("https://example.com/")).status == "bad"
    assert len(seen) == 1


async def test_a_redirect_loop_ends() -> None:
    checker, seen = _checker(lambda _: httpx.Response(302, headers={"location": "/again"}))
    assert "too many" in (await checker.check("https://example.com/")).reason
    assert len(seen) == 6


async def test_unreachable_and_slow_sites_are_bad() -> None:
    def refuse(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("no")

    checker, _ = _checker(refuse)
    assert (await checker.check("https://example.com/")).status == "bad"

    async def never(host: str) -> list[str]:
        await asyncio.sleep(60)
        return []

    slow = HttpLinkChecker(resolver=never, timeout_s=0.01)
    assert (await slow.check("https://example.com/")).reason == "it didn't answer in time"

    async def no_such_name(host: str) -> list[str]:
        raise OSError("unknown host")

    assert (await HttpLinkChecker(resolver=no_such_name).check("https://nope.example.com/")) == (
        LinkResult("bad", "it can't be reached")
    )


def test_find_links_leaves_punctuation_out() -> None:
    text = (
        "See https://example.com/a. (https://example.com/b) and https://example.com/c_(d), "
        "« https://example.com/e », www.example.com/f, https://example.com/a!"
    )
    assert find_links(text) == [
        "https://example.com/a",
        "https://example.com/b",
        "https://example.com/c_(d)",
        "https://example.com/e",
        "www.example.com/f",
    ]
