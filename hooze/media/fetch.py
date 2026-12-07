"""Download a file from someone else's website, safely (the website feed's photos).

Fetching a URL that an outsider chose is how a server gets tricked into reading its own private network ("SSRF"): a "photo" at
http://169.254.169.254/... or at a name that resolves to 10.0.0.5 would come from INSIDE our hosting. So:

  * https only, and the host name must resolve to PUBLIC internet addresses only (every address it resolves to is checked);
  * redirects are followed by hand, at most 3, and every hop is checked again;
  * the download stops at `max_bytes` and after `timeout` seconds;
  * the caller still checks the bytes themselves (hooze/media/processing.py decides what the file really is).

A name could in theory resolve to a public address when checked and a private one a moment later (DNS rebinding); the short timeout,
https (the certificate must match the name) and the content check make that impractical to use against us.
"""
from __future__ import annotations
import asyncio
import ipaddress
import socket
from typing import Awaitable, Callable, Optional
from urllib.parse import urljoin, urlparse

import httpx

Resolver = Callable[[str], Awaitable[list[str]]]


class FetchError(Exception):
    """`permanent`: the URL will never work as given (blocked, not found, too big); otherwise trying again later may succeed."""
    def __init__(self, message: str, *, permanent: bool):
        super().__init__(message)
        self.permanent = permanent


async def system_resolver(host: str) -> list[str]:
    infos = await asyncio.get_running_loop().getaddrinfo(host, 443, type=socket.SOCK_STREAM)
    return list(dict.fromkeys(i[4][0] for i in infos))


def _is_public_ip(addr: str) -> bool:
    try:
        ip = ipaddress.ip_address(addr.split("%", 1)[0])
    except ValueError:
        return False
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped:
        ip = ip.ipv4_mapped
    return ip.is_global and not ip.is_multicast


async def check_url(url: str, resolve: Resolver) -> None:
    p = urlparse(url)
    if p.scheme != "https":
        raise FetchError("only https:// links can be used", permanent=True)
    host = (p.hostname or "").rstrip(".").lower()
    if not host or p.username or p.password:
        raise FetchError("the link has no valid host", permanent=True)
    try:
        ipaddress.ip_address(host)
        addrs = [host]
    except ValueError:
        if "." not in host or host == "localhost" or host.endswith((".localhost", ".local", ".internal", ".lan", ".home", ".corp")):
            raise FetchError("the link points at a private address", permanent=True)
        try:
            addrs = await resolve(host)
        except Exception:
            raise FetchError(f"{host} could not be found", permanent=False)
    if not addrs or not all(_is_public_ip(a) for a in addrs):
        raise FetchError("the link points at a private address", permanent=True)


async def fetch_public(url: str, *, max_bytes: int, timeout: float = 20.0, transport: Optional[httpx.AsyncBaseTransport] = None,
                       resolve: Optional[Resolver] = None, max_redirects: int = 3) -> tuple[bytes, str]:
    """(bytes, content-type) of a public https URL, or FetchError with a message safe to show the agency's developer."""
    resolve = resolve or system_resolver
    async with httpx.AsyncClient(timeout=timeout, follow_redirects=False, transport=transport,
                                 headers={"user-agent": "HoozeListingsFeed/1.0 (+photo copy)", "accept": "image/*,video/mp4;q=0.9,*/*;q=0.1"}) as client:
        for _ in range(max_redirects + 1):
            await check_url(url, resolve)
            try:
                async with client.stream("GET", url) as r:
                    if r.status_code in (301, 302, 303, 307, 308):
                        loc = r.headers.get("location")
                        if not loc:
                            raise FetchError(f"redirect without a destination (HTTP {r.status_code})", permanent=True)
                        url = urljoin(url, loc)
                        continue
                    if r.status_code in (404, 410, 401, 403):
                        raise FetchError(f"the website answered HTTP {r.status_code}", permanent=True)
                    if r.status_code >= 400:
                        raise FetchError(f"the website answered HTTP {r.status_code}", permanent=r.status_code < 500 and r.status_code != 429)
                    declared = r.headers.get("content-length")
                    if declared and declared.isdigit() and int(declared) > max_bytes:
                        raise FetchError(f"the file is larger than {max_bytes // (1024 * 1024)} MB", permanent=True)
                    buf = bytearray()
                    async for chunk in r.aiter_bytes():
                        buf += chunk
                        if len(buf) > max_bytes:
                            raise FetchError(f"the file is larger than {max_bytes // (1024 * 1024)} MB", permanent=True)
                    return bytes(buf), r.headers.get("content-type", "")
            except FetchError:
                raise
            except httpx.TimeoutException:
                raise FetchError("the website took too long to send the file", permanent=False)
            except httpx.HTTPError as e:
                raise FetchError(f"could not download the file ({type(e).__name__})", permanent=False)
        raise FetchError("too many redirects", permanent=True)
