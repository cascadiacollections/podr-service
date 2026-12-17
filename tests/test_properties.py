"""Property-based tests for the code that reads caller- and publisher-controlled input.

Feed XML comes from anyone who can publish a podcast, and the query string from
anyone who can reach the API. The example tests pin known cases. These generate
inputs and check the contracts callers rely on: parsing fails only with the
error the route turns into a 4xx, and what it returns keeps its shape.
"""

import asyncio
import codecs
import encodings
import encodings.aliases
import ipaddress
import json
import pkgutil
import re
from datetime import datetime, timedelta, timezone
from urllib.parse import urlsplit
from xml.sax.saxutils import escape, quoteattr

from hypothesis import HealthCheck, example, given, settings
from hypothesis import strategies as st

from container_src.egress import is_public
from container_src.rss import DESCRIPTION_LIMIT, FeedError, _date, _duration, parse_feed
from podr.config import FEED_MAX_COUNT
from podr.validation import (
    APIError,
    clamped_limit,
    feed_count,
    feed_url,
    genre_id,
    parse_integer,
    podcast_id,
    query_text,
    search_limit,
)

ITUNES_NS = 'xmlns:itunes="http://www.itunes.com/dtds/podcast-1.0.dtd"'
ITEM_KEYS = {"title", "pubDate", "link", "guid", "author", "thumbnail", "description", "enclosure"}
ISO_UTC = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$")

# Characters XML 1.0 allows in content: tab, newline, carriage return, and the
# rest of the BMP and beyond minus surrogates and U+FFFE/U+FFFF.
xml_text = st.text(
    st.characters(
        codec="utf-8",
        exclude_categories=("Cs",),
        exclude_characters="￾￿",
    ).filter(lambda c: c in "\t\n\r" or c >= " "),
    max_size=40,
)

offsets = st.integers(min_value=-23 * 60 - 59, max_value=23 * 60 + 59).map(
    lambda minutes: timezone(timedelta(minutes=minutes))
)
datetimes = st.datetimes(
    min_value=datetime(1, 1, 1), max_value=datetime(9999, 12, 31, 23, 59, 59), timezones=offsets
)
dates = st.one_of(
    xml_text,
    datetimes.map(lambda d: d.strftime("%a, %d %b %Y %H:%M:%S %z")),
    datetimes.map(datetime.isoformat),
    datetimes.map(lambda d: d.strftime("%Y-%m-%dT%H:%M:%SZ")),
)
durations = st.one_of(
    xml_text,
    st.integers(min_value=-(10**30), max_value=10**30).map(str),
    st.floats(allow_nan=True, allow_infinity=True).map(str),
    st.from_regex(r"\A\d{1,3}(:\d{1,2}){0,2}\Z"),
)
links = st.one_of(
    xml_text,
    st.sampled_from(
        ["https://cdn/ep.mp3", "/relative.mp3", "../up.mp3", "//host/x", "http://[oops"]
    ),
)


@st.composite
def rss_items(draw) -> dict:
    return {
        "title": draw(xml_text),
        "pubDate": draw(dates),
        "duration": draw(durations),
        "link": draw(links),
        "description": draw(st.one_of(xml_text, st.just("<b>x</b>" * 200))),
    }


def render(channel_title: str, items: list[dict], base: str) -> str:
    body = "".join(
        f"<item><title>{escape(i['title'])}</title><pubDate>{escape(i['pubDate'])}</pubDate>"
        f"<itunes:duration>{escape(i['duration'])}</itunes:duration>"
        f"<link>{escape(i['link'])}</link>"
        f'<enclosure url={quoteattr(i["link"])} type="audio/mpeg"/>'
        f"<description>{escape(i['description'])}</description></item>"
        for i in items
    )
    return (
        f'<rss version="2.0" {ITUNES_NS}><channel xml:base={quoteattr(base)}>'
        f"<title>{escape(channel_title)}</title>{body}</channel></rss>"
    )


def xml_normalized(value: str) -> str:
    """Text as an XML parser reports it: line endings become \\n (XML 1.0 §2.11)."""
    return value.replace("\r\n", "\n").replace("\r", "\n")


