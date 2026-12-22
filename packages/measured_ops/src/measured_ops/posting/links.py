"""Does a link answer? (ADR-0025). The one check that touches the network.

The address comes from a draft, so it is untrusted: this must never become a way to reach
the machine's own network. `HttpLinkChecker`:
- takes https on port 443 with a host name only: no IP address, no user name or password;
- resolves the name itself and refuses it if **any** address isn't public (private, loopback,
  link-local, multicast, reserved, and IPv4 addresses wrapped in IPv6);
- connects to the address it checked, not to the name, so a second DNS answer can't swap it;
- follows at most 5 redirects itself, and each one goes through the same rules;
- reads no body, sends no cookie, uses no proxy, and stops after 10 seconds in total.

Any status below 400 passes. 401, 403, 429 and 999 mean a site that answers but refuses
automated visits (LinkedIn does): `blocked`, a warning, for the human to open.
"""

from __future__ import annotations

import asyncio
import ipaddress
import re
import socket
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Literal, Protocol
from urllib.parse import urljoin, urlsplit

import httpx

MAX_REDIRECTS = 5
_TRAILING = ".,;:!?'\u2019*_"
REFUSES_ROBOTS = frozenset({401, 403, 429, 999})
_LINK = re.compile(r"(?:https?://|\bwww\.)[^\s<>\"“”«»]+", re.I)
_HOST = re.compile(
    r"^(?=.{4,253}$)(?:[a-z0-9_](?:[a-z0-9_-]{0,61}[a-z0-9])?\.)+[a-z][a-z0-9-]*[a-z0-9]$"
)
_NAT64 = ipaddress.ip_network("64:ff9b::/96")


@dataclass(frozen=True)
class LinkResult:
    status: Literal["ok", "blocked", "bad"]
    reason: str = ""  # plain words, never the page's content


class LinkChecker(Protocol):
    async def check(self, url: str) -> LinkResult: ...


Resolver = Callable[[str], Awaitable[list[str]]]


def find_links(text: str) -> list[str]:
    """The links in `text`, each once, without the punctuation that follows them."""
    links: list[str] = []
    for match in _LINK.finditer(text):
        url = match.group(0).rstrip(_TRAILING)
        while url.endswith((")", "]")):
            opener = "(" if url[-1] == ")" else "["
            if url.count(opener) >= url.count(url[-1]):
                break
            url = url[:-1].rstrip(_TRAILING)
        links.append(url)
    return list(dict.fromkeys(links))


def is_public(address: str) -> bool:
    try:
        ip = ipaddress.ip_address(address.split("%", 1)[0])
    except ValueError:
        return False
    if isinstance(ip, ipaddress.IPv6Address):
        inner = ip.ipv4_mapped or ip.sixtofour or (ip.teredo[1] if ip.teredo else None)
        if ip in _NAT64:
            inner = ipaddress.IPv4Address(int(ip) & 0xFFFFFFFF)
        if inner is not None:
            return is_public(str(inner))
    return ip.is_global and not ip.is_multicast and not ip.is_reserved


async def resolve(host: str) -> list[str]:
    infos = await asyncio.get_running_loop().getaddrinfo(host, 443, type=socket.SOCK_STREAM)
    return list(dict.fromkeys(str(info[4][0]) for info in infos))


class HttpLinkChecker:
    def __init__(
        self,
        *,
        resolver: Resolver = resolve,
        transport: httpx.AsyncBaseTransport | None = None,
        timeout_s: float = 10.0,
    ) -> None:
        self._resolve = resolver
        self._transport = transport
        self._timeout_s = timeout_s

    async def check(self, url: str) -> LinkResult:
        try:
            async with asyncio.timeout(self._timeout_s):
                return await self._follow(url)
        except (TimeoutError, httpx.TimeoutException):
            return LinkResult("bad", "it didn't answer in time")
        except (OSError, UnicodeError, ValueError, httpx.HTTPError, httpx.InvalidURL):
            return LinkResult("bad", "it can't be reached")

    async def _follow(self, url: str) -> LinkResult:
        # trust_env=False: a proxy from the environment would connect for us, unchecked
        async with httpx.AsyncClient(
            transport=self._transport, trust_env=False, follow_redirects=False, timeout=5.0
        ) as client:
            for _ in range(MAX_REDIRECTS + 1):
                status, location, refused = await self._visit(client, url)
                if refused:
                    return LinkResult("bad", refused)
                if location is not None:
                    url = urljoin(url, location)
                    continue
                if status in REFUSES_ROBOTS:
                    return LinkResult("blocked", "the site refuses automated visits")
                if status >= 400:
                    return LinkResult("bad", f"it answers with an error ({status})")
                return LinkResult("ok")
        return LinkResult("bad", "it redirects too many times")

    async def _visit(self, client: httpx.AsyncClient, url: str) -> tuple[int, str | None, str]:
        parts = urlsplit(url)
        host = (parts.hostname or "").encode("idna").decode().lower()
        if parts.scheme != "https":
            return 0, None, "it isn't https"
        if (
            parts.username is not None
            or parts.password is not None
            or parts.port not in (None, 443)
        ):
            return 0, None, "it has a user name or an unusual port"
        if not _HOST.match(host):
            return 0, None, "its address isn't a public site name"
        addresses = await self._resolve(host)
        if not addresses or not all(is_public(a) for a in addresses):
            return 0, None, "its address isn't on the public internet"
        ip = addresses[0]
        pinned = f"https://{f'[{ip}]' if ':' in ip else ip}{parts.path or '/'}"
        if parts.query:
            pinned += f"?{parts.query}"
        request = client.build_request(
            "GET",
            pinned,
            headers={"Host": host, "User-Agent": "link-check/1.0", "Accept": "*/*"},
            extensions={"sni_hostname": host},  # TLS: the certificate is checked for the name
        )
        response = await client.send(request, stream=True)
        try:
            client.cookies.clear()
            location = response.headers.get("location") if response.is_redirect else None
            return response.status_code, location, ""
        finally:
            await response.aclose()
