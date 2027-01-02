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
import hashlib
import heapq
import html
import re
import xml.etree.ElementTree as ET
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from urllib.parse import urljoin
from xml.parsers import expat

DESCRIPTION_LIMIT = 500
# The most elements plus attributes a feed may have. ElementTree keeps about 100
# bytes for each, so 25 MB of empty elements ("<x/>") built a 600 MB tree, and
# 3.6 million empty "<item/>"s took 2.4 GB and 9 s to parse. Real feeds spend
# well over 100 bytes of markup and text on each, so even a 25 MB one stays
# far below this.
MAX_NODES = 500_000
# The node count can only be read once a start tag is complete, so one tag with
# two million attributes still took 650 MB. "<" can't occur inside a tag, so a
# run of text without one holds at most one tag; this caps the "=" in it.
MAX_TAG_ATTRIBUTES = 50_000
# How much of the document the parser takes at a time between node counts.
_CHUNK = 64 * 1024
# Runs long enough to hold MAX_TAG_ATTRIBUTES attributes (each is at least "a=''").
_LONG_RUN = re.compile(rb"[^<]{65536,}")
_LONG_TEXT_RUN = re.compile(r"[^<]{65536,}")

ATOM = "{http://www.w3.org/2005/Atom}"
ITUNES = "{http://www.itunes.com/dtds/podcast-1.0.dtd}"
CONTENT = "{http://purl.org/rss/1.0/modules/content/}"
MEDIA = "{http://search.yahoo.com/mrss/}"
XML_BASE = "{http://www.w3.org/XML/1998/namespace}base"
_XHTML_BREAKS = {
    f"{{http://www.w3.org/1999/xhtml}}{tag}"
    for tag in (
        "address article aside blockquote br dd div dl dt footer h1 h2 h3 h4 h5 h6 "
        "header hr li main nav ol p pre section table td th tr ul"
    ).split()
}

# HTML tags that format text inside a word or line. Every other tag, including
# ones not listed anywhere, separates the words around it.
_INLINE_TAG = re.compile(
    r"</?(?:[\w.-]+:)?(?:a|abbr|acronym|b|bdi|bdo|big|cite|code|data|del|dfn|em|font|i|ins|kbd"
    r"|mark|q|s|samp|small|span|strike|strong|sub|sup|time|tt|u|var|wbr)(?=[\s/>])",
    re.I,
)