def check_envelope(data: dict, count: int) -> None:
    assert data["status"] == "ok"
    assert len(data["items"]) <= count
    assert len(data["feed"]["description"]) <= DESCRIPTION_LIMIT
    for item in data["items"]:
        assert set(item) == ITEM_KEYS
        assert len(item["description"]) <= DESCRIPTION_LIMIT
        assert isinstance(item["enclosure"]["duration"], int | str)
    # The /feed route returns this as JSON, so it must serialize.
    json.dumps(data)


@settings(suppress_health_check=[HealthCheck.too_slow])
@given(
    title=xml_text,
    items=st.lists(rss_items(), max_size=8),
    count=st.integers(min_value=1, max_value=FEED_MAX_COUNT),
    encoding=st.sampled_from(["utf-8", "utf-16", "iso-8859-1", "shift_jis", "utf8", "big5"]),
    base=links,
)
def test_generated_rss_keeps_every_field_and_its_shape(title, items, count, encoding, base):
    document = render(title, items, base)
    try:
        encoded = f'<?xml version="1.0" encoding="{encoding}"?>{document}'.encode(encoding)
    except UnicodeEncodeError:
        encoding = "utf-8"
        encoded = f'<?xml version="1.0" encoding="utf-8"?>{document}'.encode()
    # Some codecs are lossy one way: shift_jis writes U+00A5 as 0x5C, which
    # reads back as a backslash. Expect what the encoding can carry.
    title = title.encode(encoding).decode(encoding)
    items = [{k: v.encode(encoding).decode(encoding) for k, v in i.items()} for i in items]

    data = parse_feed(encoded, count, "https://feed.example/rss")

    check_envelope(data, count)
    assert data["feed"]["title"] == xml_normalized(title).strip()
    assert len(data["items"]) == min(len(items), count)
    # Ordering may change which items survive the cut, but never their titles.
    titles = {xml_normalized(i["title"]).strip() for i in items}
    assert {i["title"] for i in data["items"]} <= titles


@given(st.binary(max_size=2048), st.integers(min_value=1, max_value=FEED_MAX_COUNT))
@example(b'<?xml version="1.0" encoding="utf-16"?><rss/>', 1)
@example(b'<!DOCTYPE r [<!ENTITY a "aaaa">]><rss><channel/></rss>', 1)
@example(b'\xef\xbb\xbf<?xml version="1.0" encoding="latin-1"?><rss><channel/></rss>', 1)
def test_arbitrary_bytes_fail_only_as_feed_error(xml, count):
    # Anything else escapes the /feed handler as a 500.
    try:
        data = parse_feed(xml, count)
    except FeedError:
        return
    check_envelope(data, count)


@given(
    prefix=st.sampled_from(
        [b"", b'<?xml version="1.0"?>', b'<?xml version="1.0" encoding="shift_jis"?>']
    ),
    body=st.binary(max_size=512),
)
def test_rss_shaped_bytes_fail_only_as_feed_error(prefix, body):
    xml = prefix + b"<rss><channel><item><title>" + body + b"</title></item></channel></rss>"
    try:
        check_envelope(parse_feed(xml, 5), 5)
    except FeedError:
        pass


# Every name codecs.lookup knows, so a declaration can name any Python codec,
# not just the character sets feeds use.
codec_names = sorted(
    {m.name for m in pkgutil.iter_modules(encodings.__path__)} | set(encodings.aliases.aliases)
)


@given(
    encoding=st.one_of(st.sampled_from(codec_names), st.text(max_size=20)),
    bom=st.booleans(),
    body=st.binary(max_size=512),
)
@example(encoding="rot13", bom=False, body=b"")
@example(encoding="undefined", bom=False, body=b"")
@example(encoding="\x00", bom=False, body=b"")
def test_any_declared_encoding_fails_only_as_feed_error(encoding, bom, body):
    declaration = f'<?xml version="1.0" encoding="{encoding}"?>'.encode("utf-8", "replace")
    xml = (codecs.BOM_UTF8 if bom else b"") + declaration + b"<rss><channel><title>"
    try:
        check_envelope(parse_feed(xml + body + b"</title></channel></rss>", 5), 5)
    except FeedError:
        pass


