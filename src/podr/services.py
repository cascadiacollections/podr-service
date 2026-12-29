"""Podcast providers and discovery operations independent of HTTP and Workers."""

import asyncio
import hashlib
import html
import logging
import time
from datetime import UTC, datetime
from urllib.parse import quote, urlencode

from podr.analytics import Analytics, now_iso
from podr.cache import CachedUpstream, CircuitBreaker
from podr.config import (
    EMBEDDING_MODEL,
    FEED_CACHE,
    GENRES,
    ITUNES,
    PODCAST_INDEX,
    STALE_SECONDS,
    TTL_DETAIL,
    TTL_FEED,
    TTL_FEED_MAX,
    TTL_SEARCH,
    TTL_TOP,
    WARM_QUERIES,
)
from podr.runtime import CacheEntry, FetchResult, Runtime, rss_header
from podr.validation import APIError

logger = logging.getLogger("podr")


def pick(data, keys):
    return {key: data[key] for key in keys if key in data}


def _skip_cdata_or_comment(text: str, pos: int) -> int | None:
    """If ``pos`` starts CDATA, a comment, or a PI, return the index past it, or -1 if unclosed."""
    if text.startswith("<![CDATA[", pos):
        end = text.find("]]>", pos + 9)
        return -1 if end == -1 else end + 3
    if text.startswith("<!--", pos):
        end = text.find("-->", pos + 4)
        return -1 if end == -1 else end + 3
    if text.startswith("<?", pos):
        end = text.find("?>", pos + 2)
        return -1 if end == -1 else end + 2
    return None


_XML_SPACE = " \t\r\n"
_SKIP_CHANNEL_CHILDREN = ("image", "textInput")


def _skip_tag_end(text: str, pos: int) -> tuple[int, bool] | None:
    """Given ``pos`` right after a tag name, return ``(after_gt, self_closing)``.

    Returns ``None`` when the next character continues the tag name (not a match),
    or ``(-1, False)`` when EOF is reached before the closing ``>``.
    """
    length = len(text)
    if pos >= length:
        return -1, False
    ch = text[pos]
    if ch == ">":
        return pos + 1, False
    if ch not in _XML_SPACE and ch != "/":
        return None
    quote: str | None = None
    i = pos
    while i < length:
        c = text[i]
        if quote:
            if c == quote:
                quote = None
        elif c in ('"', "'"):
            quote = c
        elif c == ">":
            j = i - 1
            while j >= pos and text[j] in _XML_SPACE:
                j -= 1
            return i + 1, j >= pos and text[j] == "/"
        i += 1
    return -1, False


def _find_closing_tag(text: str, tag: str, start: int) -> tuple[int, int] | None:
    """Find ``</tag>`` (allowing XML whitespace before ``>``), skipping CDATA and comments."""
    token = f"</{tag}"
    pos = start
    length = len(text)
    while pos < length:
        lt = text.find("<", pos)
        if lt == -1:
            return None
        if text.startswith(token, lt):
            end = lt + len(token)
            while end < length and text[end] in _XML_SPACE:
                end += 1
            if end < length and text[end] == ">":
                return lt, end + 1
            pos = lt + 1
            continue
        skipped = _skip_cdata_or_comment(text, lt)
        if skipped is not None:
            if skipped == -1:
                return None
            pos = skipped
        else:
            pos = lt + 1
    return None


def _find_channel_tag_content(text: str, tag: str) -> str | None:
    """Find the first channel ``<tag>...</tag>`` content, skipping ``<image>``/``<textInput>``."""
    token = f"<{tag}"
    pos = 0
    length = len(text)
    while pos < length:
        lt = text.find("<", pos)
        if lt == -1:
            return None
        skipped = _skip_cdata_or_comment(text, lt)
        if skipped is not None:
            if skipped == -1:
                return None
            pos = skipped
            continue
        skip_matched = False
        for child in _SKIP_CHANNEL_CHILDREN:
            child_token = f"<{child}"
            if text.startswith(child_token, lt):
                parsed = _skip_tag_end(text, lt + len(child_token))
                if parsed is not None:
                    after_open, self_closing = parsed
                    if after_open == -1:
                        return None
                    if self_closing:
                        pos = after_open
                    else:
                        closed = _find_closing_tag(text, child, after_open)
                        if closed is None:
                            return None
                        pos = closed[1]
                    skip_matched = True
                    break
        if skip_matched:
            continue
        if text.startswith(token, lt):
            parsed = _skip_tag_end(text, lt + len(token))
            if parsed is not None:
                after_open, self_closing = parsed
                if after_open == -1:
                    return None
                if self_closing:
                    pos = after_open
                    continue
                closed = _find_closing_tag(text, tag, after_open)
                if closed is None:
                    return None
                return text[after_open : closed[0]]
        pos = lt + 1
    return None


