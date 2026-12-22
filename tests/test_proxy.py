import httpx
import pytest

from container_src.main import app


async def test_proxy_streaming_and_errors():
    requests = []

    def handler(request):
        requests.append(request)
        return httpx.Response(
            200, content=b'{"ok":true}', headers={"content-type": "application/json"}
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as upstream:
        app.state.client = upstream
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://container"
        ) as client:
            assert (await client.get("/health")).status_code == 200
            assert (await client.get("/")).status_code == 400
            assert (await client.get("/", params={"url": "file:///etc/passwd"})).status_code == 400
            response = await client.get("/", params={"url": "https://itunes.apple.com/search"})
            assert response.json() == {"ok": True}
            assert requests[0].headers["user-agent"].startswith("Podr/")


async def test_feed_route_parses_and_reports_errors(monkeypatch):
    import container_src.main as container

    feeds = {
        "https://feeds/ok.xml": httpx.Response(
            200,
            content=b"<rss><channel><title>T</title><item><guid>1</guid></item></channel></rss>",
        ),
        "https://feeds/missing.xml": httpx.Response(404),
        "https://feeds/huge.xml": httpx.Response(200, content=b"<rss>" + b" " * 256),
    }
    seen = []

    def handler(request):
        seen.append(request)
        return feeds[str(request.url)]

    monkeypatch.setattr(container, "FEED_MAX_BYTES", 128)
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as upstream:
        app.state.client = upstream
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://container"
        ) as client:
            ok = await client.get("/feed", params={"url": "https://feeds/ok.xml", "count": "1"})
            assert ok.status_code == 200
            assert ok.json()["items"][0]["guid"] == "1"
            assert "application/rss+xml" in seen[0].headers["accept"]

            missing = await client.get("/feed", params={"url": "https://feeds/missing.xml"})
            assert missing.status_code == 502
            assert missing.json() == {
                "status": "error",
                "message": "Feed host returned HTTP 404",
            }

            huge = await client.get("/feed", params={"url": "https://feeds/huge.xml"})
            assert huge.status_code == 502
            assert "larger than 25 MB" in huge.json()["message"]

            for bad in (None, "file:///etc/passwd", "http://"):
                params = {"url": bad} if bad else {}
                assert (await client.get("/feed", params=params)).status_code == 400


FEED_XML = b"<rss><channel><title>T</title><item><guid>1</guid></item></channel></rss>"


async def container_client(handler):
    upstream = httpx.AsyncClient(transport=httpx.MockTransport(handler), follow_redirects=True)
    app.state.client = upstream
    client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://container")
    return upstream, client


async def test_feed_route_conditional_get_and_upstream_metadata():
    seen = []

    def handler(request):
        seen.append(request)
        headers = {
            "etag": '"v2"',
            "last-modified": "Wed, 15 Jan 2026 12:00:00 GMT",
            "cache-control": "public, max-age=7200, s-maxage=3600",
        }
        if request.headers.get("if-none-match") == '"v2"':
            return httpx.Response(304, headers=headers)
        return httpx.Response(200, content=FEED_XML, headers=headers)

    upstream, client = await container_client(handler)
    async with upstream, client:
        fresh = await client.get("/feed", params={"url": "https://feeds/x.xml"})
        assert fresh.status_code == 200
        assert fresh.headers["x-upstream-etag"] == '"v2"'
        assert fresh.headers["x-upstream-last-modified"] == "Wed, 15 Jan 2026 12:00:00 GMT"
        # s-maxage wins: the Worker is a shared cache.
        assert fresh.headers["x-upstream-max-age"] == "3600"
        assert "if-none-match" not in seen[0].headers

        same = await client.get(
            "/feed",
            params={"url": "https://feeds/x.xml"},
            headers={
                "If-None-Match": '"v2"',
                "If-Modified-Since": "Wed, 15 Jan 2026 12:00:00 GMT",
            },
        )
        assert same.status_code == 304
        assert same.content == b""
        assert same.headers["x-upstream-etag"] == '"v2"'
        assert seen[1].headers["if-none-match"] == '"v2"'
        assert seen[1].headers["if-modified-since"] == "Wed, 15 Jan 2026 12:00:00 GMT"


