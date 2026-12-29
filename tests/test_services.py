import asyncio
import json
import logging
import sqlite3
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest

from podr.analytics import Analytics
from podr.config import TTL_SEARCH
from podr.runtime import CacheEntry, FetchResult, Runtime


async def test_stale_revalidation_and_circuit_recovery(harness):
    url = "https://itunes.apple.com/search?media=podcast&term=python&limit=15"
    old = {"resultCount": 0, "results": []}
    harness.runtime.cache[url] = CacheEntry(
        FetchResult(json.dumps(old)), time.time() - TTL_SEARCH - 10, TTL_SEARCH
    )
    response = await harness.client.get("/?q=python")
    assert response.json() == old
    assert response.headers["x-cache"] == "HIT"
    await harness.runtime.drain()
    assert (await harness.client.get("/?q=python")).json() == harness.payload
    harness.service.circuit.state = "open"
    harness.service.circuit.last_failure = time.time()
    assert (await harness.client.get("/?q=python")).status_code == 200
    assert (await harness.client.get("/?q=uncached")).status_code == 500
    harness.service.circuit.last_failure -= 31
    assert (await harness.client.get("/?q=uncached")).status_code == 200
    assert harness.service.circuit.state == "closed"


async def test_five_failures_open_circuit(harness):
    harness.upstream.return_value = httpx.Response(503)
    for _ in range(6):
        assert (await harness.client.get("/?q=python")).status_code == 500
    assert harness.upstream.call_count == 5
    assert harness.service.circuit.state == "open"


async def test_rss_description_failures_leave_search_working(harness, caplog):
    """Broken publisher feeds must not rest iTunes or be labelled as its outage."""
    harness.env.FLAGS.get.return_value = "true"
    podcast = {
        "wrapperType": "track",
        "kind": "podcast",
        "trackId": 42,
        "trackName": "Podr",
        "feedUrl": "https://feed.test/rss",
    }
    feed_failures = [
        httpx.Response(404, text="missing"),
        httpx.Response(500, text="down"),
        httpx.Response(503, text="down"),
        httpx.ConnectError("timed out"),
        httpx.ReadTimeout("timed out"),
        httpx.Response(502, text="bad gateway"),
    ]

    def upstream(request):
        if request.url.host == "feed.test":
            outcome = feed_failures.pop(0)
            if isinstance(outcome, Exception):
                raise outcome
            return outcome
        if request.url.path == "/lookup":
            return httpx.Response(200, json={"results": [podcast]})
        return httpx.Response(200, json=harness.payload)

    harness.upstream.side_effect = upstream
    with caplog.at_level(logging.WARNING):
        for _ in range(6):
            response = await harness.client.get("/podcast/42?summary=true")
            assert response.status_code == 200
            assert "summary" not in response.json()

    assert feed_failures == []
    assert harness.service.circuit.state == "closed"
    assert harness.service.circuit.failures == 0
    assert "iTunes API error" not in caplog.text
    assert "Podcast Index" not in caplog.text
    assert "Feed error: 404" in caplog.text

    search = await harness.client.get("/?q=python")
    assert search.status_code == 200
    assert search.json() == harness.payload
    assert harness.service.circuit.state == "closed"


async def test_rss_description_does_not_clear_or_close_the_breaker(harness):
    circuit = harness.service.circuit
    circuit.failures = 4
    harness.upstream.return_value = httpx.Response(
        200, text="<channel><description>Hi there</description></channel>"
    )
    assert await harness.service.rss_description("https://feed.test/rss") == "Hi there"
    assert circuit.failures == 4
    assert circuit.state == "closed"

    circuit.state = "open"
    circuit.last_failure = time.time()
    assert await harness.service.rss_description("https://feed.test/other") == "Hi there"
    assert circuit.state == "open"
    assert circuit.failures == 4
    assert (await harness.client.get("/?q=python")).status_code == 500


