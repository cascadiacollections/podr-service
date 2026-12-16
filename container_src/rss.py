"""Podcast feed parsing: RSS 2.0 or Atom XML to the JSON envelope the Podr client reads.

The envelope keeps the shape rss2json used, which the client already accepts:
``{"status": "ok", "feed": {...}, "items": [...]}``, where each item carries
``title``, ``pubDate``, ``guid``, ``link`` and ``enclosure {link, type, length,
duration}``. Items come back newest first, because the client shows them in the
order it receives them.

Links, enclosures and artwork are resolved against the URL the feed was fetched
from (after redirects) and any Atom ``xml:base``, so relative URLs work. Future
dates sort as the fetch time: they can't be trusted, so future-dated items keep
the publisher's order among themselves instead of ranking by how far ahead they
claim to be. Their ``pubDate`` is still reported as written, because a stateless
parser has no first-seen time to report instead.

This runs in the container rather than the Worker: a big feed (Radiolab is about
5 MB) takes far longer to parse than the Worker's CPU budget allows.
"""

import codecs
import html
import re
import xml.etree.ElementTree as ET
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from urllib.parse import urljoin
from xml.parsers import expat

DESCRIPTION_LIMIT = 500

ATOM = "{http://www.w3.org/2005/Atom}"
ITUNES = "{http://www.itunes.com/dtds/podcast-1.0.dtd}"
CONTENT = "{http://purl.org/rss/1.0/modules/content/}"
MEDIA = "{http://search.yahoo.com/mrss/}"
XML_BASE = "{http://www.w3.org/XML/1998/namespace}base"

# [^<>], not [^>]: an unclosed "<" must not rescan to the end from every later
# "<", which made a long run of them quadratic.
_TAGS = re.compile(r"<[^<>]*>")
_DECLARATION = re.compile(rb"^(\xef\xbb\xbf)?\s*<\?xml\b[^>]*?\bencoding\s*=\s*[\"']([^\"']*)[\"']")
_SPACE = re.compile(r"\s+")
_MONTHS = {
    name[:3]: name
    for name in (
        "january february march april may june july august september october november december"
    ).split()
}
_MONTH_WORD = re.compile(r"\b[A-Za-z]{3,}\b\.?")
_TWELVE_HOUR = re.compile(r"\b(\d{1,2}):(\d{2})(?::(\d{2}))?\s*([AaPp])\.?[Mm]\b\.?")
_DATE_ONLY = re.compile(r"^(?:[A-Za-z]+\.?,?\s+)?\d{1,2}\s+[A-Za-z]{3}\s+\d{2,4}$")
_EXPAT_ENCODINGS = {"UTF-8", "UTF-16", "UTF-16BE", "UTF-16LE", "ISO-8859-1", "US-ASCII"}
# Python codecs that no document is written in. punycode decodes in quadratic
# time, so a feed declaring it held a parse thread for minutes per megabyte.
_NOT_CHARSETS = {"idna", "punycode", "raw-unicode-escape", "undefined", "unicode-escape"}


class FeedError(ValueError):
    """The document is not a feed we can read."""


def parse_feed(
    xml: bytes, count: int, url: str = "", base: str | None = None, charset: str | None = None
) -> dict:
    """Parse feed bytes into the client's envelope, keeping the newest ``count`` items.

    ``url`` is the requested feed URL, reported as ``feed.url``. ``base``, the URL
    the feed was actually served from, resolves relative URLs; it defaults to ``url``.
    ``charset`` is the one the feed host's Content-Type named, if any.
    """
    document = _expat_input(xml, charset)
    _reject_entity_declarations(document)
    try:
        root = ET.fromstring(document)
    except (ET.ParseError, ValueError) as exc:
        raise FeedError(f"Feed is not valid XML: {exc}") from None

    root_base = _base(root, url if base is None else base)
    if root.tag == f"{ATOM}feed":
        feed = _atom_feed(root, root_base)
        items = [_atom_entry(e, _base(e, root_base)) for e in root.iter(f"{ATOM}entry")]
    else:
        channel = root.find("channel") if root.tag == "rss" else None
        if channel is None:
            raise FeedError("Feed has no RSS channel or Atom feed element")
        channel_base = _base(channel, root_base)
        feed = _rss_channel(channel, channel_base)
        items = [_rss_item(i, _base(i, channel_base)) for i in channel.iter("item")]

    feed["url"] = url
    return {"status": "ok", "feed": feed, "items": _newest_first(items)[:count]}


