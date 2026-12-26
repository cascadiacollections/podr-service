"""The container only fetches public addresses, on every redirect hop."""

import asyncio
import ipaddress
import ssl

import httpx
import pytest

import container_src.main as container
from container_src.egress import BlockedDestination, PublicOnlyTransport, is_public
from container_src.main import app

FEED_XML = b"<rss><channel><title>T</title><item><guid>1</guid></item></channel></rss>"
PUBLIC = "93.184.215.14"

BLOCKED = {
    "loopback v4": "127.0.0.1",
    "loopback v4 range": "127.8.9.10",
    "loopback v6": "::1",
    "rfc1918 10/8": "10.1.2.3",
    "rfc1918 172.16/12": "172.20.0.1",
    "rfc1918 192.168/16": "192.168.1.1",
    "unique local fc00::/7": "fd12:3456::1",
    "link-local metadata": "169.254.169.254",
    "link-local v6": "fe80::1",
    "cgnat 100.64/10": "100.64.0.1",
    "multicast v4": "224.0.0.1",
    "multicast v4 global scope": "239.1.1.1",
    "multicast v6": "ff02::1",
    "unspecified v4": "0.0.0.0",
    "unspecified v6": "::",
    "reserved 240/4": "240.0.0.1",
    "broadcast": "255.255.255.255",
    "documentation": "192.0.2.1",
    "ipv4-mapped loopback": "::ffff:127.0.0.1",
    "ipv4-mapped metadata": "::ffff:169.254.169.254",
    "nat64 loopback": "64:ff9b::7f00:1",
    "ipv4-compatible loopback": "::127.0.0.1",
    "siit loopback": "::ffff:0:127.0.0.1",
    "site-local fec0::/10": "fec0::1",
}


@pytest.mark.parametrize("address", BLOCKED.values(), ids=BLOCKED.keys())
def test_non_public_addresses_are_rejected(address):
    assert not is_public(ipaddress.ip_address(address))


@pytest.mark.parametrize("address", [PUBLIC, "8.8.8.8", "2606:4700:4700::1111", "::ffff:8.8.8.8"])
def test_public_addresses_are_allowed(address):
    assert is_public(ipaddress.ip_address(address))


def guarded_client(handler, dns):
    async def resolver(host, port):
        if host not in dns:
            raise OSError("no such host")
        return dns[host]

    transport = PublicOnlyTransport(httpx.MockTransport(handler), resolver)
    upstream = httpx.AsyncClient(transport=transport, follow_redirects=True)
    app.state.client = upstream
    client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://container")
    return upstream, client


def feed_host(request):
    return httpx.Response(200, content=FEED_XML)


async def test_public_feed_is_fetched_from_the_address_that_was_checked():
    seen = []

    def handler(request):
        seen.append(request)
        return feed_host(request)

    upstream, client = guarded_client(handler, {"feeds.example.com": ["2606:4700::1", PUBLIC]})
    async with upstream, client:
        response = await client.get("/feed", params={"url": "https://feeds.example.com/x.xml"})

    assert response.status_code == 200
    assert response.json()["items"][0]["guid"] == "1"
    assert response.json()["feed"]["url"] == "https://feeds.example.com/x.xml"
    (request,) = seen
    # Pinned to the validated address (IPv4 preferred), still addressed to the host.
    assert request.url.host == PUBLIC
    assert request.headers["host"] == "feeds.example.com"
    assert request.extensions["sni_hostname"] == "feeds.example.com"


@pytest.mark.parametrize("address", BLOCKED.values(), ids=BLOCKED.keys())
async def test_feed_to_a_host_resolving_to_a_blocked_address_is_400(address):
    handler_calls = []
    upstream, client = guarded_client(handler_calls.append, {"evil.example": [address]})
    async with upstream, client:
        response = await client.get("/feed", params={"url": "http://evil.example/feed"})

    assert response.status_code == 400
    assert response.json() == {"status": "error", "message": "URL is not allowed"}
    assert handler_calls == []


@pytest.mark.parametrize(
    "url", ["http://127.0.0.1:8080/", "http://[::1]/", "http://169.254.169.254/"]
)
async def test_ip_literals_are_checked_without_dns(url):
    upstream, client = guarded_client(feed_host, {})
    async with upstream, client:
        response = await client.get("/feed", params={"url": url})
    assert response.status_code == 400


async def test_one_private_answer_among_public_ones_is_rejected():
    upstream, client = guarded_client(feed_host, {"mixed.example": [PUBLIC, "10.0.0.5"]})
    async with upstream, client:
        response = await client.get("/feed", params={"url": "https://mixed.example/feed"})
    assert response.status_code == 400


@pytest.mark.parametrize("status", [301, 302, 307, 308])
async def test_redirect_to_a_private_address_is_rejected(status):
    seen = []

    def handler(request):
        seen.append(request)
        return httpx.Response(status, headers={"location": "http://internal.example/admin"})

    dns = {"feeds.example.com": [PUBLIC], "internal.example": ["192.168.0.10"]}
    upstream, client = guarded_client(handler, dns)
    async with upstream, client:
        response = await client.get("/feed", params={"url": "https://feeds.example.com/x.xml"})

    assert response.status_code == 400
    assert response.json()["message"] == "URL is not allowed"
    assert [r.headers["host"] for r in seen] == ["feeds.example.com"]