@pytest.mark.parametrize(
    ("hops", "redirected"),
    [
        ([301], "https://new/feed.xml"),
        ([301, 308], "https://new/feed.xml"),
        ([302], None),
        ([301, 307], None),
        ([], None),
    ],
)
async def test_feed_route_reports_only_permanent_redirects(hops, redirected):
    chain = ["https://old/feed.xml"] + [f"https://hop{n}/feed.xml" for n in range(len(hops) - 1)]
    chain += ["https://new/feed.xml"] if hops else []

    def handler(request):
        position = chain.index(str(request.url))
        if position < len(hops):
            return httpx.Response(hops[position], headers={"location": chain[position + 1]})
        return httpx.Response(
            200, content=b'<rss><channel><item><enclosure url="a.mp3"/></item></channel></rss>'
        )

    upstream, client = await container_client(handler)
    async with upstream, client:
        response = await client.get("/feed", params={"url": "https://old/feed.xml"})

    feed = response.json()["feed"]
    assert feed["url"] == "https://old/feed.xml"
    assert feed.get("redirectedUrl") == redirected
    assert ("redirectedUrl" in feed) == (redirected is not None)
    # Relative URLs resolve against wherever the feed was finally served from.
    assert response.json()["items"][0]["enclosure"]["link"] == chain[-1].replace(
        "feed.xml", "a.mp3"
    )


@pytest.mark.parametrize(
    ("cache_control", "expected"),
    [
        ("max-age=600", 600),
        ("public, s-maxage=60, max-age=600", 60),
        ('max-age="90"', 90),
        ("no-cache", None),
        ("", None),
    ],
)
def test_upstream_max_age(cache_control, expected):
    from container_src.main import upstream_max_age

    assert upstream_max_age(cache_control) == expected


def test_upstream_max_age_ignores_runaway_and_non_ascii_digits():
    from container_src.main import upstream_max_age

    assert upstream_max_age("max-age=" + "9" * 5000) is None
    assert upstream_max_age("max-age=٣٠٠") is None


def test_upstream_validators_keep_their_bytes():
    from container_src.main import upstream_headers

    etag = '"café’"'.encode()
    response = httpx.Response(
        200, headers=[(b"etag", etag), (b"last-modified", b"Wed, 10 Dec 2026 00:00:00 GMT")]
    )
    headers = upstream_headers(response)
    assert headers["X-Upstream-Etag"].encode("latin-1") == etag
    assert headers["X-Upstream-Last-Modified"] == "Wed, 10 Dec 2026 00:00:00 GMT"


async def gzip_bomb_peak(url, path, encoding, body, monkeypatch, limit=1024 * 1024):
    """The status of ``path`` for a response of ``body``, and the most memory it took."""
    import tracemalloc

    import container_src.main as container

    monkeypatch.setattr(container, "FEED_MAX_BYTES", limit)

    def handler(request):
        # stream=, not content=: httpx inflates content= when the Response is built.
        return httpx.Response(
            200, stream=httpx.ByteStream(body), headers={"content-encoding": encoding}
        )

    upstream, client = await container_client(handler)
    async with upstream, client:
        tracemalloc.start()
        try:
            response = await client.get(path, params={"url": url})
            _, peak = tracemalloc.get_traced_memory()
        finally:
            tracemalloc.stop()
    return response, peak


async def test_feed_gzip_bomb_is_inflated_a_step_at_a_time(monkeypatch):
    import gzip

    # 64 MiB of zeros is 64 KB gzipped, and httpx inflated it in one call.
    bomb = gzip.compress(bytes(64 << 20))
    response, peak = await gzip_bomb_peak(
        "https://feeds/bomb.xml", "/feed", "gzip", bomb, monkeypatch
    )
    assert response.status_code == 502
    assert response.json()["message"] == "Feed is larger than 25 MB"
    assert peak < 16 << 20


@pytest.mark.parametrize("path", ["/feed", "/"])
@pytest.mark.parametrize("encoding", ["gzip, gzip", "gzip,deflate", "br", "zstd"])
async def test_layered_or_unknown_encodings_are_refused(monkeypatch, path, encoding):
    import gzip

    # Gzipped twice, 1 GiB of zeros is 1.8 KB on the wire; it took 2 GB to refuse.
    bomb = gzip.compress(gzip.compress(bytes(64 << 20)))
    response, peak = await gzip_bomb_peak(
        "https://feeds/bomb.xml", path, encoding, bomb, monkeypatch
    )
    assert response.status_code == 502
    assert peak < 16 << 20


