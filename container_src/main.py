"""Python HTTP proxy providing container egress for Apple and podcast RSS feeds.

It also converts podcast feeds to JSON (``/feed``), because parsing a large feed
takes far more CPU than the Worker's budget allows.
"""

import asyncio
import re
import zlib
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import httpx
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, PlainTextResponse, Response, StreamingResponse
from starlette.background import BackgroundTask

try:
    from egress import BlockedDestination, PublicOnlyTransport
    from rss import FeedError, parse_feed
except ImportError:  # Imported as container_src.main by tests and local development.
    from container_src.egress import BlockedDestination, PublicOnlyTransport
    from container_src.rss import FeedError, parse_feed

USER_AGENT = "Podr/1.0 (+https://www.podrapp.com) podcast-search"
FEED_ACCEPT = (
    "application/rss+xml, application/atom+xml, application/xml;q=0.9, text/xml;q=0.8, */*;q=0.5"
)
# The content codings decoded here (see decoded_bytes); asked for explicitly so
# httpx never offers one it would decode by itself, such as br or zstd.
ACCEPT_ENCODING = "gzip, deflate"
# The most one decompression step produces. httpx inflates each network read
# whole: a 64 KiB read of gzip is up to 64 MiB, and a body gzipped twice
# ("Content-Encoding: gzip, gzip") turned 2 KB into 1 GiB in one call.
DECODE_STEP = 64 * 1024
# Radiolab, one of the largest feeds in the directory, is about 5 MB.
FEED_MAX_BYTES = 25 * 1024 * 1024
FEED_MAX_COUNT = 300
PERMANENT_REDIRECTS = {301, 308}
# Per connect/read/write; the whole feed download is also capped at FEED_DEADLINE so
# a host that trickles bytes can't hold a request open. The Worker gives the
# container 60 seconds, which has to cover a cold start and parsing too.
UPSTREAM_TIMEOUT = httpx.Timeout(30, connect=10)
FEED_DEADLINE = 40
# The whole of a proxied request, headers and body. The Worker gives up after
# 30 seconds, but this handler can't see that before it responds, so a host
# trickling a byte every 29 seconds held the request and its connection here
# indefinitely.
PROXY_DEADLINE = 35
BLOCKED_MESSAGE = "URL is not allowed"
# HTTP Cache-Control directive name (RFC 9110 §5.6.2 / §5.6.4).
# [0-9]{1,10}: \d also matches other scripts' digits, and int() refuses more
# than 4300 of them.
_DIRECTIVE_NAME = re.compile(r"[a-z0-9-]+", re.I)
_DELTA_SECONDS = re.compile(r"[0-9]{1,10}")
_CHARSET = re.compile(r";\s*charset\s*=\s*\"?([^\s;\"]+)", re.I)


@asynccontextmanager
async def lifespan(app):
    transport = PublicOnlyTransport(httpx.AsyncHTTPTransport())
    async with httpx.AsyncClient(
        transport=transport, timeout=UPSTREAM_TIMEOUT, follow_redirects=True
    ) as client:
        app.state.client = client
        yield


app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)


@app.get("/health")
async def health():
    return {"status": "healthy"}


def http_url(url: str) -> httpx.URL | None:
    """``url`` parsed, if it is an absolute http(s) URL with a host."""
    try:
        target = httpx.URL(url)
        valid = (
            target.scheme in {"http", "https"}
            and bool(target.host)
            and (target.port is None or 1 <= target.port <= 65535)
        )
    # UnicodeError: reading .host decodes punycode, and the idna package's
    # IDNAError for a label like "xn--a" escaped httpx as a 500.
    except (httpx.InvalidURL, UnicodeError):
        return None
    return target if valid else None


def _single_coding(content_encoding: str) -> str | None:
    codings = [c.strip().lower() for c in content_encoding.split(",")]
    codings = [c for c in codings if c and c != "identity"]
    if not codings:
        return None
    if len(codings) > 1 or codings[0] not in {"gzip", "x-gzip", "deflate"}:
        raise httpx.DecodingError(f"Unsupported content encoding: {content_encoding!r}")
    return codings[0]


