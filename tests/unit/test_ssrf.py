"""SSRF protection: address classification, URL validation, DNS pinning, redirects and limits."""

from __future__ import annotations

import ipaddress

import pytest

from knowledge_hub.security.ssrf import (
    BlockedDestinationError,
    FetchError,
    PinnedNetworkBackend,
    check_hostname,
    is_public_ip,
    validate_url,
)
from tests.conftest import PUBLIC_IP, WebServer, make_client


@pytest.mark.parametrize(
    "address",
    [
        "127.0.0.1",
        "127.255.255.254",
        "10.0.0.1",
        "172.16.5.4",
        "192.168.1.10",
        "169.254.169.254",
        "169.254.170.2",
        "100.64.0.1",
        "100.100.100.200",
        "0.0.0.0",
        "224.0.0.1",
        "255.255.255.255",
        "192.0.0.170",
        "198.18.0.1",
        "192.0.2.1",
        "::1",
        "::",
        "fe80::1",
        "fc00::1",
        "fd12:3456::1",
        "::ffff:127.0.0.1",
        "::ffff:10.0.0.1",
        "::ffff:169.254.169.254",
        "64:ff9b::a00:1",
        "2002:a00:1::1",
        "2001:db8::1",
        "ff02::1",
        "fd00:ec2::254",
    ],
)
def test_non_public_addresses_are_blocked(address: str) -> None:
    assert not is_public_ip(ipaddress.ip_address(address))


@pytest.mark.parametrize("address", ["93.184.215.14", "1.1.1.1", "8.8.8.8", "2606:4700:4700::1111", "::ffff:8.8.8.8"])
def test_public_addresses_are_allowed(address: str) -> None:
    assert is_public_ip(ipaddress.ip_address(address))


@pytest.mark.parametrize(
    "url",
    [
        "file:///etc/passwd",
        "ftp://example.org/x",
        "gopher://example.org",
        "javascript:alert(1)",
        "http://localhost/",
        "http://LOCALHOST:80/",
        "http://foo.localhost/",
        "http://127.0.0.1/",
        "http://[::1]/",
        "http://169.254.169.254/latest/meta-data/",
        "http://metadata.google.internal/",
        "http://metadata/",
        "http://postgres:5432/",
        "http://postgres/",
        "http://router.lan/",
        "http://nas.local/",
        "http://printer.home.arpa/",
        "http://2130706433/",
        "http://0x7f.0x0.0x0.0x1/",
        "http://0177.0.0.1/",
        "http://user:pass@example.org/",
        "http://example.org:22/",
        "http://example.org:5432/",
        "https://example.org:8443/",
        "http://[fd00::1]/",
        "http://[::ffff:127.0.0.1]/",
        "http://10.0.0.1:443/",
        "http:///nohost",
        "",
        "http://" + "a" * 5000 + ".org/",
    ],
)
def test_validate_url_rejects(url: str) -> None:
    with pytest.raises(BlockedDestinationError):
        validate_url(url)


@pytest.mark.parametrize("url", ["https://example.org/a?b=1", "http://news.example.org:80/x", "https://1.1.1.1/"])
def test_validate_url_accepts(url: str) -> None:
    assert validate_url(url) == url


def test_check_hostname_blocks_single_label() -> None:
    with pytest.raises(BlockedDestinationError):
        check_hostname("knowledge-hub")


class RecordingBackend:
    def __init__(self) -> None:
        self.calls: list[str] = []

    async def connect_tcp(self, host: str, port: int, **kwargs: object) -> object:
        self.calls.append(host)
        raise AssertionError("must not connect")

    async def sleep(self, seconds: float) -> None:
        return None


@pytest.mark.parametrize(
    "host",
    [
        "private.example.org",
        "mixed.example.org",
        "metadata.example.org",
        "v6-private.example.org",
        "v6-mapped.example.org",
    ],
)
async def test_resolution_to_private_address_is_blocked_before_connecting(host: str) -> None:
    from tests.conftest import fake_resolve

    inner = RecordingBackend()
    backend = PinnedNetworkBackend(fake_resolve, inner=inner)  # type: ignore[arg-type]
    with pytest.raises(BlockedDestinationError):
        await backend.connect_tcp(host, 80)
    assert inner.calls == []


async def test_connection_is_pinned_to_the_validated_address(web: WebServer) -> None:
    """DNS rebinding: the resolver is asked once per connection and the validated IP is used."""
    answers = iter([[PUBLIC_IP], ["127.0.0.1"], ["127.0.0.1"]])
    lookups: list[str] = []

    async def rebinding_resolver(host: str, port: int) -> list[str]:
        lookups.append(host)
        return next(answers)

    from knowledge_hub.security.ssrf import SafeHttpClient
    from tests.conftest import LoopbackBackend

    web.add("/a", "hello world", content_type="text/plain")
    inner = LoopbackBackend(web.port)
    client = SafeHttpClient(user_agent="t", resolver=rebinding_resolver, backend=inner)
    result = await client.fetch("http://news.example.org/a")
    assert result.body == b"hello world"
    assert inner.connected_to == [(PUBLIC_IP, 80)]
    assert lookups == ["news.example.org"]
    await client.aclose()