async def test_redirect_to_a_private_ip_literal_is_rejected():
    def handler(request):
        return httpx.Response(302, headers={"location": "http://169.254.169.254/latest/"})

    upstream, client = guarded_client(handler, {"feeds.example.com": [PUBLIC]})
    async with upstream, client:
        response = await client.get("/feed", params={"url": "https://feeds.example.com/x.xml"})
    assert response.status_code == 400


async def test_public_redirect_still_works_and_keeps_hostnames():
    def handler(request):
        if request.headers["host"] == "old.example":
            return httpx.Response(301, headers={"location": "https://new.example/feed.xml"})
        return feed_host(request)

    dns = {"old.example": [PUBLIC], "new.example": ["8.8.8.8"]}
    upstream, client = guarded_client(handler, dns)
    async with upstream, client:
        response = await client.get("/feed", params={"url": "https://old.example/feed.xml"})

    assert response.status_code == 200
    assert response.json()["feed"]["redirectedUrl"] == "https://new.example/feed.xml"


async def test_unresolvable_host_is_a_502_not_a_400():
    upstream, client = guarded_client(feed_host, {})
    async with upstream, client:
        response = await client.get("/feed", params={"url": "https://nowhere.example/feed"})
    assert response.status_code == 502


# getaddrinfo IDNA-encodes the name and raises UnicodeError, not OSError, for an
# empty label or one over 63 characters; that escaped as a 500.
@pytest.mark.parametrize("host", ["a" * 64 + ".example", "...", "feeds..example"])
async def test_host_dns_cannot_encode_is_a_502(host):
    transport = PublicOnlyTransport(httpx.MockTransport(feed_host))
    app.state.client = httpx.AsyncClient(transport=transport, follow_redirects=True)
    client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://container")
    async with app.state.client, client:
        response = await client.get("/feed", params={"url": f"https://{host}/feed"})
        assert response.status_code == 502
        assert response.json()["message"] == "Could not download the feed"
        response = await client.get("/", params={"url": f"https://{host}/"})
        assert response.status_code == 502


# Reading httpx.URL.host decodes punycode, and the idna package's IDNAError (a
# UnicodeError, not httpx.InvalidURL) escaped both routes as a 500.
@pytest.mark.parametrize("host", ["xn--a.example", "xn--zz.example", "xn--_"])
async def test_host_that_is_not_valid_punycode_is_a_400(host):
    upstream, client = guarded_client(feed_host, {})
    async with upstream, client:
        response = await client.get("/feed", params={"url": f"https://{host}/feed"})
        assert response.status_code == 400
        assert response.json()["message"] == "Invalid feed URL"
        response = await client.get("/", params={"url": f"https://{host}/"})
        assert response.status_code == 400


async def test_redirect_to_a_host_that_is_not_valid_punycode_is_a_502():
    def handler(request):
        if request.url.path == "/moved":
            return httpx.Response(302, headers={"Location": "https://xn--a.example/feed"})
        return feed_host(request)

    upstream, client = guarded_client(handler, {"feeds.example.com": [PUBLIC]})
    async with upstream, client:
        response = await client.get("/feed", params={"url": "https://feeds.example.com/moved"})
        assert response.status_code == 502
        assert response.json()["message"] == "Could not download the feed"
        response = await client.get("/", params={"url": "https://feeds.example.com/moved"})
        assert response.status_code == 502


async def test_proxy_route_rejects_private_destinations():
    upstream, client = guarded_client(feed_host, {"internal.example": ["10.0.0.1"]})
    async with upstream, client:
        response = await client.get("/", params={"url": "http://internal.example/"})
        assert response.status_code == 400
        assert response.text == "URL is not allowed"
        response = await client.get("/", params={"url": "http://[::ffff:127.0.0.1]:8080/"})
        assert response.status_code == 400


async def test_feed_download_has_a_total_deadline(monkeypatch):
    monkeypatch.setattr(container, "FEED_DEADLINE", 0.05)

    async def hang(request):
        await asyncio.sleep(5)
        return feed_host(request)

    upstream, client = guarded_client(hang, {"slow.example": [PUBLIC]})
    async with upstream, client:
        response = await client.get("/feed", params={"url": "https://slow.example/feed"})
    assert response.status_code == 502
    assert response.json()["message"] == "Could not download the feed"


async def test_transport_rejects_non_http_schemes():
    transport = PublicOnlyTransport(httpx.MockTransport(feed_host))
    with pytest.raises(BlockedDestination):
        await transport.handle_async_request(httpx.Request("GET", "ftp://example.com/"))


