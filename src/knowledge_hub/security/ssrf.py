"""SSRF-safe HTTP fetching.

Every TCP connection opened by :class:`SafeHttpClient` goes through :class:`PinnedNetworkBackend`,
which resolves the host name, rejects the connection when *any* resolved address is not a
public unicast address, and connects to the validated IP literal. TLS still verifies the
certificate against the original host name (httpcore passes it as SNI), so DNS pinning does
not weaken TLS. Because validation and connection use the same address, DNS rebinding
between "check" and "use" is impossible.

Redirects are followed manually so scheme/port/host are re-validated on every hop, and the
response body is streamed with a hard byte limit.
"""

from __future__ import annotations

import asyncio
import ipaddress
import logging
import socket
import ssl
from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urljoin, urlsplit

import certifi
import httpcore
import httpx

log = logging.getLogger(__name__)

IPAddress = ipaddress.IPv4Address | ipaddress.IPv6Address

# Ranges blocked in addition to Python's is_private/is_loopback/... classification.
_EXTRA_BLOCKED_NETWORKS = [
    ipaddress.ip_network(n)
    for n in (
        "0.0.0.0/8",  # "this" network
        "100.64.0.0/10",  # carrier-grade NAT (also used by Tailscale)
        "192.0.0.0/24",  # IETF protocol assignments
        "192.0.2.0/24",
        "198.51.100.0/24",
        "203.0.113.0/24",  # documentation
        "198.18.0.0/15",  # benchmarking
        "224.0.0.0/4",  # multicast
        "240.0.0.0/4",  # reserved
        "255.255.255.255/32",
        "64:ff9b::/96",  # NAT64 (can embed private IPv4)
        "64:ff9b:1::/48",
        "100::/64",  # discard
        "2001::/23",  # IETF protocol assignments (Teredo etc.)
        "2001:db8::/32",  # documentation
        "2002::/16",  # 6to4 (can embed private IPv4)
        "fc00::/7",  # unique local
        "fe80::/10",  # link local
        "ff00::/8",  # multicast
    )
]

# Host names that must never be fetched regardless of DNS.
_BLOCKED_HOSTNAMES = {
    "localhost",
    "metadata",
    "metadata.google.internal",
    "metadata.goog",
    "instance-data",
    "instance-data.ec2.internal",
    "kubernetes.default",
    "kubernetes.default.svc",
}
_BLOCKED_SUFFIXES = (
    ".localhost",
    ".local",
    ".localdomain",
    ".internal",
    ".intranet",
    ".lan",
    ".home",
    ".home.arpa",
    ".corp",
    ".private",
    ".svc",
    ".cluster.local",
)


class BlockedDestinationError(Exception):
    """The URL or one of its resolved addresses is not allowed."""


class FetchError(Exception):
    """The fetch failed for a reason that is safe to report to the user."""

    def __init__(self, message: str, *, retryable: bool = True) -> None:
        super().__init__(message)
        self.retryable = retryable


def is_public_ip(ip: IPAddress) -> bool:
    if isinstance(ip, ipaddress.IPv6Address):
        if ip.ipv4_mapped is not None:
            return is_public_ip(ip.ipv4_mapped)
        if ip.sixtofour is not None or ip.teredo is not None:
            return False
    if (
        ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_multicast
        or ip.is_reserved
        or ip.is_unspecified
        or not ip.is_global
    ):
        return False
    return not any(ip in net for net in _EXTRA_BLOCKED_NETWORKS)


def check_hostname(host: str) -> None:
    """Reject host names that are blocked by name (before any DNS lookup)."""
    name = host.rstrip(".").lower()
    if not name:
        raise BlockedDestinationError("empty host")
    if name in _BLOCKED_HOSTNAMES or name.endswith(_BLOCKED_SUFFIXES):
        raise BlockedDestinationError(f"host not allowed: {name}")
    # Single-label names resolve through local search domains (e.g. "postgres" in Docker).
    try:
        ip = ipaddress.ip_address(name.strip("[]"))
    except ValueError:
        if "." not in name:
            raise BlockedDestinationError(f"single-label host not allowed: {name}") from None
        # Numeric forms that some resolvers treat as IPs (e.g. "2130706433", "0x7f.1").
        if all(part.isdigit() or part.lower().startswith("0x") for part in name.split(".")):
            raise BlockedDestinationError(f"numeric host not allowed: {name}") from None
        return
    if not is_public_ip(ip):
        raise BlockedDestinationError(f"address not allowed: {ip}")