def _expat_input(xml: bytes, charset: str | None = None) -> bytes | str:
    """The document in a form expat reads.

    expat handles UTF-8, UTF-16, Latin-1 and ASCII itself, but refuses multi-byte
    encodings such as Shift_JIS, GB2312, Big5 and EUC-KR, which real CJK feeds
    declare. Those are decoded here and handed over as text, the declaration
    relabelled UTF-8 so expat doesn't apply the encoding a second time.
    """
    declared = _DECLARATION.match(xml)
    if not declared:
        return _undeclared(xml, charset)
    # A UTF-8 byte order mark outranks the declaration, as in XML 1.0 Appendix F
    # and browsers: the file was saved as UTF-8 and mislabelled. Trusting the
    # label turned Latin-1 text into mojibake and failed decoded encodings outright.
    if declared[1]:
        return xml[: declared.start(2)] + b"UTF-8" + xml[declared.end(2) :]
    name = declared[2].decode("ascii", "replace").strip()
    try:
        codec = codecs.lookup(name).name
    # ValueError: a NUL in the name ("embedded null character"), a 500 before.
    except (LookupError, ValueError):
        codec = None
    if codec is None or codec in _NOT_CHARSETS:
        raise FeedError(f"Feed declares an unknown encoding: {name!r}")
    # expat knows these by their exact names only. An alias such as "utf8" or
    # "UTF_8" reached pyexpat's single-byte fallback, which refused every
    # non-ASCII character, so it is decoded here like any other encoding.
    if codec.startswith("utf-16") or name.upper() in _EXPAT_ENCODINGS:
        return xml
    # The declaration is ASCII, and so is this part of every such encoding.
    relabelled = xml[: declared.start(2)] + b"UTF-8" + xml[declared.end(2) :]
    try:
        return relabelled.decode(codec)
    except UnicodeError as exc:
        raise FeedError(f"Feed is not valid {name}: {exc}") from None
    except LookupError:
        # A bytes-to-bytes codec such as "base64" or "zlib" refuses to decode to
        # text; that escaped the /feed handler as a 500.
        raise FeedError(f"Feed declares an unknown encoding: {name!r}") from None


def _undeclared(xml: bytes, charset: str | None) -> bytes | str:
    """A document that names no encoding: UTF-8 or UTF-16 to expat, which reads
    those, else the charset of its Content-Type.

    A Latin-1 or Windows-1252 feed served as ``text/xml; charset=ISO-8859-1``
    without an XML declaration failed as "not well-formed" at its first accented
    letter. The header is used only when the bytes are not UTF-8: servers add a
    default charset to UTF-8 feeds too.
    """
    if not charset or xml.startswith((b"\xef\xbb\xbf", b"\xfe\xff", b"\xff\xfe")):
        return xml
    try:
        xml.decode("utf-8")
    except UnicodeDecodeError:
        pass
    else:
        return xml
    try:
        codec = codecs.lookup(charset).name
    except (LookupError, ValueError):
        return xml
    if codec in _NOT_CHARSETS or codec.startswith("utf-"):
        return xml
    try:
        return xml.decode(codec)
    # LookupError: a bytes-to-bytes codec such as "base64".
    except (UnicodeError, LookupError):
        return xml


class _PrologEnd(Exception):
    pass