@pytest.mark.parametrize("encoding", ["gzip", "x-gzip", "deflate", "deflate-raw", "identity", ""])
async def test_feed_content_codings_still_decode(encoding):
    import zlib

    xml = b"<rss><channel><title>Packed</title><item><guid>1</guid></item></channel></rss>"
    if encoding in {"gzip", "x-gzip"}:
        import gzip

        body = gzip.compress(xml)
    elif encoding == "deflate":
        body = zlib.compress(xml)
    elif encoding == "deflate-raw":
        packer = zlib.compressobj(wbits=-zlib.MAX_WBITS)
        body, encoding = packer.compress(xml) + packer.flush(), "deflate"
    else:
        body = xml

    def handler(request):
        assert request.headers["accept-encoding"] == "gzip, deflate"
        headers = {"content-encoding": encoding} if encoding else {}
        return httpx.Response(200, stream=httpx.ByteStream(body), headers=headers)

    upstream, client = await container_client(handler)
    async with upstream, client:
        feed = await client.get("/feed", params={"url": "https://feeds/packed.xml"})
        proxied = await client.get("/", params={"url": "https://feeds/packed.xml"})
    assert feed.status_code == 200
    assert feed.json()["feed"]["title"] == "Packed"
    assert proxied.content == xml


async def test_proxy_streams_a_gzip_bomb_in_bounded_pieces():
    import gzip

    from container_src.main import DECODE_STEP, decoded_bytes

    bomb = gzip.compress(bytes(16 << 20))
    response = httpx.Response(
        200, stream=httpx.ByteStream(bomb), headers={"content-encoding": "gzip"}
    )
    sizes = [len(piece) async for piece in decoded_bytes(response)]
    assert sum(sizes) == 16 << 20
    assert max(sizes) <= DECODE_STEP


async def test_corrupt_gzip_is_a_502():
    def handler(request):
        return httpx.Response(
            200, stream=httpx.ByteStream(b"not gzip"), headers={"content-encoding": "gzip"}
        )

    upstream, client = await container_client(handler)
    async with upstream, client:
        response = await client.get("/feed", params={"url": "https://feeds/x.xml"})
    assert response.status_code == 502
    assert response.json()["message"] == "Could not download the feed"


async def test_multi_member_gzip_is_fully_decoded():
    import gzip

    part1 = gzip.compress(b"<rss><channel><title>Split</title>")
    part2 = gzip.compress(b"<item><guid>ep-2</guid><title>Second</title></item></channel></rss>")
    combined = part1 + part2

    class SplitStream(httpx.AsyncByteStream):
        def __init__(self, chunks: list[bytes]):
            self.chunks = chunks

        async def __aiter__(self):
            for chunk in self.chunks:
                yield chunk

    for chunks in ([combined], [part1, part2], [bytes([b]) for b in combined]):

        def handler(request, chunks=chunks):
            return httpx.Response(
                200, stream=SplitStream(chunks), headers={"content-encoding": "gzip"}
            )

        upstream, client = await container_client(handler)
        async with upstream, client:
            feed = await client.get("/feed", params={"url": "https://feeds/multi.xml"})
            proxied = await client.get("/", params={"url": "https://feeds/multi.xml"})
        assert feed.status_code == 200
        assert feed.json()["feed"]["title"] == "Split"
        assert feed.json()["items"][0]["guid"] == "ep-2"
        assert b"<guid>ep-2</guid>" in proxied.content


async def test_multi_member_gzip_bomb_stays_bounded(monkeypatch):
    import gzip

    bomb = gzip.compress(b"<rss>") + gzip.compress(bytes(64 << 20))
    response, peak = await gzip_bomb_peak(
        "https://feeds/bomb-multi.xml", "/feed", "gzip", bomb, monkeypatch
    )
    assert response.status_code == 502
    assert response.json()["message"] == "Feed is larger than 25 MB"
    assert peak < 16 << 20


