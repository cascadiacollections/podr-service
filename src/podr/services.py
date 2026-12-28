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


def _find_closing_tag(text: str, tag: str, start: int) -> int:
    """Find ``</tag>`` at or after ``start``, skipping any CDATA sections."""
    close = f"</{tag}>"
    pos = start
    while True:
        end = text.find(close, pos)
        if end == -1:
            return -1
        cdata_start = text.find("<![CDATA[", pos)
        if cdata_start == -1 or end < cdata_start:
            return end
        cdata_end = text.find("]]>", cdata_start + 9)
        if cdata_end == -1:
            return -1
        pos = cdata_end + 3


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
                # find(), not a lazy regex: with no closing tag the regex
                # rescanned to the end from every opening one.
                start = channel.find(f"<{tag}>")
                content_start = start + len(tag) + 2 if start != -1 else -1
                end = _find_closing_tag(channel, tag, content_start) if start != -1 else -1
                if end != -1:
                    # Feeds indent CDATA sections and may split them (e.g. to
                    # escape "]]>"); text outside CDATA is still XML-escaped.
                    value = channel[content_start:end].strip()
                    parts: list[str] = []
                    pos = 0
                    while (cdata_start := value.find("<![CDATA[", pos)) != -1:
                        cdata_end = value.find("]]>", cdata_start + 9)
                        if cdata_end == -1:
                            break
                        parts.append(html.unescape(value[pos:cdata_start]))
                        parts.append(value[cdata_start + 9 : cdata_end])
                        pos = cdata_end + 3
                    parts.append(html.unescape(value[pos:]))
                    value = "".join(parts)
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