async def test_half_open_admits_one_probe(harness):
    circuit = harness.service.circuit
    circuit.failures = 5
    circuit.state = "open"
    circuit.last_failure = time.time() - 31

    started = asyncio.Event()
    release = asyncio.Event()
    fetches = 0
    original = harness.runtime.fetch

    async def fetch(url, **kwargs):
        nonlocal fetches
        fetches += 1
        started.set()
        await release.wait()
        return await original(url, **kwargs)

    harness.runtime.fetch = fetch
    probe = asyncio.create_task(harness.client.get("/?q=probe"))
    try:
        await asyncio.wait_for(started.wait(), timeout=2)
        assert circuit.state == "half-open"
        blocked = asyncio.create_task(harness.client.get("/?q=other"))
        blocked_response = await asyncio.wait_for(blocked, timeout=2)
        assert fetches == 1
        assert blocked_response.status_code == 500
        assert blocked_response.text == "Service temporarily unavailable"
    finally:
        release.set()
    probe_response = await asyncio.wait_for(probe, timeout=2)
    assert probe_response.status_code == 200
    assert circuit.state == "closed"
    assert (await harness.client.get("/?q=later")).status_code == 200
    assert fetches == 2


async def test_failed_probe_reopens_the_breaker(harness):
    circuit = harness.service.circuit
    circuit.failures = 5
    circuit.state = "open"
    circuit.last_failure = time.time() - 31
    harness.upstream.return_value = httpx.Response(503)

    probe = await harness.client.get("/?q=probe")
    assert probe.status_code == 500
    assert "iTunes API error: 503" in probe.text
    assert circuit.state == "open"
    assert harness.upstream.call_count == 1

    blocked = await harness.client.get("/?q=other")
    assert blocked.status_code == 500
    assert blocked.text == "Service temporarily unavailable"
    assert harness.upstream.call_count == 1


async def test_fresh_cache_hit_does_not_consume_the_probe(harness):
    url = "https://itunes.apple.com/search?media=podcast&term=python&limit=15"
    harness.runtime.cache[url] = CacheEntry(
        FetchResult(json.dumps(harness.payload)), time.time(), TTL_SEARCH
    )
    circuit = harness.service.circuit
    circuit.failures = 5
    circuit.state = "open"
    circuit.last_failure = time.time() - 31

    hit = await harness.client.get("/?q=python")
    assert hit.status_code == 200
    assert hit.headers["x-cache"] == "HIT"
    assert circuit.state == "open"
    harness.upstream.assert_not_called()

    recovered = await harness.client.get("/?q=other")
    assert recovered.status_code == 200
    assert circuit.state == "closed"
    harness.upstream.assert_called_once()


async def test_cancelled_probe_does_not_stick_half_open(harness):
    circuit = harness.service.circuit
    circuit.failures = 5
    circuit.state = "open"
    circuit.last_failure = time.time() - 31
    started = asyncio.Event()

    async def hang(url, **kwargs):
        started.set()
        await asyncio.Event().wait()

    harness.runtime.fetch = hang
    task = asyncio.create_task(
        harness.service.upstream.get("https://itunes.apple.com/search?q=1", 10)
    )
    await asyncio.wait_for(started.wait(), timeout=2)
    assert circuit.state == "half-open"
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert circuit.state == "open"

    harness.runtime.fetch = AsyncMock(return_value=FetchResult('{"resultCount":0,"results":[]}'))
    response, hit = await harness.service.upstream.get("https://itunes.apple.com/search?q=2", 10)
    assert hit is False
    assert response.json()["resultCount"] == 0
    assert circuit.state == "closed"


async def test_expired_stale_entry_is_not_served(harness):
    url = "https://itunes.apple.com/search?media=podcast&term=python&limit=15"
    harness.runtime.cache[url] = CacheEntry(FetchResult('{"results":[]}'), 0, TTL_SEARCH)
    response = await harness.client.get("/?q=python")
    assert response.json() == harness.payload
    assert response.headers["x-cache"] == "MISS"


async def test_scheduled_warming(harness):
    harness.service.analytics.trending = AsyncMock(
        return_value=[{"query_normalized": "python", "total_count": 5}]
    )
    result = await harness.service.warm()
    assert result == {"totalQueries": 1, "successCount": 1, "failureCount": 0}
    assert harness.upstream.call_args.args[0].url.params["limit"] == "25"
    harness.service.analytics.trending.return_value = []
    result = await harness.service.warm()
    assert result["totalQueries"] == 10
    harness.upstream.side_effect = httpx.ConnectError("offline")
    harness.service.analytics.trending.return_value = [{"query_normalized": "new"}]
    assert (await harness.service.warm())["failureCount"] == 1


