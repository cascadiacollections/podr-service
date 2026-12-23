"""The container only fetches public addresses, on every redirect hop."""

import asyncio
import ipaddress
import ssl
import subprocess

import httpx
import pytest

import container_src.egress as egress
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


@pytest.mark.parametrize(
    "url",
    [
        "https://straße.example/x.xml",
        "https://xn--strae-oqa.example/x.xml",
    ],
)
async def test_idn_host_resolves_and_pins_sni_using_punycode(url):
    seen_requests = []
    resolved_hosts = []

    def handler(request):
        seen_requests.append(request)
        return feed_host(request)

    async def resolver(host, port):
        resolved_hosts.append(host)
        if host != "xn--strae-oqa.example":
            raise OSError(f"unexpected host {host}")
        return [PUBLIC]

    transport = PublicOnlyTransport(httpx.MockTransport(handler), resolver)
    upstream = httpx.AsyncClient(transport=transport, follow_redirects=True)
    app.state.client = upstream
    client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://container")
    async with upstream, client:
        response = await client.get("/feed", params={"url": url})

    assert response.status_code == 200
    assert resolved_hosts == ["xn--strae-oqa.example"]
    (request,) = seen_requests
    assert request.url.host == PUBLIC
    assert request.headers["host"] == "xn--strae-oqa.example"
    assert request.extensions["sni_hostname"] == "xn--strae-oqa.example"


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


def _make_cert(tmp_path, host: str):
    cert = tmp_path / f"{host}.pem"
    key = tmp_path / f"{host}.key"
    subprocess.run(
        [
            "openssl",
            "req",
            "-x509",
            "-newkey",
            "rsa:2048",
            "-keyout",
            str(key),
            "-out",
            str(cert),
            "-days",
            "1",
            "-nodes",
            "-subj",
            f"/CN={host}",
            "-addext",
            f"subjectAltName=DNS:{host}",
        ],
        check=True,
        capture_output=True,
    )
    return cert, key


@pytest.fixture
def tls_virtual_hosts(tmp_path):
    cert_a, key_a = _make_cert(tmp_path, "a.example")
    cert_b, key_b = _make_cert(tmp_path, "b.example")
    bundle = tmp_path / "bundle.pem"
    bundle.write_text(cert_a.read_text() + cert_b.read_text())
    return {
        "a": (cert_a, key_a),
        "b": (cert_b, key_b),
        "bundle": bundle,
    }


async def _start_sni_server(contexts: dict[str, ssl.SSLContext], default_ctx: ssl.SSLContext):
    seen_sni: list[str | None] = []
    sni_by_ssl: dict[object, str | None] = {}

    def sni_callback(sock, server_name, _ctx):
        seen_sni.append(server_name)
        sni_by_ssl[sock] = server_name
        if server_name in contexts:
            sock.context = contexts[server_name]

    default_ctx.sni_callback = sni_callback

    async def serve(reader: asyncio.StreamReader, writer: asyncio.StreamWriter):
        ssl_obj = writer.get_extra_info("ssl_object")
        negotiated = sni_by_ssl.get(ssl_obj)
        try:
            while True:
                head = await reader.readuntil(b"\r\n\r\n")
                lines = head.decode("latin-1").split("\r\n")
                path = lines[0].split(" ")[1]
                host_header = ""
                for line in lines[1:]:
                    if line.lower().startswith("host:"):
                        host_header = line.split(":", 1)[1].strip().split(":", 1)[0]
                if negotiated is not None and host_header != negotiated:
                    status = "421 Misdirected Request"
                    body = f"sni={negotiated} host={host_header}".encode()
                    extra = ""
                elif path == "/moved":
                    status = "301 Moved Permanently"
                    body = b""
                    port = writer.get_extra_info("sockname")[1]
                    extra = f"Location: https://b.example:{port}/target\r\n"
                else:
                    status = "200 OK"
                    body = f"{negotiated}:{path}".encode()
                    extra = ""
                writer.write(
                    f"HTTP/1.1 {status}\r\n"
                    f"Content-Length: {len(body)}\r\n"
                    "Connection: keep-alive\r\n"
                    f"{extra}\r\n".encode()
                    + body
                )
                await writer.drain()
                if b"connection: close" in head.lower():
                    break
        except (asyncio.IncompleteReadError, ConnectionError):
            pass
        finally:
            writer.close()
            await writer.wait_closed()

    server = await asyncio.start_server(serve, "127.0.0.1", 0, ssl=default_ctx)
    return server, server.sockets[0].getsockname()[1], seen_sni


async def test_https_pinned_connections_are_not_reused_across_hostnames(
    monkeypatch, tls_virtual_hosts
):
    """A pooled TLS connection to an IP must not bypass cert verification for another host."""
    cert_a, key_a = tls_virtual_hosts["a"]
    server_ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    server_ctx.load_cert_chain(cert_a, key_a)
    client_ctx = ssl.create_default_context(cafile=str(cert_a))

    server, port, seen_sni = await _start_sni_server({}, server_ctx)
    monkeypatch.setattr(egress, "is_public", lambda _addr: True)

    async def resolver(_host: str, _port: int) -> list[str]:
        return ["127.0.0.1"]

    transport = PublicOnlyTransport(httpx.AsyncHTTPTransport(verify=client_ctx), resolver)
    async with server, httpx.AsyncClient(transport=transport) as client:
        first = await client.get(f"https://a.example:{port}/1")
        assert first.status_code == 200
        assert first.text == "a.example:/1"
        # b.example resolves to the same IP, but the server cert is only valid for a.example.
        with pytest.raises(httpx.ConnectError):
            await client.get(f"https://b.example:{port}/2")
    assert seen_sni == ["a.example", "b.example"]


async def test_https_sni_virtual_hosts_on_shared_ip_do_not_misdirect(
    monkeypatch, tls_virtual_hosts
):
    """Distinct HTTPS hostnames sharing an IP must each negotiate their own SNI."""
    cert_a, key_a = tls_virtual_hosts["a"]
    cert_b, key_b = tls_virtual_hosts["b"]
    ctx_a = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx_a.load_cert_chain(cert_a, key_a)
    ctx_b = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx_b.load_cert_chain(cert_b, key_b)
    client_ctx = ssl.create_default_context(cafile=str(tls_virtual_hosts["bundle"]))

    server, port, seen_sni = await _start_sni_server(
        {"a.example": ctx_a, "b.example": ctx_b}, ctx_a
    )
    monkeypatch.setattr(egress, "is_public", lambda _addr: True)

    async def resolver(_host: str, _port: int) -> list[str]:
        return ["127.0.0.1"]

    transport = PublicOnlyTransport(httpx.AsyncHTTPTransport(verify=client_ctx), resolver)
    async with server, httpx.AsyncClient(transport=transport, follow_redirects=True) as client:
        first = await client.get(f"https://a.example:{port}/1")
        assert first.status_code == 200
        assert first.text == "a.example:/1"

        second = await client.get(f"https://b.example:{port}/2")
        assert second.status_code == 200
        assert second.text == "b.example:/2"

        redirected = await client.get(f"https://a.example:{port}/moved")
        assert redirected.status_code == 200
        assert redirected.text == "b.example:/target"
    assert seen_sni == ["a.example", "b.example", "a.example", "b.example"]