def _reject_entity_declarations(document: bytes | str) -> None:
    """Refuse a feed whose DTD declares entities, before building any tree.

    Podcast feeds never need them, and expat only caps expansion at 100x, which
    still let a 25 MB feed grow to gigabytes. expat reads the prolog itself, so a
    comment, a processing instruction or UTF-16 can't hide a declaration. A
    DOCTYPE without entities (old RSS 0.91 feeds name Netscape's DTD) is fine.
    """

    def entity(*_):
        raise FeedError("Feed declares XML entities, which are not supported")

    def root(*_):
        raise _PrologEnd

    parser = expat.ParserCreate()
    parser.EntityDeclHandler = entity
    parser.StartElementHandler = root
    try:
        parser.Parse(document, True)
    except FeedError:
        raise
    except (_PrologEnd, expat.ExpatError, ValueError):
        # The root element means the prolog is over; anything malformed is
        # reported by the real parse.
        return


def _text(element, path: str) -> str:
    found = element.find(path) if element is not None else None
    return (found.text or "").strip() if found is not None else ""


def _base(element, inherited: str) -> str:
    """The base URL in effect inside ``element``: its own xml:base, if any, resolved
    against the base it inherits."""
    own = element.get(XML_BASE) if element is not None else None
    return _join(inherited, own.strip()) if own else inherited


def _join(base: str, value: str) -> str:
    # urljoin raises on a malformed IPv6 host ("http://[oops"); one bad link
    # must not fail the whole feed, so it's kept as written.
    try:
        return urljoin(base, value)
    except ValueError:
        return value


def _resolve(value: str, base: str, element=None) -> str:
    """Resolve a possibly relative URL taken from ``element`` (text or attribute)."""
    base = _base(element, base)
    return _join(base, value) if value and base else value


def _url_text(element, path: str, base: str) -> str:
    found = element.find(path) if element is not None else None
    if found is None:
        return ""
    return _resolve((found.text or "").strip(), base, found)


def _url_attr(element, attribute: str, base: str) -> str:
    if element is None:
        return ""
    return _resolve(element.get(attribute, "").strip(), base, element)


def _plain(value: str) -> str:
    """Strip markup and collapse whitespace, capped for the payload's sake."""
    text = _SPACE.sub(" ", html.unescape(_TAGS.sub(" ", value))).strip()
    return text[:DESCRIPTION_LIMIT]


def _month_abbreviation(match: re.Match) -> str:
    word = match[0].rstrip(".").lower()
    return word[:3] if _MONTHS.get(word[:3], "").startswith(word) else match[0]


def _twenty_four_hour(match: re.Match) -> str:
    hour = int(match[1])
    if not 1 <= hour <= 12:
        return match[0]
    hour = hour % 12 + (12 if match[4].lower() == "p" else 0)
    return f"{hour:02d}:{match[2]}:{match[3] or '00'}"


def _rfc822(value: str) -> str:
    """Rewrite the RFC 822 variants feeds use that email.utils rejects or misreads.

    "Sept" and other long month names that aren't the full name fail outright.
    A 12-hour time such as "10:00:00 PM EST" parsed as 10:00 UTC: the parser
    took "PM" for the zone and dropped "EST". A date with no time ("Thu, 05 Dec
    2024") fails, and every unparsed date sorts after the dated items, so such an
    episode fell to the bottom of the list or past ``count``. It is read as noon
    UTC, the same calendar day in nearly every zone the client shows it in.
    """
    value = _MONTH_WORD.sub(_month_abbreviation, value)
    value = _TWELVE_HOUR.sub(_twenty_four_hour, value)
    if _DATE_ONLY.match(value):
        value += " 12:00:00 +0000"
    return value


def _date(value: str) -> tuple[str, datetime | None]:
    """Return an ISO 8601 UTC string and the parsed datetime, or the raw value."""
    if not value:
        return "", None
    try:
        parsed = parsedate_to_datetime(_rfc822(value))
    except (TypeError, ValueError, IndexError):
        try:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return value, None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    try:
        parsed = parsed.astimezone(UTC)
    except OverflowError:
        # 0001-01-01T00:00+01:00 or 9999-12-31T23:59-01:00 leave datetime's range.
        return value, None
    # isoformat, not strftime("%Y"): glibc doesn't zero-pad years before 1000,
    # so the container reported "999-01-01T00:00:00Z" for year 999.
    return parsed.replace(tzinfo=None).isoformat(timespec="seconds") + "Z", parsed