class Database:
    def __init__(self, connection):
        self.connection = connection

    def prepare(self, sql):
        return Statement(self.connection, sql)


class Statement:
    def __init__(self, connection, sql):
        self.connection, self.sql, self.params = connection, sql, ()

    def bind(self, *params):
        self.params = params
        return self

    async def all(self):
        return {"results": [dict(row) for row in self.connection.execute(self.sql, self.params)]}

    async def run(self):
        self.connection.execute(self.sql, self.params)
        return {"success": True}


async def test_real_sql_migrations_tracking_and_geo_fallback(harness):
    connection = sqlite3.connect(":memory:")
    connection.row_factory = sqlite3.Row
    migrations = sorted(Path("migrations").glob("*.sql"))
    for migration in migrations[:2]:
        connection.executescript(migration.read_text())
    connection.execute(
        "INSERT INTO search_queries (query_hash,query_normalized,date) "
        "VALUES ('old', 'old query', '2020-01-01')"
    )
    connection.executescript(migrations[2].read_text())
    assert connection.execute("SELECT country FROM search_queries").fetchone()[0] == ""
    harness.env.DB = Database(connection)
    analytics = harness.service.analytics
    await analytics.track_query("  Python   podcasts ", "us")
    await analytics.track_query("python podcasts", "us")
    await analytics.track_query("python podcasts", "gb")
    await analytics.track_query("python podcasts")
    await analytics.track_query("py tools", "us")
    assert (await analytics.trending(10, "US"))[0]["total_count"] == 2
    assert (await analytics.trending(10, "ZZ"))[0]["total_count"] == 4
    assert await analytics.suggestions("PY", 1) == ["python podcasts"]
    harness.env.FLAGS.get.return_value = "true"
    response = await harness.client.get("/trending?country=us&limit=1")
    assert response.json()["country"] == "US"
    assert response.json()["trending"] == [{"query": "python podcasts", "count": 2}]
    assert (await harness.client.get("/trending?country=USA")).json()["country"] == "global"
    assert (await harness.client.get("/suggest?q=py&limit=1")).json()["suggestions"] == [
        "python podcasts"
    ]
    assert (await harness.client.get("/suggest?q=p")).json()["suggestions"] == []
    connection.close()


async def test_suggestions_escape_like_wildcards(harness):
    connection = sqlite3.connect(":memory:")
    connection.row_factory = sqlite3.Row
    for migration in sorted(Path("migrations").glob("*.sql")):
        connection.executescript(migration.read_text())
    harness.env.DB = Database(connection)
    analytics = harness.service.analytics
    for query in ("python podcasts", "100 days", "100% pure", "cat show", "c_t show", r"a\b test"):
        await analytics.track_query(query, "us")

    assert await analytics.suggestions("%%", 10) == []
    assert await analytics.suggestions("__", 10) == []
    assert await analytics.suggestions("100%", 10) == ["100% pure"]
    assert await analytics.suggestions("c_t", 10) == ["c_t show"]
    assert await analytics.suggestions(r"a\b", 10) == [r"a\b test"]

    harness.env.FLAGS.get.return_value = "true"
    response = await harness.client.get("/suggest", params={"q": "%%"})
    assert response.status_code == 200
    assert response.json() == {"suggestions": [], "query": "%%"}
    connection.close()


async def test_binding_failures_are_best_effort():
    db = SimpleNamespace(prepare=lambda _: (_ for _ in ()).throw(RuntimeError("offline")))
    analytics = Analytics(Runtime(SimpleNamespace(DB=db)))
    assert await analytics.trending() == []
    assert await analytics.suggestions("py", 5) == []
    await analytics.track_query("python")