@pytest.mark.parametrize(
    ("url", "expected_host"),
    [
        ("https://straße.example/feed", "xn--strae-oqa.example"),
        ("https://xn--strae-oqa.example/feed", "xn--strae-oqa.example"),
        ("https://βόλος.example/feed", "xn--nxasmm1c.example"),
    ],
)
async def test_idna2008_hosts_resolve_and_verify_tls_with_ascii_wire_host(url, expected_host):
    resolved_hosts: list[str] = []
    seen_requests: list[httpx.Request] = []

    async def resolver(host: str, port: int) -> list[str]:
        resolved_hosts.append(host)
        return [PUBLIC]

    def handler(request: httpx.Request) -> httpx.Response:
        seen_requests.append(request)
        return feed_host(request)

    transport = PublicOnlyTransport(httpx.MockTransport(handler), resolver)
    async with httpx.AsyncClient(transport=transport) as client:
        response = await client.get(url)

    assert response.status_code == 200
    assert resolved_hosts == [expected_host]
    (pinned,) = seen_requests
    assert pinned.headers["host"] == expected_host
    assert pinned.extensions["sni_hostname"] == expected_host
    # Verify Python's ssl layer keeps the IDNA2008 A-label rather than remapping via IDNA2003.
    ctx = ssl.create_default_context()
    ssl_obj = ctx.wrap_bio(
        ssl.MemoryBIO(), ssl.MemoryBIO(), server_hostname=pinned.extensions["sni_hostname"]
    )
    assert ssl_obj.server_hostname == expected_host


async def test_https_hosts_sharing_an_ip_do_not_reuse_each_others_tls_session():
    import httpcore

    tls_handshakes: list[tuple[str, str | None]] = []
    sent_requests: list[tuple[str | None, str]] = []

    class RecordingStream(httpcore.AsyncNetworkStream):
        def __init__(self, host: str):
            self.host = host
            self.sni: str | None = None

        async def read(self, max_bytes: int, timeout: float | None = None) -> bytes:  # noqa: ASYNC109
            return b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\nok"

        async def write(self, buffer: bytes, timeout: float | None = None) -> None:  # noqa: ASYNC109
            if not buffer:
                return
            for line in buffer.decode("latin-1").splitlines():
                if line.lower().startswith("host:"):
                    sent_requests.append((self.sni, line.split(":", 1)[1].strip()))

        async def aclose(self) -> None:
            pass

        async def start_tls(
            self,
            ssl_context: ssl.SSLContext,
            server_hostname: str | None = None,
            timeout: float | None = None,  # noqa: ASYNC109
        ) -> httpcore.AsyncNetworkStream:
            self.sni = server_hostname
            tls_handshakes.append((self.host, server_hostname))
            return self

        def get_extra_info(self, info: str) -> object:
            return None

    class RecordingBackend(httpcore.AsyncNetworkBackend):
        async def connect_tcp(
            self,
            host: str,
            port: int,
            timeout: float | None = None,  # noqa: ASYNC109
            local_address: str | None = None,
            socket_options: object = None,
        ) -> httpcore.AsyncNetworkStream:
            return RecordingStream(host)

    async def resolver(host: str, port: int) -> list[str]:
        return [PUBLIC]

    inner = httpx.AsyncHTTPTransport()
    inner._pool = httpcore.AsyncConnectionPool(network_backend=RecordingBackend())
    transport = PublicOnlyTransport(inner, resolver)

    async with httpx.AsyncClient(transport=transport) as client:
        first = await client.get("https://show-a.example/feed")
        second = await client.get("https://show-b.example/feed")

    assert first.status_code == 200
    assert second.status_code == 200
    assert tls_handshakes == [(PUBLIC, "show-a.example"), (PUBLIC, "show-b.example")]
    assert sent_requests == [
        ("show-a.example", "show-a.example"),
        ("show-b.example", "show-b.example"),
    ]


async def trickling_server(head: bytes, drip: bytes):
    """A local HTTP server that sends ``head`` and then ``drip`` every 20 ms, forever."""

    async def serve(reader, writer):
        await reader.readuntil(b"\r\n\r\n")
        writer.write(head)
        try:
            while True:
                await writer.drain()
                await asyncio.sleep(0.02)
                writer.write(drip)
        except (ConnectionError, asyncio.CancelledError):
            pass
        finally:
            writer.close()

    server = await asyncio.start_server(serve, "127.0.0.1", 0)
    return server, server.sockets[0].getsockname()[1]


@pytest.mark.parametrize(
    ("head", "drip"),
    [
        # Headers that never end.
        (b"HTTP/1.1 200 OK\r\nX-Slow: ", b"a"),
        # A chunked body that never ends.
        (b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n", b"1\r\n{\r\n"),
    ],
)
async def test_proxy_route_has_a_total_deadline(monkeypatch, head, drip):
    # Each read arrived well within the 30 s read timeout, so the request was
    # held open for as long as the host kept trickling.
    monkeypatch.setattr(container, "PROXY_DEADLINE", 0.3)
    server, port = await trickling_server(head, drip)
    async with server, httpx.AsyncClient(timeout=container.UPSTREAM_TIMEOUT) as upstream:
        container.app.state.client = upstream
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=container.app), base_url="http://container"
        ) as client:
            async with asyncio.timeout(5):
                try:
                    response = await client.get("/", params={"url": f"http://127.0.0.1:{port}/"})
                except TimeoutError:
                    return  # The body was cut off part way, as a broken upstream is.
            assert response.status_code == 502