# Require a tag name or a declaration/instruction opener so comparisons stay text.
# Only a ">" outside a quoted attribute value ends a tag. Quotes open a value
# only right after "=", so a stray quote in an unquoted value (title=Bob's) is
# ordinary text. Keep "<" out of every branch so an incomplete tag cannot scan
# past the next potential opener.
# Match only the opener of a comment; its closing delimiter is not a tag end.
_TAGS = re.compile(
    r"""<!--|<(?=/?[A-Za-z]|[!?])(?:[^<>"'=]++|=\s*"[^"<]*"|=\s*'[^'<]*'|[="'])*+>"""
)
_DECLARATION = re.compile(
    rb"^(\xef\xbb\xbf)?\s*<\?xml(?=\s)[^>]*?\sencoding\s*=\s*[\"']([^\"']*)[\"']"
)
_SPACE = re.compile(r"\s+")
_MONTHS = {
    name[:3]: name
    for name in (
        "january february march april may june july august september october november december"
    ).split()
}
_MONTH_WORD = re.compile(r"\b[A-Za-z]{3,}\b\.?")
_TWELVE_HOUR = re.compile(
    r"\b(\d{1,2}):(\d{2})(?::(\d{2}))?\s*([AaPp])\.?[Mm]\.?"
    r"(?=(?:\s|\(|$|[+-])|(?:GMT|UTC|UT|Z)(?:\s|\(|$|[+-]))",
    re.I,
)
_ZONE_OFFSET = re.compile(
    r"(?:\s+|(?<=\d:\d{2}))(?:GMT|UTC|UT)\s*"
    r"([+-])([01]?[0-9]|2[0-3])(?::?([0-5][0-9]))?(?=\s|\(|$)",
    re.I,
)
_UNSPACED_UTC = re.compile(r"(?<=\d:\d{2})(?:GMT|UTC|UT|Z)(?=\s|\(|$)", re.I)
_NUMERIC_OFFSET = re.compile(
    r"(?:\s+|(?<=\d:\d{2}))([+-])([01]?[0-9]|2[0-3])(?::?([0-5][0-9]))?(?=\s|\(|$)"
)
_COMMENT_AFTER_NAMED_ZONE = re.compile(r"(\d:\d{2}\s+[ECMP][SD]T)(?=\()", re.I)
_DATE_ONLY = re.compile(r"^(?:[A-Za-z]+\.?,?\s+)?(\d{1,2}\s+[A-Za-z]{3}\s+\d{2,4})$")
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
    root = _tree(document)

    root_base = _base(root, url if base is None else base)
    # Only the items returned are converted: building every item of a feed
    # with hundreds of thousands of them took gigabytes. Only direct children
    # are episodes; content and extensions can embed entries of their own.
    if root.tag == f"{ATOM}feed":
        feed = _atom_feed(root, root_base)
        entries = _newest(root.iterfind(f"{ATOM}entry"), count, _atom_published)
        items = [_atom_entry(e, _base(e, root_base), feed["author"]) for e in entries]
    else:
        channel = root.find("channel") if root.tag == "rss" else None
        if channel is None:
            raise FeedError("Feed has no RSS channel or Atom feed element")
        channel_base = _base(channel, root_base)
        feed = _rss_channel(channel, channel_base)
        entries = _newest(channel.iterfind("item"), count, _rss_published)
        items = [_rss_item(i, _base(i, channel_base)) for i in entries]

    feed["url"] = url
    return {"status": "ok", "feed": feed, "items": _distinct_guids(items)}


def _tree(document: bytes | str) -> ET.Element:
    """Parse the document, refusing one with more than MAX_NODES elements and
    attributes before its tree can outgrow the container's memory."""
    if isinstance(document, str):
        crowded = any(
            r[0].count("=") > MAX_TAG_ATTRIBUTES for r in _LONG_TEXT_RUN.finditer(document)
        )
    else:
        crowded = any(r[0].count(b"=") > MAX_TAG_ATTRIBUTES for r in _LONG_RUN.finditer(document))
    if crowded:
        raise FeedError("Feed has too many attributes")
    parser = ET.XMLPullParser(events=("start",))
    root = None
    nodes = 0
    try:
        for offset in range(0, len(document), _CHUNK):
            parser.feed(document[offset : offset + _CHUNK])
            for event in parser.read_events():
                element = event[-1]
                if isinstance(element, ET.Element):  # Always, for "start" events.
                    root = element if root is None else root
                    nodes += 1 + len(element.attrib)
            if nodes > MAX_NODES:
                break
        else:
            parser.close()
    except (ET.ParseError, ValueError) as exc:
        raise FeedError(f"Feed is not valid XML: {exc}") from None
    if nodes > MAX_NODES:
        raise FeedError("Feed has too many elements")
    if root is None:  # close() reports a document without an element.
        raise FeedError("Feed is not valid XML: no element found")
    return root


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


def _xhtml_text(element: ET.Element) -> str:
    # Keep inline text adjacent, but insert word boundaries around blocks and breaks.
    # Walk iteratively so deeply nested markup doesn't hit Python's recursion limit.
    parts: list[str] = []
    stack = [(element, False)]
    while stack:
        node, closing = stack.pop()
        if node.tag in _XHTML_BREAKS:
            parts.append(" ")
        if closing:
            if node.tail:
                parts.append(node.tail)
        else:
            if node.text:
                parts.append(node.text)
            if node is not element:
                stack.append((node, True))
            stack.extend((child, False) for child in reversed(node))
    return _SPACE.sub(" ", "".join(parts)).strip()