def validate_url(url: str, allowed_ports: Iterable[int] = (80, 443)) -> str:
    """Validate scheme, credentials, host and port of a URL. Returns the URL unchanged."""
    if len(url) > 4096:
        raise BlockedDestinationError("URL too long")
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https"):
        raise BlockedDestinationError(f"scheme not allowed: {parts.scheme or '(none)'}")
    if parts.username or parts.password:
        raise BlockedDestinationError("credentials in URL are not allowed")
    if not parts.hostname:
        raise BlockedDestinationError("URL has no host")
    try:
        port = parts.port or (443 if parts.scheme == "https" else 80)
    except ValueError as exc:
        raise BlockedDestinationError("invalid port") from exc
    if port not in set(allowed_ports):
        raise BlockedDestinationError(f"port not allowed: {port}")
    check_hostname(parts.hostname)
    return url


Resolver = Any  # callable: async (host, port) -> list[str]


async def system_resolve(host: str, port: int) -> list[str]:
    loop = asyncio.get_running_loop()
    infos = await loop.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    return list(dict.fromkeys(str(info[4][0]) for info in infos))


class PinnedNetworkBackend(httpcore.AsyncNetworkBackend):
    """Resolves, validates and pins the destination address of every connection."""

    def __init__(self, resolver: Resolver = system_resolve, inner: httpcore.AsyncNetworkBackend | None = None):
        self._resolver = resolver
        self._inner = inner or httpcore.AnyIOBackend()

    async def resolve_public(self, host: str, port: int) -> list[str]:
        check_hostname(host)
        try:
            literal = ipaddress.ip_address(host.strip("[]"))
        except ValueError:
            literal = None
        if literal is not None:
            return [str(literal)]
        try:
            addresses = await self._resolver(host, port)
        except OSError as exc:
            raise FetchError(f"DNS resolution failed for {host}") from exc
        if not addresses:
            raise FetchError(f"DNS resolution returned no addresses for {host}")
        for addr in addresses:
            ip = ipaddress.ip_address(addr.split("%", 1)[0])
            if not is_public_ip(ip):
                # Reject when ANY address is private: an attacker controls the record set.
                raise BlockedDestinationError(f"{host} resolves to a non-public address")
        return addresses

    async def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: float | None = None,  # noqa: ASYNC109 - httpcore interface
        local_address: str | None = None,
        socket_options: Iterable[Any] | None = None,
    ) -> httpcore.AsyncNetworkStream:
        addresses = await self.resolve_public(host, port)
        last_exc: Exception | None = None
        for addr in addresses:
            try:
                return await self._inner.connect_tcp(
                    addr, port, timeout=timeout, local_address=local_address, socket_options=socket_options
                )
            except (httpcore.ConnectError, httpcore.ConnectTimeout, OSError) as exc:
                last_exc = exc
        raise httpcore.ConnectError(f"could not connect to {host}") from last_exc

    async def connect_unix_socket(self, *args: Any, **kwargs: Any) -> httpcore.AsyncNetworkStream:
        raise BlockedDestinationError("unix sockets are not allowed")

    async def sleep(self, seconds: float) -> None:
        await self._inner.sleep(seconds)