def content_decoder(content_encoding: str):
    """A zlib decompressor for the response's content coding, or None for identity.

    One coding at most: a body compressed twice is a decompression bomb, not a
    feed. A coding this can't decode raises httpx.DecodingError, as httpx would
    for a body it can't decode.
    """
    if _single_coding(content_encoding) is None:
        return None
    # 32 + MAX_WBITS reads a gzip or zlib header. decoded_bytes() swaps in a
    # raw inflater for a deflate body sent without one, as some servers do.
    return zlib.decompressobj(32 + zlib.MAX_WBITS)


def _wrapped(head: bytes) -> bool:
    """Whether a deflate body starts with a gzip or zlib header (RFC 1950)."""
    return head.startswith(b"\x1f\x8b") or (
        head[0] & 0x0F == 8 and int.from_bytes(head[:2]) % 31 == 0
    )


async def decoded_bytes(upstream: httpx.Response) -> AsyncIterator[bytes]:
    """The response body, decoded at most DECODE_STEP bytes at a time."""
    coding = _single_coding(upstream.headers.get("content-encoding", ""))
    if coding is None:
        async for data in upstream.aiter_bytes():
            yield data
        return
    is_gzip = coding in {"gzip", "x-gzip"}
    decoder = zlib.decompressobj(32 + zlib.MAX_WBITS)
    # "deflate" is meant to be zlib-wrapped, but some servers send a raw stream;
    # its first two bytes tell which.
    undecided = coding == "deflate"
    head = b""
    received = False
    async for data in upstream.aiter_raw():
        if not data:
            continue
        received = True
        if undecided:
            head += data
            if len(head) < 2:
                continue
            data, head, undecided = head, b"", False
            if not _wrapped(data):
                decoder = zlib.decompressobj(-zlib.MAX_WBITS)
        while True:
            if is_gzip and decoder.eof and data:
                decoder = zlib.decompressobj(32 + zlib.MAX_WBITS)
            try:
                out = decoder.decompress(data, DECODE_STEP)
            except zlib.error as exc:
                raise httpx.DecodingError(str(exc)) from None
            if out:
                yield out
            data = decoder.unconsumed_tail
            # A full step may leave output pending even with all input taken.
            if not data and len(out) < DECODE_STEP:
                if is_gzip and decoder.eof and decoder.unused_data:
                    data = decoder.unused_data
                    decoder = zlib.decompressobj(32 + zlib.MAX_WBITS)
                    continue
                break
    if head:
        raise httpx.DecodingError("Truncated deflate body")
    if received and not decoder.eof:
        raise httpx.DecodingError("Truncated compressed body")


async def until(deadline: float, chunks: AsyncIterator[bytes]) -> AsyncIterator[bytes]:
    """``chunks``, cut off with TimeoutError at ``deadline`` (event loop time).

    The timeout wraps each read rather than the loop, so it never fires while
    the consumer holds a chunk.
    """
    while True:
        try:
            async with asyncio.timeout_at(deadline):
                chunk = await anext(chunks)
        except StopAsyncIteration:
            return
        yield chunk


def feed_error(message: str, status: int) -> JSONResponse:
    return JSONResponse({"status": "error", "message": message}, status_code=status)


def feed_count(value: str | None) -> int:
    try:
        return min(max(int(value), 1), FEED_MAX_COUNT) if value else FEED_MAX_COUNT
    except ValueError:
        return FEED_MAX_COUNT


def content_charset(content_type: str) -> str | None:
    """The charset parameter of a Content-Type header, if it has one."""
    found = _CHARSET.search(content_type)
    return found[1] if found else None