def _atom_type(element) -> str:
    return (element.get("type") or "text").strip().lower()


def _atom_text(element) -> str:
    """Read an Atom text construct, including text wrapped in an XHTML div."""
    if element is None:
        return ""
    if _atom_type(element) == "xhtml":
        return _xhtml_text(element)
    return (element.text or "").strip()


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


def _html_text(value: str) -> str:
    """Strip markup, decode HTML entities, and collapse whitespace.

    Comments and inline formatting tags are dropped so that text around them
    stays joined: "Ap<b>pl</b>e" is "Apple". Other tags become word boundaries.
    """
    parts: list[str] = []
    pos = 0
    while match := _TAGS.search(value, pos):
        parts.append(value[pos : match.start()])
        pos = match.end()
        if match[0] == "<!--":
            end = value.find("-->", pos)
            if end == -1:
                break  # An unclosed HTML comment runs to the end of the text.
            pos = end + 3
        elif not _INLINE_TAG.match(match[0]):
            parts.append(" ")
    else:
        parts.append(value[pos:])
    return _SPACE.sub(" ", html.unescape("".join(parts))).strip()


def _plain(value: str) -> str:
    return _html_text(value)[:DESCRIPTION_LIMIT]


def _atom_title(element) -> str:
    text = _atom_text(element)
    if element is not None and _atom_type(element) == "html":
        return _html_text(text)
    return text


def _atom_description(*elements) -> str:
    for element in elements:
        if element is None:
            continue
        kind = _atom_type(element)
        media_type = kind.partition(";")[0].strip()
        # RFC 4287 §4.1.3.3: other inline content is base64, not show notes.
        if element.tag == f"{ATOM}content" and not (
            kind in ("text", "html", "xhtml")
            or media_type.startswith("text/")
            or media_type.endswith(("/xml", "+xml"))
        ):
            continue
        # An XHTML media type holds its markup in child elements, as xhtml does.
        # Without children it is escaped or CDATA HTML, which still needs stripping.
        xhtml_media = media_type == "application/xhtml+xml" and len(element) > 0
        text = _xhtml_text(element) if xhtml_media else _atom_text(element)
        if text:
            # XML has already decoded the entities in plain text and XHTML.
            # Do not interpret their literal text as escaped HTML.
            if kind in ("text", "xhtml") or media_type == "text/plain" or xhtml_media:
                return _SPACE.sub(" ", text).strip()[:DESCRIPTION_LIMIT]
            if description := _plain(text):
                return description
    return ""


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
    value = _ZONE_OFFSET.sub(
        lambda match: f" {match[1]}{int(match[2]):02d}{match[3] or '00'} ", value
    )
    value = _UNSPACED_UTC.sub(" +0000 ", value)
    value = _NUMERIC_OFFSET.sub(
        lambda match: f" {match[1]}{int(match[2]):02d}{match[3] or '00'} ", value
    )
    # email.utils splits on whitespace, otherwise treating EST(comment) as an unknown zone.
    value = _COMMENT_AFTER_NAMED_ZONE.sub(r"\1 ", value)
    if date_only := _DATE_ONLY.match(value):
        # email.utils only skips nonstandard weekdays when followed by a comma.
        value = date_only[1] + " 12:00:00 +0000"
    return value


def _date(value: str) -> tuple[str, datetime | None]:
    """Return an ISO 8601 UTC string and the parsed datetime, or the raw value."""
    if not value:
        return "", None
    try:
        parsed = parsedate_to_datetime(_rfc822(value))
    # OverflowError: a year too large for a C long, which email.utils passes through.
    except (TypeError, ValueError, IndexError, OverflowError):
        try:
            # RFC 3339 permits lowercase "z", which fromisoformat rejects.
            iso = value[:-1] + "+00:00" if value.endswith(("Z", "z")) else value
            parsed = datetime.fromisoformat(iso)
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