@pytest.mark.parametrize("encoding", ["gzip", "deflate", "deflate-raw"])
async def test_truncated_compressed_body_is_rejected(encoding):
    import gzip
    import zlib

    xml = b"<rss><channel><title>Packed</title><item><guid>1</guid></item></channel></rss>"
    if encoding == "gzip":
        # Missing the trailing CRC32/ISIZE bytes after valid XML bytes.
        body = gzip.compress(xml)[:-4]
    elif encoding == "deflate":
        body = zlib.compress(xml)[:-2]
    else:
        packer = zlib.compressobj(wbits=-zlib.MAX_WBITS)
        body, encoding = (packer.compress(xml) + packer.flush())[:-3], "deflate"

    def handler(request):
        return httpx.Response(
            200, stream=httpx.ByteStream(body), headers={"content-encoding": encoding}
        )

    upstream, client = await container_client(handler)
    async with upstream, client:
        response = await client.get("/feed", params={"url": "https://feeds/trunc.xml"})
    assert response.status_code == 502
    assert response.json()["message"] == "Could not download the feed"


async def test_identity_prefixed_raw_deflate_decodes():
    import zlib

    xml = b"<rss><channel><title>Raw</title></channel></rss>"
    packer = zlib.compressobj(wbits=-zlib.MAX_WBITS)
    body = packer.compress(xml) + packer.flush()

    def handler(request):
        return httpx.Response(
            200,
            stream=httpx.ByteStream(body),
            headers={"content-encoding": "identity, deflate"},
        )

    upstream, client = await container_client(handler)
    async with upstream, client:
        response = await client.get("/feed", params={"url": "https://feeds/raw.xml"})
    assert response.status_code == 200
    assert response.json()["feed"]["title"] == "Raw"


async def test_exact_decode_step_compressed_body_decodes():
    import gzip
    import zlib

    from container_src.main import DECODE_STEP, decoded_bytes

    payload = b"A" * DECODE_STEP
    for encoding, body in [
        ("gzip", gzip.compress(payload)),
        ("deflate", zlib.compress(payload)),
    ]:
        response = httpx.Response(
            200, stream=httpx.ByteStream(body), headers={"content-encoding": encoding}
        )
        decoded = b"".join([chunk async for chunk in decoded_bytes(response)])
        assert decoded == payload


async def test_non_ascii_validators_reach_the_feed_host_unchanged():
    # The bytes upstream_headers() handed the Worker, sent back as they were.
    etag = '"café’"'.encode()
    seen = []

    def handler(request):
        seen.append(dict(request.headers.raw))
        if request.headers.raw and dict(request.headers.raw).get(b"if-none-match") == etag:
            return httpx.Response(304, headers=[(b"etag", etag)])
        return httpx.Response(200, content=FEED_XML)

    upstream, client = await container_client(handler)
    async with upstream, client:
        response = await client.get(
            "/feed",
            params={"url": "https://feeds/x.xml"},
            headers=[(b"if-none-match", etag), (b"if-modified-since", b"Wed, 10 Dec 2026")],
        )
    assert response.status_code == 304
    assert seen[0][b"if-none-match"] == etag
    assert seen[0][b"if-modified-since"] == b"Wed, 10 Dec 2026"


@pytest.mark.parametrize(
    ("content_type", "body", "title"),
    [
        ("application/rss+xml; charset=windows-1252", "Café ’".encode("cp1252"), "Café ’"),
        ('text/xml; charset="ISO-8859-1"', "Café".encode("latin-1"), "Café"),
        # UTF-8 bytes keep their meaning whatever the header says.
        ("text/xml; charset=windows-1252", "Café ’".encode(), "Café ’"),
    ],
)
async def test_feed_without_a_declaration_reads_the_content_type_charset(content_type, body, title):
    xml = b"<rss><channel><title>" + body + b"</title></channel></rss>"

    def handler(request):
        return httpx.Response(200, content=xml, headers={"content-type": content_type})

    upstream, client = await container_client(handler)
    async with upstream, client:
        response = await client.get("/feed", params={"url": "https://feeds/x.xml"})
    assert response.status_code == 200
    assert response.json()["feed"]["title"] == title