@given(dates)
@example("0001-01-01T00:00:00+01:00")
@example("9999-12-31T23:59:59-01:00")
@example("Tue, 01 Jan 999 00:00:00 +0000")
def test_dates_never_raise_and_are_utc_or_verbatim(value):
    text, parsed = _date(value)
    if parsed is None:
        assert text == value
    else:
        assert ISO_UTC.match(text)
        assert parsed.utcoffset() == timedelta(0)


@given(durations)
@example("²")
@example("9" * 5000)
def test_durations_never_raise(value):
    result = _duration(value)
    assert isinstance(result, int) or result == value.strip()


# --- Episode identity ---------------------------------------------------------

identity_items = st.lists(
    st.fixed_dictionaries(
        {
            "guid": st.sampled_from(["", "a", "b", "a#x"]),
            "pubDate": st.sampled_from(["", "Wed, 01 Jan 2025 00:00:00 GMT", "soon", "2024-06-01"]),
            "link": st.sampled_from(["", "https://cdn/1.mp3", "https://cdn/2.mp3"]),
            "title": st.sampled_from(["", "One", "Two"]),
        }
    ),
    max_size=12,
)


def render_identity(items: list[dict]) -> bytes:
    body = "".join(
        f"<item><title>{i['title']}</title><pubDate>{i['pubDate']}</pubDate>"
        + (f"<guid>{i['guid']}</guid>" if i["guid"] else "")
        + (f'<enclosure url="{i["link"]}"/>' if i["link"] else "")
        + "</item>"
        for i in items
    )
    return f"<rss><channel><title>T</title>{body}</channel></rss>".encode()


@given(identity_items)
def test_guids_are_distinct_and_survive_a_new_episode(items):
    """Played marks and the queue are keyed by guid, so none may repeat, and a
    new episode at the top must not change any other episode's guid."""
    before = [i["guid"] for i in parse_feed(render_identity(items), FEED_MAX_COUNT)["items"]]
    named = [guid for guid in before if guid]
    assert len(set(named)) == len(named)
    newest = {"guid": "new", "pubDate": "Fri, 01 Jan 9999 00:00:00 GMT", "link": "", "title": ""}
    after = parse_feed(render_identity([newest, *items]), FEED_MAX_COUNT)["items"]
    assert [i["guid"] for i in after] == ["new", *before]


# --- Query-string validation -------------------------------------------------

query_values = st.one_of(
    st.none(), st.text(max_size=300), st.from_regex(r"\A\s*[+-]?\d{1,25}\w*\Z")
)


@given(query_values)
@example("9" * 5000)
@example("-" + "0" * 5000 + "15")
def test_validators_fail_only_with_api_error(value):
    # An APIError becomes a 400; any other exception is a 500.
    for validate in (query_text, search_limit, genre_id, podcast_id, feed_url, feed_count):
        try:
            validate(value)
        except APIError as exc:
            assert 400 <= exc.status < 500


@given(query_values, st.integers(min_value=-5, max_value=500))
@example("0" * 5000 + "15px", 1)
@example("1" + "0" * 29 + "1", 0)
def test_parse_integer_reads_only_a_leading_integer(value, default):
    result = parse_integer(value, default)
    match = re.match(r"\s*([+-]?)0*([0-9]+)", value or "")
    if match and len(match[2]) > 30:  # Saturates; see the next property.
        assert abs(result) > 2**63
    else:
        assert result == (int(match[1] + match[2]) if match else default)


@given(st.integers(min_value=31, max_value=6000), st.sampled_from(["", "+", "-"]))
def test_parse_integer_keeps_very_long_numbers_out_of_range(digits, sign):
    result = parse_integer(sign + "9" * digits)
    assert result is not None and abs(result) > 2**63
    assert (result < 0) == (sign == "-")


@given(query_values)
def test_accepted_values_are_in_range(value):
    try:
        assert 1 <= search_limit(value) <= 200
    except APIError:
        pass
    try:
        assert 0 < podcast_id(value) < 2**63
    except APIError:
        pass
    assert 1 <= feed_count(value) <= FEED_MAX_COUNT


bounds = st.integers(min_value=1, max_value=100)


@given(query_values, bounds, bounds)
def test_clamped_limit_stays_within_bounds(value, default, maximum):
    assert 1 <= clamped_limit(value, default, maximum) <= max(maximum, 1)