def _rss_description(element: ET.Element, *paths: str) -> str:
    for path in paths:
        # A nonempty HTML placeholder can render as blank; try the next field.
        if description := _plain(_text(element, path)):
            return description
    return ""


def _rss_channel(channel, base: str) -> dict:
    image = channel.find("image")
    return {
        "title": _text(channel, "title"),
        "link": _url_text(channel, "link", base),
        "author": _text(channel, f"{ITUNES}author"),
        "description": _rss_description(channel, "description", f"{ITUNES}summary"),
        "image": _url_attr(channel.find(f"{ITUNES}image"), "href", base)
        or _url_text(image, "url", _base(image, base)),
    }


def _is_media_image(candidate) -> bool:
    medium = candidate.get("medium", "").strip().lower()
    media_type = candidate.get("type", "").strip().lower()
    return medium == "image" or media_type.startswith("image/")


def _is_artwork_enclosure(candidate) -> bool:
    # An explicit audio or video type outranks a mislabeled medium.
    media_type = candidate.get("type", "").strip().lower()
    return _is_media_image(candidate) and not media_type.startswith(("audio/", "video/"))


def _rss_enclosures(item, base: str):
    # Preserve priority: RSS enclosures, then direct Media RSS content.
    for candidate in item.iterfind("enclosure"):
        yield candidate, _url_attr(candidate, "url", base)
    for candidate in item.iterfind(f"{MEDIA}content"):
        # Direct Media RSS entries often carry episode artwork; skip images.
        if not _is_media_image(candidate):
            yield candidate, _url_attr(candidate, "url", base)
    for group in item.iterfind(f"{MEDIA}group"):
        group_base = _base(group, base)
        for candidate in group.iterfind(f"{MEDIA}content"):
            # Artwork with an image MIME type is not audio, even if mislabeled.
            media_type = candidate.get("type", "").strip().lower()
            is_audio = media_type.startswith("audio/") or (
                not media_type.startswith("image/")
                and candidate.get("medium", "").strip().lower() == "audio"
            )
            if is_audio and (url := _url_attr(candidate, "url", group_base)):
                yield candidate, url


def _rss_item(item, base: str) -> dict:
    source, audio, guid_url = None, "", ""
    for candidate, url in _rss_enclosures(item, base):
        # The guid fallback still counts artwork: clients key saved state by it,
        # so existing episodes must not be re-keyed.
        guid_url = guid_url or url
        if candidate.tag == "enclosure" and _is_artwork_enclosure(candidate):
            continue
        if source is None:
            source = candidate
        if url:
            source, audio = candidate, url
            break
    length = source.get("length", "") if source is not None else ""
    duration = _text(item, f"{ITUNES}duration")
    if source is not None and source.tag == f"{MEDIA}content":
        if not length.strip():
            length = source.get("fileSize", "").strip()
        if audio and not duration:
            duration = source.get("duration", "")
    published, _ = _date(_text(item, "pubDate"))
    link = _url_text(item, "link", base)
    return {
        "title": _text(item, "title") or _text(item, f"{ITUNES}title"),
        "pubDate": published,
        "link": link,
        "guid": _text(item, "guid") or guid_url or link,
        "author": _text(item, f"{ITUNES}author") or _text(item, "author"),
        "thumbnail": _url_attr(item.find(f"{ITUNES}image"), "href", base),
        "description": _rss_description(
            item, "description", f"{ITUNES}summary", f"{CONTENT}encoded"
        ),
        "enclosure": {
            "link": audio,
            "type": source.get("type", "") if source is not None else "",
            "length": length,
            "duration": _duration(duration),
        },
    }


def _atom_link(element, rel: str, base: str) -> dict:
    """The first nonempty link with ``rel``, resolved against the in-scope base."""
    # RFC 4287 §4.2.7.2 treats short relation names as aliases for these IRIs,
    # and registered relation names compare case-insensitively (RFC 8288 §2.1).
    relation_iri = f"http://www.iana.org/assignments/relation/{rel}"
    for link in element.findall(f"{ATOM}link"):
        value = link.get("rel", "alternate").strip()
        if value.lower() == rel or value == relation_iri:
            href = _url_attr(link, "href", base)
            if href:
                return {**link.attrib, "href": href}
    return {}