def _duration(value: str) -> int | str:
    value = value.strip()
    try:
        # isdigit() accepts "²", which int() rejects, and int() refuses more than
        # 4300 digits.
        if value.isdigit():
            return int(value)
        return int(float(value))
    except (ValueError, OverflowError):
        return value


def _rss_channel(channel, base: str) -> dict:
    return {
        "title": _text(channel, "title"),
        "link": _url_text(channel, "link", base),
        "author": _text(channel, f"{ITUNES}author"),
        "description": _plain(_text(channel, "description") or _text(channel, f"{ITUNES}summary")),
        "image": _url_attr(channel.find(f"{ITUNES}image"), "href", base)
        or _url_text(channel, "image/url", base),
    }


def _rss_item(item, base: str) -> dict:
    enclosure = item.find("enclosure")
    media = item.find(f"{MEDIA}content")
    source = enclosure if enclosure is not None else media
    audio = _url_attr(source, "url", base)
    published, when = _date(_text(item, "pubDate"))
    link = _url_text(item, "link", base)
    return {
        "title": _text(item, "title") or _text(item, f"{ITUNES}title"),
        "pubDate": published,
        "link": link,
        "guid": _text(item, "guid") or audio or link,
        "author": _text(item, f"{ITUNES}author") or _text(item, "author"),
        "thumbnail": _url_attr(item.find(f"{ITUNES}image"), "href", base),
        "description": _plain(
            _text(item, "description")
            or _text(item, f"{ITUNES}summary")
            or _text(item, f"{CONTENT}encoded")
        ),
        "enclosure": {
            "link": audio,
            "type": source.get("type", "") if source is not None else "",
            "length": source.get("length", "") if source is not None else "",
            "duration": _duration(_text(item, f"{ITUNES}duration")),
        },
        "_when": when,
    }


def _atom_link(element, rel: str, base: str) -> dict:
    """The first link with ``rel``, its ``href`` resolved against the in-scope base."""
    for link in element.findall(f"{ATOM}link"):
        if link.get("rel", "alternate") == rel:
            return {**link.attrib, "href": _url_attr(link, "href", base)}
    return {}


def _atom_feed(root, base: str) -> dict:
    return {
        "title": _text(root, f"{ATOM}title"),
        "link": _atom_link(root, "alternate", base).get("href", ""),
        "author": _text(root, f"{ATOM}author/{ATOM}name"),
        "description": _plain(_text(root, f"{ATOM}subtitle")),
        "image": _url_text(root, f"{ATOM}logo", base) or _url_text(root, f"{ATOM}icon", base),
    }


def _atom_entry(entry, base: str) -> dict:
    enclosure = _atom_link(entry, "enclosure", base)
    published, when = _date(_text(entry, f"{ATOM}published") or _text(entry, f"{ATOM}updated"))
    link = _atom_link(entry, "alternate", base).get("href", "")
    audio = enclosure.get("href", "")
    return {
        "title": _text(entry, f"{ATOM}title"),
        "pubDate": published,
        "link": link,
        "guid": _text(entry, f"{ATOM}id") or audio or link,
        "author": _text(entry, f"{ATOM}author/{ATOM}name"),
        "thumbnail": "",
        "description": _plain(_text(entry, f"{ATOM}summary") or _text(entry, f"{ATOM}content")),
        "enclosure": {
            "link": audio,
            "type": enclosure.get("type", ""),
            "length": enclosure.get("length", ""),
            "duration": _duration(_text(entry, f"{ITUNES}duration")),
        },
        "_when": when,
    }


def _newest_first(items: list[dict]) -> list[dict]:
    # sorted() is stable, so equal dates keep feed order, and undated items keep
    # their relative order after every dated one. Future dates sort as now: only
    # the order is clamped, so pubDate still shows what the publisher wrote.
    now = datetime.now(UTC)
    ordered = sorted(
        items,
        key=lambda item: (
            item["_when"] is None,
            -min(item["_when"] or _EPOCH, now).timestamp(),
        ),
    )
    for item in ordered:
        del item["_when"]
    return ordered


_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