async def test_rss_stops_reading_at_first_episode(harness):
    class Feed(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield b"<channel><description>Channel summary</description><it"
            yield b"em>"
            raise AssertionError("Episode payload must not be consumed")

    harness.upstream.return_value = httpx.Response(200, stream=Feed())
    assert await harness.service.rss_description("https://feed.test/rss") == "Channel summary"


@pytest.mark.parametrize(
    "item_open",
    [
        b'<item rdf:about="https://example.com/ep1">',
        b'<item id="1">',
        b"<ITEM>",
    ],
)
async def test_rss_stops_reading_at_attributed_or_uppercase_item_tag(harness, item_open):
    class Feed(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield b"<channel><description>Channel summary</description>"
            yield item_open
            raise AssertionError("Episode payload must not be consumed")

    harness.upstream.return_value = httpx.Response(200, stream=Feed())
    assert await harness.service.rss_description("https://feed.test/rss") == "Channel summary"


@pytest.mark.parametrize(
    "parts",
    [
        (b"<i", b"te", b"m>"),
        (b"<", b"i", b"t", b"e", b"m", b" "),
        (b"<I", b"TE", b"M/"),
    ],
)
async def test_rss_stops_reading_when_item_tag_spans_multiple_chunks(harness, parts):
    class Feed(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield b"<channel><description>Channel summary</description>"
            for part in parts:
                yield part
            raise AssertionError("Episode payload must not be consumed")

    harness.upstream.return_value = httpx.Response(200, stream=Feed())
    assert await harness.service.rss_description("https://feed.test/rss") == "Channel summary"


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        (
            "<rss><channel><description>Show summary</description>"
            '<item rdf:about="https://example.com/ep1">'
            "<itunes:summary>Episode summary</itunes:summary></item></channel></rss>",
            "Show summary",
        ),
        (
            "<rss><channel><title>Show</title><items>3</items>"
            '<item id="1"><description>Episode description</description></item></channel></rss>',
            None,
        ),
        (
            "<rss><channel><title>Show</title>"
            "<description>Show description</description>"
            "<ITEM><itunes:summary>Episode summary</itunes:summary></ITEM></channel></rss>",
            "Show description",
        ),
    ],
)
async def test_rss_description_ignores_attributed_and_uppercase_item_tags(harness, body, expected):
    harness.upstream.return_value = httpx.Response(200, text=body)
    assert await harness.service.rss_description("https://feed.test/rss") == expected


@pytest.mark.parametrize(
    ("chunks", "expected"),
    [
        (
            [
                b"<rss><channel><description><![CDATA[About <item> tags",
                b" in RSS]]></description><item>",
            ],
            "About <item> tags in RSS",
        ),
        (
            [
                b"<rss><channel><!-- Add each <it",
                b"em> below --><description>Real show summary</description>",
                b"<item>",
            ],
            "Real show summary",
        ),
        (
            [
                b'<rss><channel><?xml-stylesheet title="<item>"?>',
                b"<description>PI safe</description><item>",
            ],
            "PI safe",
        ),
        (
            [
                b"<rss><channel><image><title><![CDATA[<ITEM id='1'> logo",
                b"]]></title></image><itunes:summary>After image</itunes:summary>",
                b"<item>",
            ],
            "After image",
        ),
        (
            # CDATA opener and closer split across chunks.
            [
                b"<rss><channel><description><!",
                b"[CDAT",
                b"A[Keep <item> text]",
                b"]></description><item>",
            ],
            "Keep <item> text",
        ),
        (
            # "<!-->" must not close the comment before the real "-->".
            [
                b"<rss><channel><!--",
                b"> <item> still comment -->",
                b"<description>After comment</description><item>",
            ],
            "After comment",
        ),
    ],
)
async def test_rss_header_ignores_item_tags_in_xml_sections(harness, chunks, expected):
    class Feed(httpx.AsyncByteStream):
        async def __aiter__(self):
            for chunk in chunks:
                yield chunk
            raise AssertionError("Episode payload must not be consumed")

    harness.upstream.return_value = httpx.Response(200, stream=Feed())
    assert await harness.service.rss_description("https://feed.test/rss") == expected


async def test_rss_description_with_unclosed_tags_is_linear(harness):
    body = (
        "<rss><channel>"
        + "<description>" * 20_000
        + "<itunes:summary>Found</itunes:summary></channel>"
    )
    harness.upstream.return_value = httpx.Response(200, text=body)
    start = time.perf_counter()
    assert await harness.service.rss_description("https://feed.test/slow") == "Found"
    assert time.perf_counter() - start < 1


@pytest.mark.parametrize(
    ("channel", "expected"),
    [
        (
            "<itunes:summary>\n    <![CDATA[<p>Hello</p>]]>\n  </itunes:summary>",
            "<p>Hello</p>",
        ),
        ("<description>News &amp; Politics &#8212; daily</description>", "News & Politics — daily"),
        ("<description><![CDATA[Fish &amp; Chips]]></description>", "Fish &amp; Chips"),
        (
            "<description><![CDATA[foo]]]]><![CDATA[>bar]]></description>",
            "foo]]>bar",
        ),
        (
            "<description><![CDATA[Part 1]]> &amp; <![CDATA[Part 2]]></description>",
            "Part 1 & Part 2",
        ),
        (
            "<description>Intro <![CDATA[a &amp; b]]> &amp; outro</description>",
            "Intro a &amp; b & outro",
        ),
        (
            "<description><![CDATA[Show notes with </description> literal]]></description>",
            "Show notes with </description> literal",
        ),
        (
            "<itunes:summary><![CDATA[Part 1 </itunes:summary>]]>"
            " &amp; <![CDATA[Part 2]]></itunes:summary>",
            "Part 1 </itunes:summary> & Part 2",
        ),
        (
            "<description><![CDATA[Unclosed </description>",
            None,
        ),
        (
            "<!-- <description>Commented out</description> --><description>Real show</description>",
            "Real show",
        ),
        (
            "<description><!-- <![CDATA[ -->Inside</description>",
            "Inside",
        ),
        (
            "<description>Start <!-- </description> -->end</description>",
            "Start end",
        ),
        (
            "<description><![CDATA[Keep <!-- literal --> comment]]></description>",
            "Keep <!-- literal --> comment",
        ),
        (
            "<?meta <description>Draft</description>?>"
            "<description>Show <?editor note?>notes</description>",
            "Show notes",
        ),
        (
            "<image><description>Logo</description></image>"
            "<description>Real channel summary</description>",
            "Real channel summary",
        ),
        (
            "<image><description>Logo</description></image>",
            None,
        ),
        (
            "<textInput><description>Search box</description></textInput>"
            "<description>Show notes</description>",
            "Show notes",
        ),
        (
            '<itunes:summary xml:lang="en">Attributed summary</itunes:summary>',
            "Attributed summary",
        ),
        (
            '<description data-note="a>b">Quoted attr</description >',
            "Quoted attr",
        ),
        (
            "<description/><description>After self-closing</description>",
            "After self-closing",
        ),
    ],
)
async def test_rss_description_reads_the_text_not_the_markup(harness, channel, expected):
    harness.upstream.return_value = httpx.Response(200, text=f"<rss><channel>{channel}</channel>")
    assert await harness.service.rss_description("https://feed.test/rss") == expected


@pytest.mark.parametrize("body", ["<html>Service Unavailable</html>", "", "null", "[1]"])
async def test_a_200_that_is_not_a_json_object_is_not_cached(harness, body):
    # It was cached for the TTL plus a day of staleness, and every request
    # for that search or podcast was a 500 until it expired.
    harness.upstream.return_value = httpx.Response(200, text=body)
    assert (await harness.client.get("/?q=python")).status_code == 500
    await harness.runtime.drain()
    assert harness.runtime.cache == {}
    assert harness.service.circuit.failures == 1
    harness.upstream.return_value = httpx.Response(200, json=harness.payload)
    response = await harness.client.get("/?q=python")
    assert response.status_code == 200
    assert response.json() == harness.payload


def test_drain_returns_when_a_deferred_task_has_already_finished():
    # A finished task stays in runtime.tasks until its done callback runs, and
    # drain() spun on it without ever yielding to the loop. Any test whose
    # deferred work finished before drain() (an analytics write after an
    # error, for one) hung. A child process, so a regression fails, not hangs.
    import subprocess
    import sys

    scenario = """
import asyncio
from podr.runtime import Runtime

async def main():
    runtime = Runtime()
    finished = asyncio.ensure_future(asyncio.sleep(0))
    await finished
    runtime.tasks.add(finished)  # As if its discard callback were pending.
    await runtime.drain()

asyncio.run(main())
"""
    src = str(Path(__file__).parents[1] / "src")
    subprocess.run([sys.executable, "-c", scenario], check=True, timeout=10, cwd=src)