def _extract_text(value: str) -> str:
    """Unescape XML text while preserving CDATA verbatim and stripping XML comments."""
    parts: list[str] = []
    pos = 0
    while pos < len(value):
        lt = value.find("<", pos)
        if lt == -1:
            parts.append(html.unescape(value[pos:]))
            break
        if value.startswith("<![CDATA[", lt):
            cdata_end = value.find("]]>", lt + 9)
            if cdata_end == -1:
                parts.append(html.unescape(value[pos:lt]))
                break
            parts.append(html.unescape(value[pos:lt]))
            parts.append(value[lt + 9 : cdata_end])
            pos = cdata_end + 3
        elif value.startswith("<!--", lt):
            comment_end = value.find("-->", lt + 4)
            parts.append(html.unescape(value[pos:lt]))
            if comment_end == -1:
                break
            pos = comment_end + 3
        else:
            parts.append(html.unescape(value[pos : lt + 1]))
            pos = lt + 1
    return "".join(parts)


class Podcasts:
    def __init__(self, runtime: Runtime, circuit: CircuitBreaker | None = None):
        self.runtime = runtime
        self.circuit = circuit or CircuitBreaker()
        self.upstream = CachedUpstream(runtime, self.circuit)
        self.analytics = Analytics(runtime)

    async def search(self, query, limit):
        key = self.runtime.binding("PODCAST_INDEX_KEY")
        secret = self.runtime.binding("PODCAST_INDEX_SECRET")
        if await self.runtime.flag("podcastIndex") and key and secret:
            timestamp = str(int(time.time()))
            headers = {
                "X-Auth-Key": key,
                "X-Auth-Date": timestamp,
                "Authorization": hashlib.sha1(f"{key}{secret}{timestamp}".encode()).hexdigest(),
            }
            url = f"{PODCAST_INDEX}/api/1.0/search/byterm?q={quote(query, safe='')}&max={limit}"
            response, hit = await self.upstream.get(url, TTL_SEARCH, proxy=False, headers=headers)
            data = response.json()
            results = [self.index_feed(feed) for feed in data.get("feeds", [])]
            return {"resultCount": data.get("count", len(results)), "results": results}, hit
        url = f"{ITUNES}/search?media=podcast&term={quote(query, safe='')}&limit={limit}"
        response, hit = await self.upstream.get(url, TTL_SEARCH)
        return response.json(), hit

    @staticmethod
    def index_feed(feed):
        updated = feed.get("lastUpdateTime")
        try:
            release = (
                datetime.fromtimestamp(updated, UTC)
                .isoformat(timespec="milliseconds")
                .replace("+00:00", "Z")
                if updated
                else now_iso()
            )
        except (ValueError, TypeError, OverflowError):
            release = now_iso()
        return {
            "collectionId": feed["id"],
            "collectionName": feed["title"],
            "feedUrl": feed.get("url") or feed.get("originalUrl", ""),
            "artworkUrl600": feed.get("artwork") or feed.get("image", ""),
            "artistName": feed.get("author") or feed.get("ownerName", ""),
            "collectionViewUrl": feed.get("link", ""),
            "trackCount": 0,
            "genres": list((feed.get("categories") or {}).values()),
            "releaseDate": release,
        }

    async def top(self, limit, genre):
        segment = f"/genre={genre}" if genre in GENRES else ""
        response, hit = await self.upstream.get(
            f"{ITUNES}/us/rss/toppodcasts/limit={limit}{segment}/json", TTL_TOP
        )
        return response.json(), hit

    async def detail(self, podcast_id, summary=False):
        response, hit = await self.upstream.get(
            f"{ITUNES}/lookup?id={podcast_id}&entity=podcastEpisode&limit=20", TTL_DETAIL
        )
        results = response.json().get("results", [])
        podcast = next(
            (p for p in results if p.get("wrapperType") == "track" and p.get("kind") == "podcast"),
            None,
        )
        if podcast is None:
            raise APIError("Podcast not found", 404)
        if not podcast.get("trackId") or not podcast.get("trackName"):
            raise APIError("Invalid podcast data", 404)
        data = {
            "podcast": pick(
                podcast, ["trackId", "trackName", "artworkUrl600", "feedUrl", "genres"]
            ),
            "episodes": [
                pick(ep, ["trackId", "trackName", "releaseDate", "trackTimeMillis", "description"])
                for ep in results
                if ep.get("kind") == "podcast-episode"
            ],
        }
        if summary and podcast.get("feedUrl") and await self.runtime.flag("podcastSummaries"):
            description = await self.rss_description(podcast["feedUrl"])
            if description:
                data["summary"] = description
        return data, hit

    async def rss_description(self, url):
        # The URL belongs to the publisher. Counting it on the shared breaker
        # would let a few broken feeds rest iTunes and Podcast Index, and the
        # failure is not an error from either API.
        try:
            response, _ = await self.upstream.get(url, TTL_DETAIL, header_only=True, breaker=False)
            channel = rss_header(response.body)
            for tag in ("itunes:summary", "description"):
                # Linear scan instead of a lazy regex: with no closing tag a
                # regex rescanned to the end from every opening one.
                content = _find_channel_tag_content(channel, tag)
                if content is not None:
                    # Feeds indent CDATA sections and may split them (e.g. to
                    # escape "]]>"); text outside CDATA is still XML-escaped.
                    value = _extract_text(content.strip())
                    if value.strip():
                        return value.strip()[:500]
        except Exception:
            logger.warning("RSS description unavailable", exc_info=True)
        return None

    async def feed(self, rss_url: str, count: int) -> tuple[FetchResult, bool]:
        """Convert a podcast feed to the client's JSON envelope.

        The container downloads and parses the feed (container_src/rss.py), since a
        large feed takes far longer to parse than the Worker's CPU budget allows.
        The JSON comes back unparsed for the same reason.

        This deliberately skips CachedUpstream: the feed URL is caller-supplied, so
        sharing its circuit breaker would let a handful of bad URLs take every feed
        (and iTunes) down. Errors are passed through instead, and a stale copy is
        served when the feed can't be fetched or parsed.

        A copy stays fresh for TTL_FEED, or longer when the feed host's max-age
        says so (up to TTL_FEED_MAX). Refetches are conditional on the cached
        copy's validators, so an unchanged feed costs the host a 304 and the
        container no parsing.
        """
        params = {"url": rss_url, "count": str(count)}
        cache_key = f"{FEED_CACHE}?{urlencode(params)}"

        entry = await self.runtime.cache_get(cache_key)
        if entry and time.time() - entry.stored_at < (entry.ttl or TTL_FEED):
            return entry.response, True
        conditional = {}
        if entry and entry.etag:
            conditional["If-None-Match"] = entry.etag
        if entry and entry.last_modified:
            conditional["If-Modified-Since"] = entry.last_modified
        try:
            response = await self.runtime.container_get("/feed", params, conditional)
        except Exception:
            logger.warning("Feed conversion unavailable", exc_info=True)
            if entry:
                return entry.response, True
            raise APIError("Feed service unavailable", 502) from None
        if response.status == 400:
            # The container refused the URL itself (e.g. a private address); a
            # retry or a stale copy won't change that, so it's the caller's error.
            raise APIError(self.feed_error(response), 400)
        if entry and response.status == 304:
            # Unchanged upstream: keep the cached JSON and restart its freshness.
            self.store_feed(cache_key, entry.response, response.headers, entry)
            return entry.response, True
        if response.status >= 300:
            if entry:
                return entry.response, True
            raise APIError(self.feed_error(response), 502)
        self.store_feed(cache_key, response, response.headers)
        return response, False

    def store_feed(self, cache_key, body: FetchResult, meta: dict, previous=None):
        """Cache a converted feed with the upstream validators and lifetime in ``meta``.

        A 304 may omit validators that still apply, so ``previous`` fills them in.
        """
        try:
            max_age = int(meta.get("x-upstream-max-age", 0))
        except ValueError:
            max_age = 0
        ttl = min(max(TTL_FEED, max_age), TTL_FEED_MAX)
        entry = CacheEntry(
            body,
            time.time(),
            ttl,
            meta.get("x-upstream-etag") or (previous.etag if previous else ""),
            meta.get("x-upstream-last-modified") or (previous.last_modified if previous else ""),
        )
        self.runtime.defer(self.runtime.cache_put(cache_key, entry, ttl + STALE_SECONDS))

    @staticmethod
    def feed_error(response: FetchResult) -> str:
        try:
            message = response.json().get("message")
        except (ValueError, AttributeError):
            message = None
        return f"Feed unavailable: {message or f'{response.status} {response.reason}'}"

    async def related(self, podcast_id, limit):
        response, hit = await self.upstream.get(f"{ITUNES}/lookup?id={podcast_id}", TTL_DETAIL)
        source = next(
            (
                p
                for p in response.json().get("results", [])
                if p.get("wrapperType") == "track" and p.get("kind") == "podcast"
            ),
            None,
        )
        data = {"related": [], "sourceId": podcast_id, "matchedBy": "genre"}
        if not source or not source.get("genres"):
            return data, hit
        genre = source["genres"][0]
        response, search_hit = await self.upstream.get(
            f"{ITUNES}/search?media=podcast&term={quote(genre, safe='')}&limit={limit + 1}",
            TTL_DETAIL,
        )
        results = [
            r for r in response.json().get("results", []) if r.get("collectionId") != podcast_id
        ][:limit]
        data["related"] = [
            {
                **pick(r, ["artworkUrl600", "artistName"]),
                "genre": genre,
                **({"trackId": r["collectionId"]} if "collectionId" in r else {}),
                **({"trackName": r["collectionName"]} if "collectionName" in r else {}),
            }
            for r in results
        ]
        return data, hit and search_hit

    async def semantic(self, query, limit):
        data = {"query": query, "results": [], "resultCount": 0}
        ai, index = self.runtime.binding("AI"), self.runtime.binding("VECTORIZE")
        if ai is None or index is None:
            return data
        try:
            embedding = self.runtime.native(
                await ai.run(EMBEDDING_MODEL, self.runtime.options({"text": [query]}))
            )
            if not embedding.get("data"):
                return data
            result = self.runtime.native(
                await index.query(
                    self.runtime.options(embedding["data"][0]),
                    self.runtime.options({"topK": min(limit, 10), "returnMetadata": "all"}),
                )
            )
            data["results"] = [
                {
                    "id": match["id"],
                    "score": match["score"],
                    **{
                        key: value
                        for key, value in (match.get("metadata") or {}).items()
                        if key in {"title", "description", "artworkUrl", "feedUrl"}
                        and isinstance(value, str)
                    },
                }
                for match in result.get("matches", [])
            ]
            data["resultCount"] = len(data["results"])
        except Exception:
            logger.exception("Semantic search unavailable")
        return data

    async def warm(self):
        trending = await self.analytics.trending(10)
        queries = [row["query_normalized"] for row in trending] or WARM_QUERIES
        results = []
        for offset in range(0, len(queries), 5):
            results.extend(
                await asyncio.gather(
                    *(self.search(query, 25) for query in queries[offset : offset + 5]),
                    return_exceptions=True,
                )
            )
            if offset + 5 < len(queries):
                await asyncio.sleep(0.5)
        failed = sum(isinstance(result, Exception) for result in results)
        logger.info(
            "Cache warming completed: %s succeeded, %s failed", len(results) - failed, failed
        )
        return {
            "totalQueries": len(results),
            "successCount": len(results) - failed,
            "failureCount": failed,
        }