def _iter_cache_directives(cache_control: str):
    """Yield ``(name, value)`` pairs from a Cache-Control header (RFC 9110 §5.6.4).

    Quoted strings honor ``\\.`` escapes so commas and quotes inside extension
    or field-name parameters cannot split or inject directives.
    """
    pos = 0
    length = len(cache_control)
    while pos < length:
        while pos < length and (cache_control[pos].isspace() or cache_control[pos] == ","):
            pos += 1
        if pos >= length:
            break
        match = _DIRECTIVE_NAME.match(cache_control, pos)
        if not match:
            next_comma = cache_control.find(",", pos)
            if next_comma == -1:
                break
            pos = next_comma + 1
            continue
        name = match[0].lower()
        pos = match.end()
        while pos < length and cache_control[pos] in " \t":
            pos += 1
        if pos >= length or cache_control[pos] == ",":
            yield name, None
            pos += 1
            continue
        if cache_control[pos] != "=":
            next_comma = cache_control.find(",", pos)
            if next_comma == -1:
                break
            pos = next_comma + 1
            continue
        pos += 1
        while pos < length and cache_control[pos] in " \t":
            pos += 1
        if pos < length and cache_control[pos] == '"':
            pos += 1
            chars: list[str] = []
            closed = False
            while pos < length:
                ch = cache_control[pos]
                if ch == "\\" and pos + 1 < length:
                    chars.append(cache_control[pos + 1])
                    pos += 2
                    continue
                if ch == '"':
                    closed = True
                    pos += 1
                    break
                chars.append(ch)
                pos += 1
            if not closed:
                break
            value: str | None = "".join(chars)
        else:
            start = pos
            while pos < length and cache_control[pos] not in ', \t"':
                pos += 1
            value = cache_control[start:pos] or None
        while pos < length and cache_control[pos] in " \t":
            pos += 1
        if pos < length and cache_control[pos] != ",":
            next_comma = cache_control.find(",", pos)
            if next_comma == -1:
                break
            pos = next_comma + 1
            continue
        yield name, value
        pos += 1


def upstream_max_age(cache_control: str) -> int | None:
    """The feed host's freshness lifetime: s-maxage (we are a shared cache), else max-age.

    Unqualified ``no-cache``, ``no-store`` and ``private`` mean a shared cache
    must not extend its freshness lifetime from ``max-age`` or ``s-maxage``.
    """
    found: dict[str, int] = {}
    for name, value in _iter_cache_directives(cache_control):
        has_value = value is not None
        if name == "no-store" or (name in {"no-cache", "private"} and not has_value):
            return None
        if name in {"s-maxage", "max-age"} and value is not None:
            if _DELTA_SECONDS.fullmatch(value):
                found[name] = int(value)
    return found.get("s-maxage", found.get("max-age"))


def upstream_headers(upstream: httpx.Response) -> dict[str, str]:
    """The feed host's validators and lifetime, for the Worker to cache and send back.

    They are X-Upstream-* rather than ETag or Cache-Control because they describe
    the XML, not the JSON this route returns.
    """
    headers = {}
    # The raw bytes, read as Latin-1: httpx decodes header values as UTF-8, and a
    # UTF-8 ETag then failed Starlette's Latin-1 encoding (a 500) or came back
    # changed, so the next conditional GET never matched.
    raw = {name.lower(): value for name, value in upstream.headers.raw}
    for name in ("etag", "last-modified"):
        if value := raw.get(name.encode()):
            headers[f"X-Upstream-{name.title()}"] = value.decode("latin-1")
    max_age = upstream_max_age(upstream.headers.get("cache-control", ""))
    if max_age is not None:
        headers["X-Upstream-Max-Age"] = str(max_age)
    return headers


def permanent_redirect(upstream: httpx.Response, requested: httpx.URL) -> str | None:
    """The final URL when every hop was a permanent redirect, so the client can
    update its subscription; temporary hops mean the old URL must stay in use."""
    hops = upstream.history
    if hops and all(hop.status_code in PERMANENT_REDIRECTS for hop in hops):
        if upstream.url != requested:
            return str(upstream.url)
    return None