async def test_fetch_ok_and_metadata(web: WebServer) -> None:
    web.add("/doc", "<html><body>hi</body></html>")
    client, backend = make_client(web)
    result = await client.fetch("http://news.example.org/doc")
    assert result.status_code == 200 and result.content_type == "text/html" and result.charset == "utf-8"
    assert backend.connected_to == [(PUBLIC_IP, 80)]
    await client.aclose()


async def test_redirect_to_private_ip_is_blocked(web: WebServer) -> None:
    web.add("/r", "", status=302, headers={"Location": "http://127.0.0.1/admin"})
    client, backend = make_client(web)
    with pytest.raises(BlockedDestinationError):
        await client.fetch("http://news.example.org/r")
    assert len(backend.connected_to) == 1  # only the first, public hop
    await client.aclose()


async def test_redirect_to_host_resolving_privately_is_blocked(web: WebServer) -> None:
    web.add("/r", "", status=301, headers={"Location": "http://private.example.org/secret"})
    client, backend = make_client(web)
    with pytest.raises(BlockedDestinationError):
        await client.fetch("http://news.example.org/r")
    assert len(backend.connected_to) == 1
    await client.aclose()


async def test_redirect_to_metadata_endpoint_is_blocked(web: WebServer) -> None:
    web.add("/r", "", status=307, headers={"Location": "http://169.254.169.254/latest/meta-data/iam/"})
    client, _ = make_client(web)
    with pytest.raises(BlockedDestinationError):
        await client.fetch("http://news.example.org/r")
    await client.aclose()


async def test_redirect_to_other_scheme_is_blocked(web: WebServer) -> None:
    web.add("/r", "", status=302, headers={"Location": "file:///etc/passwd"})
    client, _ = make_client(web)
    with pytest.raises(BlockedDestinationError):
        await client.fetch("http://news.example.org/r")
    await client.aclose()


async def test_public_redirects_are_followed_and_recorded(web: WebServer) -> None:
    web.add("/old", "", status=301, headers={"Location": "/new"})
    web.add("/new", "final", content_type="text/plain")
    client, _ = make_client(web)
    result = await client.fetch("http://news.example.org/old")
    assert result.body == b"final" and result.redirects == ["http://news.example.org/old"]
    await client.aclose()


async def test_redirect_loop_is_bounded(web: WebServer) -> None:
    web.add("/loop", "", status=302, headers={"Location": "/loop"})
    client, _ = make_client(web, max_redirects=3)
    with pytest.raises(FetchError, match="too many redirects") as info:
        await client.fetch("http://news.example.org/loop")
    assert info.value.retryable is False
    assert len(web.requests) == 4
    await client.aclose()


async def test_declared_size_limit(web: WebServer) -> None:
    web.add("/big", b"x" * 5000)
    client, _ = make_client(web, max_bytes=1000)
    with pytest.raises(FetchError, match="too large"):
        await client.fetch("http://news.example.org/big")
    await client.aclose()


async def test_streamed_size_limit_without_content_length(web: WebServer) -> None:
    web.add("/big", b"x" * 200_000, omit_length=True)
    client, _ = make_client(web, max_bytes=1000)
    with pytest.raises(FetchError, match="too large") as info:
        await client.fetch("http://news.example.org/big")
    assert info.value.retryable is False
    await client.aclose()


async def test_content_type_is_validated(web: WebServer) -> None:
    web.add("/bin", b"\x00\x01", content_type="application/octet-stream")
    client, _ = make_client(web)
    with pytest.raises(FetchError, match="unsupported content type"):
        await client.fetch("http://news.example.org/bin")
    await client.aclose()


async def test_http_errors_carry_retry_decision(web: WebServer) -> None:
    web.add("/gone", "gone", status=410, content_type="text/plain")
    web.add("/busy", "busy", status=503, content_type="text/plain")
    client, _ = make_client(web)
    with pytest.raises(FetchError) as gone:
        await client.fetch("http://news.example.org/gone")
    with pytest.raises(FetchError) as busy:
        await client.fetch("http://news.example.org/busy")
    assert gone.value.retryable is False and busy.value.retryable is True
    await client.aclose()


async def test_unresolvable_host_is_a_retryable_fetch_error(web: WebServer) -> None:
    client, _ = make_client(web)
    with pytest.raises(FetchError, match="DNS"):
        await client.fetch("http://does-not-exist.example.org/")
    await client.aclose()


async def test_proxy_environment_is_ignored(web: WebServer, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:9")
    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:9")
    web.add("/p", "ok", content_type="text/plain")
    client, _ = make_client(web)
    assert (await client.fetch("http://news.example.org/p")).body == b"ok"
    await client.aclose()


async def test_raw_requests_are_validated(web: WebServer) -> None:
    client, _ = make_client(web)
    with pytest.raises(BlockedDestinationError):
        await client.raw("GET", "http://169.254.169.254/latest/meta-data/")
    with pytest.raises(BlockedDestinationError):
        await client.raw("GET", "http://private.example.org/")
    await client.aclose()


async def test_unix_sockets_are_refused() -> None:
    backend = PinnedNetworkBackend()
    with pytest.raises(BlockedDestinationError):
        await backend.connect_unix_socket("/var/run/docker.sock")