class _PinnedTransport(httpx.AsyncHTTPTransport):
    def __init__(self, backend: httpcore.AsyncNetworkBackend, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        # Mozilla CA bundle (certifi), as httpx uses by default; verification is always on.
        ssl_context = ssl.create_default_context(cafile=certifi.where())
        self._pool = httpcore.AsyncConnectionPool(
            ssl_context=ssl_context,
            max_connections=20,
            max_keepalive_connections=5,
            keepalive_expiry=5.0,
            http1=True,
            http2=False,
            network_backend=backend,
        )


@dataclass
class FetchResult:
    url: str  # final URL after redirects
    status_code: int
    content_type: str
    charset: str | None
    body: bytes
    headers: dict[str, str]
    redirects: list[str] = field(default_factory=list)

    def text(self) -> str:
        for encoding in (self.charset, "utf-8"):
            if encoding:
                try:
                    return self.body.decode(encoding)
                except (LookupError, UnicodeDecodeError):
                    continue
        return self.body.decode("utf-8", errors="replace")


ALLOWED_CONTENT_TYPES = (
    "text/html",
    "application/xhtml+xml",
    "text/plain",
    "text/markdown",
    "application/pdf",
    "application/xml",
    "text/xml",
)


class SafeHttpClient:
    """HTTP client for untrusted URLs. Use :meth:`fetch` for documents and :meth:`raw` for the browser."""

    def __init__(
        self,
        *,
        user_agent: str,
        connect_timeout: float = 10.0,
        read_timeout: float = 20.0,
        total_timeout: float = 45.0,
        max_bytes: int = 15 * 1024 * 1024,
        max_redirects: int = 5,
        allowed_ports: Iterable[int] = (80, 443),
        resolver: Resolver = system_resolve,
        backend: httpcore.AsyncNetworkBackend | None = None,
    ) -> None:
        self.max_bytes = max_bytes
        self.max_redirects = max_redirects
        self.total_timeout = total_timeout
        self.allowed_ports = frozenset(allowed_ports)
        self.backend = PinnedNetworkBackend(resolver, inner=backend)
        timeout = httpx.Timeout(connect=connect_timeout, read=read_timeout, write=10.0, pool=10.0)
        self._client = httpx.AsyncClient(
            transport=_PinnedTransport(self.backend),
            timeout=timeout,
            follow_redirects=False,
            trust_env=False,  # never use proxy settings from the environment
            headers={
                "User-Agent": user_agent,
                "Accept": "text/html,application/xhtml+xml,application/pdf;q=0.9,text/plain;q=0.8,*/*;q=0.5",
                "Accept-Language": "en,es;q=0.8",
            },
        )

    async def aclose(self) -> None:
        await self._client.aclose()

    async def fetch(self, url: str, *, allowed_content_types: tuple[str, ...] = ALLOWED_CONTENT_TYPES) -> FetchResult:
        """Fetch a document, following validated redirects, with size and type limits."""
        try:
            return await asyncio.wait_for(self._fetch(url, allowed_content_types), timeout=self.total_timeout)
        except TimeoutError as exc:
            raise FetchError("download timed out") from exc

    async def raw(
        self,
        method: str,
        url: str,
        headers: dict[str, str] | None = None,
        body: bytes | None = None,
        max_bytes: int | None = None,
    ) -> FetchResult:
        """Single request without following redirects (used to serve browser requests)."""
        validate_url(url, self.allowed_ports)
        return await self._request(method, url, headers=headers, body=body, max_bytes=max_bytes or self.max_bytes)

    async def _fetch(self, url: str, allowed_types: tuple[str, ...]) -> FetchResult:
        redirects: list[str] = []
        current = url
        for _ in range(self.max_redirects + 1):
            validate_url(current, self.allowed_ports)
            result = await self._request("GET", current, max_bytes=self.max_bytes, allowed_types=allowed_types)
            if result.status_code in (301, 302, 303, 307, 308):
                location = result.headers.get("location")
                if not location:
                    raise FetchError(f"redirect without Location (HTTP {result.status_code})", retryable=False)
                redirects.append(current)
                current = urljoin(current, location)
                continue
            result.redirects = redirects
            if result.status_code >= 400:
                raise FetchError(
                    f"HTTP {result.status_code}",
                    retryable=result.status_code >= 500 or result.status_code in (408, 425, 429),
                )
            return result
        raise FetchError(f"too many redirects (> {self.max_redirects})", retryable=False)

    async def _request(
        self,
        method: str,
        url: str,
        *,
        max_bytes: int,
        headers: dict[str, str] | None = None,
        body: bytes | None = None,
        allowed_types: tuple[str, ...] | None = None,
    ) -> FetchResult:
        request = self._client.build_request(method, url, headers=headers, content=body)
        try:
            response = await self._client.send(request, stream=True)
        except BlockedDestinationError:
            raise
        except httpx.HTTPError as exc:
            cause = exc.__cause__ or exc.__context__
            while cause is not None:
                if isinstance(cause, BlockedDestinationError):
                    raise cause from None
                if isinstance(cause, FetchError):
                    raise cause from None
                cause = cause.__cause__ or cause.__context__
            raise FetchError(f"network error: {type(exc).__name__}") from exc
        try:
            content_type, charset = _parse_content_type(response.headers.get("content-type", ""))
            is_redirect = response.status_code in (301, 302, 303, 307, 308)
            if (
                allowed_types is not None
                and not is_redirect
                and response.status_code < 400
                and content_type
                and not content_type.startswith(allowed_types)
            ):
                raise FetchError(f"unsupported content type: {content_type}", retryable=False)
            declared = response.headers.get("content-length")
            if declared and declared.isdigit() and int(declared) > max_bytes:
                raise FetchError(f"document too large ({int(declared) // 1024} KiB)", retryable=False)
            chunks: list[bytes] = []
            size = 0
            if not is_redirect:
                async for chunk in response.aiter_bytes():
                    size += len(chunk)
                    if size > max_bytes:
                        raise FetchError(f"document too large (> {max_bytes // 1024} KiB)", retryable=False)
                    chunks.append(chunk)
            return FetchResult(
                url=str(response.url),
                status_code=response.status_code,
                content_type=content_type,
                charset=charset,
                body=b"".join(chunks),
                headers={k.lower(): v for k, v in response.headers.items()},
            )
        except httpx.HTTPError as exc:
            raise FetchError(f"network error while reading: {type(exc).__name__}") from exc
        finally:
            await response.aclose()


def _parse_content_type(value: str) -> tuple[str, str | None]:
    parts = [p.strip() for p in value.split(";")]
    mime = parts[0].lower() if parts else ""
    charset = None
    for p in parts[1:]:
        if p.lower().startswith("charset="):
            charset = p.split("=", 1)[1].strip("\"' ") or None
    return mime, charset