@app.get("/feed")
async def feed(request: Request, url: str | None = None, count: str | None = None):
    """Download and parse a feed.

    The Worker forwards its cached copy's validators as If-None-Match and
    If-Modified-Since; they go to the feed host, and its 304 comes back as a bodiless
    304 so the Worker can keep serving the copy it already has.
    """
    if not url:
        return feed_error("Missing url parameter", 400)
    target = http_url(url)
    if target is None:
        return feed_error("Invalid feed URL", 400)

    client = request.app.state.client
    headers: dict[str, str | bytes] = {
        "User-Agent": USER_AGENT,
        "Accept": FEED_ACCEPT,
        "Accept-Encoding": ACCEPT_ENCODING,
    }
    for name in ("if-none-match", "if-modified-since"):
        if value := request.headers.get(name):
            # The bytes the Worker sent, as upstream_headers() kept them: Starlette
            # read them as Latin-1, and httpx encodes a str as ASCII, so a UTF-8
            # ETag failed every conditional GET with a 502.
            headers[name] = value.encode("latin-1")
    try:
        async with asyncio.timeout(FEED_DEADLINE):
            async with client.stream("GET", target, headers=headers) as upstream:
                if upstream.status_code == 304:
                    return Response(status_code=304, headers=upstream_headers(upstream))
                if upstream.status_code >= 400:
                    return feed_error(f"Feed host returned HTTP {upstream.status_code}", 502)
                body = bytearray()
                async for chunk in decoded_bytes(upstream):
                    body.extend(chunk)
                    if len(body) > FEED_MAX_BYTES:
                        return feed_error("Feed is larger than 25 MB", 502)
    except BlockedDestination:
        return feed_error(BLOCKED_MESSAGE, 400)
    # UnicodeError: a redirect to a host that isn't valid punycode (IDNAError).
    except (httpx.HTTPError, httpx.InvalidURL, TimeoutError, UnicodeError):
        return feed_error("Could not download the feed", 502)

    try:
        # A thread, so parsing a big feed doesn't stall the iTunes proxy requests
        # sharing this event loop.
        envelope = await asyncio.to_thread(
            parse_feed,
            bytes(body),
            feed_count(count),
            url,
            str(upstream.url),
            content_charset(upstream.headers.get("content-type", "")),
        )
    except FeedError as exc:
        return feed_error(str(exc), 502)
    if redirected := permanent_redirect(upstream, target):
        envelope["feed"]["redirectedUrl"] = redirected
    return JSONResponse(envelope, headers=upstream_headers(upstream))


@app.get("/")
async def proxy(request: Request, url: str | None = None):
    if not url:
        return PlainTextResponse("Missing url parameter", status_code=400)
    target = http_url(url)
    if target is None:
        return PlainTextResponse("Invalid upstream URL", status_code=400)
    deadline = asyncio.get_running_loop().time() + PROXY_DEADLINE
    try:
        client = request.app.state.client
        async with asyncio.timeout_at(deadline):
            upstream = await client.send(
                client.build_request(
                    "GET",
                    target,
                    headers={
                        "User-Agent": USER_AGENT,
                        "Accept": "application/json",
                        "Accept-Encoding": ACCEPT_ENCODING,
                    },
                ),
                stream=True,
            )
    except BlockedDestination:
        return PlainTextResponse(BLOCKED_MESSAGE, status_code=400)
    except (httpx.HTTPError, httpx.InvalidURL, TimeoutError, UnicodeError):
        return PlainTextResponse("Upstream request failed", status_code=502)
    try:
        content_decoder(upstream.headers.get("content-encoding", ""))
    except httpx.DecodingError:
        await upstream.aclose()
        return PlainTextResponse("Upstream request failed", status_code=502)

    async def body() -> AsyncIterator[bytes]:
        # Closed here too: a body that fails part way never runs the
        # background task, which left the upstream connection open.
        try:
            async for chunk in until(deadline, decoded_bytes(upstream)):
                yield chunk
        finally:
            await upstream.aclose()

    return StreamingResponse(
        body(),
        status_code=upstream.status_code,
        headers={"Content-Type": upstream.headers.get("content-type", "application/octet-stream")},
        background=BackgroundTask(upstream.aclose),
    )
