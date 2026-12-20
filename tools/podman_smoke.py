"""Exercise the built proxy app without a listener or upstream network."""

import asyncio
from importlib import import_module

import httpx
from fastapi import FastAPI

# The Dockerfile installs the proxy as top-level main, not container_src.main.
app: FastAPI = import_module("main").app

FEED_URL = "https://fixture.invalid/show.xml"
RSS = b"""<rss version="2.0"><channel><title>Smoke Show</title>
<item><guid>ep-1</guid><title>First Episode</title>
<enclosure url="episode.mp3" type="audio/mpeg" length="123" />
</item></channel></rss>"""


def upstream(request: httpx.Request) -> httpx.Response:
    assert request.method == "GET" and str(request.url) == FEED_URL, request
    return httpx.Response(200, content=RSS, headers={"content-type": "application/rss+xml"})


async def smoke() -> None:
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(transport=httpx.MockTransport(upstream)) as fixture,
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://proxy"
        ) as client,
    ):
        app.state.client = fixture
        health = await client.get("/health")
        health.raise_for_status()
        assert health.json() == {"status": "healthy"}, health.text

        response = await client.get("/feed", params={"url": FEED_URL})
        response.raise_for_status()
        result = response.json()
        assert result["feed"]["title"] == "Smoke Show", result
        (episode,) = result["items"]
        assert episode["title"] == "First Episode", episode
        assert episode["enclosure"]["link"] == "https://fixture.invalid/episode.mp3", episode
    print("Proxy image smoke passed: /health and /feed (local fixture)")


if __name__ == "__main__":
    asyncio.run(smoke())