def _atom_author(element) -> str:
    """Return the first nonblank author name at this level."""
    if element is not None:
        for author in element.iterfind(f"{ATOM}author"):
            if name := _text(author, f"{ATOM}name"):
                return name
    return ""


def _atom_feed(root, base: str) -> dict:
    return {
        "title": _atom_title(root.find(f"{ATOM}title")),
        "link": _atom_link(root, "alternate", base).get("href", ""),
        "author": _atom_author(root),
        "description": _atom_description(root.find(f"{ATOM}subtitle")),
        "image": _url_text(root, f"{ATOM}logo", base) or _url_text(root, f"{ATOM}icon", base),
    }


def _atom_entry(entry, base: str, feed_author: str) -> dict:
    enclosure = _atom_link(entry, "enclosure", base)
    published, _ = _atom_date(entry)
    link = _atom_link(entry, "alternate", base).get("href", "")
    audio = enclosure.get("href", "")
    return {
        "title": _atom_title(entry.find(f"{ATOM}title")),
        "pubDate": published,
        "link": link,
        "guid": _text(entry, f"{ATOM}id") or audio or link,
        # Atom entries inherit attribution from their source, then their feed.
        "author": _atom_author(entry) or _atom_author(entry.find(f"{ATOM}source")) or feed_author,
        "thumbnail": "",
        "description": _atom_description(
            entry.find(f"{ATOM}summary"), entry.find(f"{ATOM}content")
        ),
        "enclosure": {
            "link": audio,
            "type": enclosure.get("type", ""),
            "length": enclosure.get("length", ""),
            "duration": _duration(_text(entry, f"{ITUNES}duration")),
        },
    }


def _rss_published(item) -> datetime | None:
    return _date(_text(item, "pubDate"))[1]


def _atom_date(entry) -> tuple[str, datetime | None]:
    published = _date(_text(entry, f"{ATOM}published"))
    if published[1] is not None:
        return published
    updated = _date(_text(entry, f"{ATOM}updated"))
    # If neither parses, keep the original display value when present.
    return updated if updated[1] is not None or not published[0] else published


def _atom_published(entry) -> datetime | None:
    return _atom_date(entry)[1]


def _newest(elements, count: int, published) -> list:
    """The newest ``count`` items, newest first.

    nsmallest is sorted()[:count], so it is stable: equal dates keep feed order,
    and undated items keep their relative order after every dated one. Future
    dates sort as now: only the order is clamped, so pubDate still shows what
    the publisher wrote.
    """
    now = datetime.now(UTC)

    def order(element) -> tuple[bool, float]:
        when = published(element)
        return when is None, -min(when or _EPOCH, now).timestamp()

    return heapq.nsmallest(count, elements, key=order)


def _distinct_guids(items: list[dict]) -> list[dict]:
    """Give each repeat of a guid a suffix of its own, so no two items share one.

    The client keys played marks, resume positions and the queue by guid, and
    feeds do repeat them (a rerun, a copied item). Left alone, the client tells
    repeats apart by list position, which shifts with every new episode, so
    their marks were lost on refresh. The first item keeps its guid as before;
    a repeat's suffix comes from its audio URL, else its date, else its title,
    so it stays the same however many episodes come out after it.
    """
    used: set[str] = set()
    for item in items:
        guid = item["guid"]
        if guid in used:
            what = item["enclosure"]["link"] or item["pubDate"] or item["title"]
            stem = f"{guid}#{hashlib.sha256(what.encode()).hexdigest()[:12]}"
            guid, n = stem, 1
            while guid in used:  # Identical repeats: numbered in feed order.
                n += 1
                guid = f"{stem}-{n}"
            item["guid"] = guid
        if guid:
            used.add(guid)
    return items


_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