@given(st.one_of(st.text(max_size=300), st.from_regex(r"\A[a-zA-Z][a-zA-Z0-9+.-]*://\S*\Z")))
def test_accepted_feed_urls_are_absolute_http(value):
    try:
        accepted = feed_url(value)
    except APIError:
        return
    parts = urlsplit(accepted)
    assert parts.scheme in {"http", "https"}
    assert parts.hostname


# --- Egress allow-list ---------------------------------------------------------

ipv4 = st.integers(min_value=0, max_value=2**32 - 1).map(ipaddress.IPv4Address)


@given(ipv4)
def test_ipv6_forms_carrying_ipv4_are_judged_by_it(address):
    """An IPv6 literal that embeds a blocked IPv4 address must not get through."""
    embedded = int(address)
    for form in (
        0xFFFF << 32 | embedded,  # ::ffff:a.b.c.d (mapped)
        0x0064FF9B << 96 | embedded,  # 64:ff9b::a.b.c.d (NAT64)
        embedded,  # ::a.b.c.d (IPv4-compatible)
        0xFFFF << 48 | embedded,  # ::ffff:0:a.b.c.d (SIIT)
    ):
        assert is_public(ipaddress.IPv6Address(form)) == is_public(address), hex(form)


@given(st.integers(min_value=0, max_value=2**128 - 1).map(ipaddress.IPv6Address))
def test_public_ipv6_is_never_private_or_multicast(address):
    if is_public(address):
        assert not address.is_private
        assert not address.is_multicast
        assert not address.is_loopback
        assert not address.is_link_local
        assert not address.is_site_local


codings = st.sampled_from(["gzip", "x-gzip", "deflate", "deflate-raw", "identity"])


def compressed(body: bytes, coding: str, level: int) -> tuple[bytes, str]:
    import gzip
    import zlib

    if coding in {"gzip", "x-gzip"}:
        return gzip.compress(body, level), coding
    if coding == "deflate":
        return zlib.compress(body, level), coding
    if coding == "deflate-raw":
        packer = zlib.compressobj(level, wbits=-zlib.MAX_WBITS)
        return packer.compress(body) + packer.flush(), "deflate"
    return body, coding


async def decode_all(wire: bytes, coding: str, cut: int) -> list[bytes]:
    import httpx

    from container_src.main import decoded_bytes

    # Two network reads, split anywhere, as a socket might deliver them.
    class Reads(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield wire[:cut]
            yield wire[cut:]

    response = httpx.Response(200, stream=Reads(), headers={"content-encoding": coding})
    return [piece async for piece in decoded_bytes(response)]


@given(
    st.one_of(st.binary(max_size=4096), st.integers(0, 300_000).map(bytes)),
    codings,
    st.integers(0, 9),
    st.integers(0, 4096),
)
def test_decoding_round_trips_in_bounded_pieces(body, coding, level, cut):
    from container_src.main import DECODE_STEP

    wire, header = compressed(body, coding, level)
    pieces = asyncio.run(decode_all(wire, header, min(cut, len(wire))))
    assert b"".join(pieces) == body
    # Identity passes the network's reads through; only inflating is bounded.
    assert header == "identity" or all(len(piece) <= DECODE_STEP for piece in pieces)


@given(st.binary(max_size=2048), st.sampled_from(["gzip", "deflate"]), st.integers(0, 2048))
def test_corrupt_compressed_bodies_fail_only_as_decoding_errors(wire, coding, cut):
    import httpx

    try:
        asyncio.run(decode_all(wire, coding, min(cut, len(wire))))
    except httpx.DecodingError:
        pass


@given(
    charset=st.one_of(st.sampled_from(codec_names), st.text(max_size=20)),
    body=st.binary(max_size=512),
)
@example(charset="base64", body=b"\xff")
@example(charset="punycode", body=b"\xff")
@example(charset="ascii", body=b"\xff")
@example(charset="\x00", body=b"\xff")
def test_any_content_type_charset_fails_only_as_feed_error(charset, body):
    # No declaration, so the Content-Type charset applies to bytes that aren't UTF-8.
    xml = b"<rss><channel><title>" + body + b"</title></channel></rss>"
    try:
        check_envelope(parse_feed(xml, 5, charset=charset), 5)
    except FeedError:
        pass
