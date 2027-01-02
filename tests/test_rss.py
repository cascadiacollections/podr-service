import codecs
import time
from datetime import UTC, datetime, timedelta

import pytest

from container_src.rss import DESCRIPTION_LIMIT, FeedError, parse_feed

RFC_822 = "%a, %d %b %Y %H:%M:%S GMT"
ITUNES_NS = 'xmlns:itunes="http://www.itunes.com/dtds/podcast-1.0.dtd"'


def rss(items: str, channel: str = "<title>Show</title>") -> bytes:
    return (
        f'<?xml version="1.0"?><rss version="2.0" {ITUNES_NS}><channel>{channel}{items}'
        "</channel></rss>"
    ).encode()


def item(guid: str, date: str = "", extra: str = "") -> str:
    pub = f"<pubDate>{date}</pubDate>" if date else ""
    return f"<item><title>{guid}</title><guid>{guid}</guid>{pub}{extra}</item>"


def test_rss_with_itunes_tags():
    xml = rss(
        item(
            "ep",
            "Wed, 15 Jan 2026 12:00:00 -0500",
            '<enclosure url=" https://cdn/ep.mp3 " type="audio/mpeg" length="42"/>'
            "<itunes:duration>01:02:03</itunes:duration>"
            '<itunes:image href="https://cdn/ep.jpg"/>'
            "<itunes:author>Host</itunes:author>",
        ),
        "<title>Show</title><link>https://show</link>"
        '<itunes:image href="https://cdn/show.jpg"/><itunes:author>Network</itunes:author>',
    )

    data = parse_feed(xml, 10, "https://feed")

    assert data["status"] == "ok"
    assert data["feed"] == {
        "title": "Show",
        "link": "https://show",
        "author": "Network",
        "description": "",
        "image": "https://cdn/show.jpg",
        "url": "https://feed",
    }
    assert data["items"] == [
        {
            "title": "ep",
            "pubDate": "2026-01-15T17:00:00Z",
            "link": "",
            "guid": "ep",
            "author": "Host",
            "thumbnail": "https://cdn/ep.jpg",
            "description": "",
            "enclosure": {
                "link": "https://cdn/ep.mp3",
                "type": "audio/mpeg",
                "length": "42",
                "duration": "01:02:03",
            },
        }
    ]


@pytest.mark.parametrize("url_attribute", ["", ' url="   "'])
@pytest.mark.parametrize(
    "earlier_media", ["", '<media:content type="audio/ogg"/>', '<media:content url="   "/>']
)
def test_rss_falls_back_to_media_content_for_an_enclosure_without_a_url(
    url_attribute, earlier_media
):
    xml = rss(
        '<item xmlns:media="http://search.yahoo.com/mrss/">'
        f'<enclosure{url_attribute} type="audio/ogg" length="99"/>'
        f'{earlier_media}<media:content xml:base="audio/" url="ep.mp3" type="audio/mpeg"/>'
        "</item>"
    )

    episode = parse_feed(xml, 10, "https://feeds.example/show/rss")["items"][0]

    assert episode["guid"] == "https://feeds.example/show/audio/ep.mp3"
    assert episode["enclosure"] == {
        "link": "https://feeds.example/show/audio/ep.mp3",
        "type": "audio/mpeg",
        "length": "",
        "duration": "",
    }


@pytest.mark.parametrize("url_attribute", ["", ' url="   "'])
def test_rss_skips_unusable_enclosures_before_falling_back_to_media_content(url_attribute):
    xml = rss(
        '<item xmlns:media="http://search.yahoo.com/mrss/">'
        f'<enclosure{url_attribute} type="audio/ogg" length="99"/>'
        '<media:content url="fallback.mp3"/>'
        '<enclosure xml:base="audio/" url="episode.mp3" type="audio/mpeg" length="42"/>'
        '<enclosure url="other.mp3"/>'
        "</item>"
    )

    episode = parse_feed(xml, 10, "https://feeds.example/show/rss")["items"][0]

    assert episode["guid"] == "https://feeds.example/show/audio/episode.mp3"
    assert episode["enclosure"] == {
        "link": "https://feeds.example/show/audio/episode.mp3",
        "type": "audio/mpeg",
        "length": "42",
        "duration": "",
    }


@pytest.mark.parametrize(
    ("preferred", "expected_url", "expected_type"),
    [
        ("", "groups/audio/episode.mp3", "audio/mpeg"),
        ('<media:content url="direct.ogg" type="audio/ogg"/>', "direct.ogg", "audio/ogg"),
        ('<enclosure url="rss.mp3" type="audio/mpeg"/>', "rss.mp3", "audio/mpeg"),
    ],
)
def test_rss_uses_grouped_audio_only_as_a_fallback(preferred, expected_url, expected_type):
    xml = rss(
        '<item xmlns:media="http://search.yahoo.com/mrss/">'
        '<media:group xml:base="groups/">'
        '<media:content url="cover.jpg" type="image/jpeg"/>'
        '<media:content url="mislabeled.jpg" type="IMAGE/JPEG" medium="audio"/>'
        '<media:content medium="audio" url="   "/>'
        '<media:content xml:base="audio/" url="episode.mp3" type="audio/mpeg"/>'
        "</media:group>"
        f"{preferred}</item>"
    )

    episode = parse_feed(xml, 10, "https://feeds.example/show/rss")["items"][0]

    assert episode["guid"] == f"https://feeds.example/show/{expected_url}"
    assert episode["enclosure"]["link"] == episode["guid"]
    assert episode["enclosure"]["type"] == expected_type


@pytest.mark.parametrize(
    "image_attrs",
    [
        'url="cover.jpg" type="image/jpeg"',
        'url="cover.jpg" medium="image"',
        'url="cover.png" medium="IMAGE" type="IMAGE/PNG"',
    ],
)
def test_rss_skips_direct_media_content_images_when_choosing_enclosure(image_attrs):
    xml = rss(
        '<item xmlns:media="http://search.yahoo.com/mrss/">'
        f"<media:content {image_attrs}/>"
        '<media:content url="episode.mp3" type="audio/mpeg" length="42"/>'
        "</item>"
    )

    episode = parse_feed(xml, 10, "https://feeds.example/show/rss")["items"][0]

    assert episode["guid"] == "https://feeds.example/show/episode.mp3"
    assert episode["enclosure"] == {
        "link": "https://feeds.example/show/episode.mp3",
        "type": "audio/mpeg",
        "length": "42",
        "duration": "",
    }


def test_rss_falls_through_direct_media_image_to_grouped_audio():
    xml = rss(
        '<item xmlns:media="http://search.yahoo.com/mrss/">'
        '<media:content url="cover.jpg" type="image/jpeg" medium="image"/>'
        "<media:group>"
        '<media:content url="episode.mp3" medium="AUDIO" length="99"/>'
        "</media:group>"
        "</item>"
    )

    episode = parse_feed(xml, 10, "https://feeds.example/show/rss")["items"][0]

    assert episode["guid"] == "https://feeds.example/show/episode.mp3"
    assert episode["enclosure"] == {
        "link": "https://feeds.example/show/episode.mp3",
        "type": "",
        "length": "99",
        "duration": "",
    }


@pytest.mark.parametrize("grouped", [False, True])
def test_rss_uses_media_content_file_size_as_enclosure_length(grouped):
    content = '<media:content url="episode.mp3" type="audio/mpeg" fileSize="12345"/>'
    if grouped:
        content = f"<media:group>{content}</media:group>"
    xml = rss(f'<item xmlns:media="http://search.yahoo.com/mrss/">{content}</item>')

    episode = parse_feed(xml, 10, "https://feeds.example/show/rss")["items"][0]

    assert episode["enclosure"] == {
        "link": "https://feeds.example/show/episode.mp3",
        "type": "audio/mpeg",
        "length": "12345",
        "duration": "",
    }


@pytest.mark.parametrize("grouped", [False, True])
@pytest.mark.parametrize("itunes_duration, expected", [("", 123), ("01:02:03", "01:02:03")])
def test_rss_uses_selected_media_content_duration_as_a_fallback(grouped, itunes_duration, expected):
    content = (
        '<media:content url="cover.jpg" type="image/jpeg" duration="999"/>'
        '<media:content url="episode.mp3" type="audio/mpeg" duration="123"/>'
    )
    if grouped:
        content = f"<media:group>{content}</media:group>"
    xml = rss(
        '<item xmlns:media="http://search.yahoo.com/mrss/">'
        f"<itunes:duration>{itunes_duration}</itunes:duration>{content}</item>"
    )

    enclosure = parse_feed(xml, 10)["items"][0]["enclosure"]

    assert enclosure["link"] == "episode.mp3"
    assert enclosure["duration"] == expected


def test_rss_does_not_treat_image_only_media_content_as_enclosure():
    xml = rss(
        '<item xmlns:media="http://search.yahoo.com/mrss/">'
        "<title>Announcement</title>"
        '<media:content url="cover.jpg" type="image/jpeg" medium="image"/>'
        "</item>"
    )

    episode = parse_feed(xml, 10, "https://feeds.example/show/rss")["items"][0]

    assert episode["enclosure"] == {"link": "", "type": "", "length": "", "duration": ""}
    assert episode["guid"] == ""


def test_atom_feed():
    xml = b"""<feed xmlns="http://www.w3.org/2005/Atom">
      <title>Atom Show</title><link href="https://show"/>
      <entry><title>A</title><id>urn:a</id><published>2026-01-01T00:00:00Z</published>
        <link rel="enclosure" href="https://cdn/a.mp3" type="audio/mpeg"/></entry>
      <entry><title>B</title><id>urn:b</id><updated>2026-02-01T08:30:00+01:00</updated></entry>
    </feed>"""

    data = parse_feed(xml, 10)

    assert data["feed"]["title"] == "Atom Show"
    assert data["feed"]["link"] == "https://show"
    assert [(i["guid"], i["pubDate"]) for i in data["items"]] == [
        ("urn:b", "2026-02-01T07:30:00Z"),
        ("urn:a", "2026-01-01T00:00:00Z"),
    ]
    assert data["items"][1]["enclosure"]["link"] == "https://cdn/a.mp3"
    assert data["items"][1]["author"] == ""


def test_atom_uses_updated_when_published_cannot_be_parsed():
    xml = b"""<feed xmlns="http://www.w3.org/2005/Atom">
      <entry><id>urn:recovered</id><published>not a date</published>
        <updated>2026-02-01T08:30:00+01:00</updated></entry>
      <entry><id>urn:published</id><published>2026-01-01T00:00:00Z</published>
        <updated>2026-03-01T00:00:00Z</updated></entry>
      <entry><id>urn:undated</id><published>unknown</published>
        <updated>also unknown</updated></entry>
    </feed>"""

    newest = parse_feed(xml, 1)["items"]
    assert [(episode["guid"], episode["pubDate"]) for episode in newest] == [
        ("urn:recovered", "2026-02-01T07:30:00Z"),
    ]
    assert [(episode["guid"], episode["pubDate"]) for episode in parse_feed(xml, 3)["items"]] == [
        ("urn:recovered", "2026-02-01T07:30:00Z"),
        ("urn:published", "2026-01-01T00:00:00Z"),
        ("urn:undated", "unknown"),
    ]


def test_atom_recognizes_iana_relation_iris():
    xml = b"""<feed xmlns="http://www.w3.org/2005/Atom" xml:base="https://example.test/">
      <title>Show</title>
      <link rel="http://www.iana.org/assignments/relation/alternate" href="show"/>
      <entry><title>Episode</title><id>urn:episode</id>
        <link rel="https://example.test/relations/enclosure" href="other.mp3"/>
        <link rel="http://www.iana.org/assignments/relation/enclosure"
          href="episode.mp3" type="audio/mpeg" length="42"/>
      </entry>
    </feed>"""

    data = parse_feed(xml, 10)

    assert data["feed"]["link"] == "https://example.test/show"
    assert data["items"][0]["enclosure"] == {
        "link": "https://example.test/episode.mp3",
        "type": "audio/mpeg",
        "length": "42",
        "duration": "",
    }


@pytest.mark.parametrize(
    ("alt_rel", "enc_rel"),
    [
        ("ALTERNATE", "ENCLOSURE"),
        (" alternate ", " enclosure "),
        ("Alternate", "Enclosure"),
        (
            "  http://www.iana.org/assignments/relation/alternate  ",
            "  http://www.iana.org/assignments/relation/enclosure  ",
        ),
    ],
)
def test_atom_link_relations_match_case_insensitively_and_trim_whitespace(alt_rel, enc_rel):
    xml = f"""<feed xmlns="http://www.w3.org/2005/Atom" xml:base="https://example.test/">
      <title>Show</title>
      <link rel="{alt_rel}" href="show"/>
      <entry><title>Episode</title><id>urn:episode</id>
        <link rel="{enc_rel}" href="episode.mp3" type="audio/mpeg" length="42"/>
      </entry>
    </feed>""".encode()

    data = parse_feed(xml, 10)

    assert data["feed"]["link"] == "https://example.test/show"
    assert data["items"][0]["link"] == ""
    assert data["items"][0]["enclosure"] == {
        "link": "https://example.test/episode.mp3",
        "type": "audio/mpeg",
        "length": "42",
        "duration": "",
    }


def test_atom_skips_links_without_an_href():
    xml = b"""<feed xmlns="http://www.w3.org/2005/Atom" xml:base="https://example.test/">
      <title>Atom Show</title><link/><link href="show"/>
      <entry><title>Episode</title><id>urn:episode</id>
        <link rel="enclosure" href="   " type="audio/ogg"/>
        <link rel="enclosure" href="episode.mp3" type="audio/mpeg" length="42"/>
      </entry>
    </feed>"""

    data = parse_feed(xml, 10)

    assert data["feed"]["link"] == "https://example.test/show"
    assert data["items"][0]["enclosure"] == {
        "link": "https://example.test/episode.mp3",
        "type": "audio/mpeg",
        "length": "42",
        "duration": "",
    }


def test_atom_entry_author_uses_entry_then_source_then_feed():
    xml = b"""<feed xmlns="http://www.w3.org/2005/Atom">
      <title>Atom Show</title><id>urn:feed</id><updated>2026-01-01T00:00:00Z</updated>
      <author><name> </name></author>
      <author><name>Feed Host</name></author>
      <entry><title>Original</title><id>urn:original</id><updated>2026-01-01T00:00:00Z</updated>
        <author><name/></author>
        <author><name>Episode Host</name></author>
        <author><name>Second Episode Host</name></author>
        <source><author><name>Source Host</name></author></source>
      </entry>
      <entry><title>Imported</title><id>urn:imported</id><updated>2026-01-01T00:00:00Z</updated>
        <source>
          <author><name> </name></author>
          <author><name>Source Host</name></author>
        </source>
      </entry>
      <entry><title>Regular</title><id>urn:regular</id><updated>2026-01-01T00:00:00Z</updated>
        <source><title>Source Show</title></source>
      </entry>
    </feed>"""

    data = parse_feed(xml, 10)

    assert data["feed"]["author"] == "Feed Host"
    assert {entry["guid"]: entry["author"] for entry in data["items"]} == {
        "urn:original": "Episode Host",
        "urn:imported": "Source Host",
        "urn:regular": "Feed Host",
    }


def test_atom_does_not_count_entries_embedded_in_content():
    xml = b"""<feed xmlns="http://www.w3.org/2005/Atom">
      <title>Atom Show</title>
      <entry><title>Episode</title><id>urn:episode</id><updated>2026-01-01T00:00:00Z</updated>
        <content type="application/atom+xml">
          <entry><title>Quoted entry</title><id>urn:quoted</id>
            <updated>2026-02-01T00:00:00Z</updated></entry>
        </content>
      </entry>
    </feed>"""

    assert [i["guid"] for i in parse_feed(xml, 1)["items"]] == ["urn:episode"]


def test_rss_does_not_count_items_embedded_in_extensions():
    xml = rss(
        item("episode", "Thu, 01 Jan 2026 00:00:00 GMT"),
        '<title>Show</title><extra:archive xmlns:extra="urn:archive">'
        + item("archived", "Sun, 01 Feb 2026 00:00:00 GMT")
        + "</extra:archive>",
    )

    assert [i["guid"] for i in parse_feed(xml, 1)["items"]] == ["episode"]


@pytest.mark.parametrize(
    ("description", "summary", "expected"),
    [
        ("<p>Primary notes</p>", "<p>Summary notes</p>", "Primary notes"),
        ("<p>&nbsp;<br></p>", "<p>Summary notes</p>", "Summary notes"),
        ("<p>&nbsp;<br></p>", "<div> </div>", "Full notes"),
    ],
)
def test_rss_episode_uses_first_description_that_renders_text(description, summary, expected):
    xml = rss(
        item(
            "ep",
            extra=f"<description><![CDATA[{description}]]></description>"
            f"<itunes:summary><![CDATA[{summary}]]></itunes:summary>"
            '<content:encoded xmlns:content="http://purl.org/rss/1.0/modules/content/">'
            "<![CDATA[<p>Full notes</p>]]></content:encoded>",
        )
    )

    assert parse_feed(xml, 10)["items"][0]["description"] == expected


def test_rss_channel_uses_itunes_summary_when_description_renders_blank():
    xml = rss(
        "",
        "<title>Show</title><description><![CDATA[<p>&nbsp;</p>]]></description>"
        "<itunes:summary>Show notes</itunes:summary>",
    )

    assert parse_feed(xml, 10)["feed"]["description"] == "Show notes"


@pytest.mark.parametrize("quote", ['"', "'"])
def test_rss_description_omits_html_attributes_containing_greater_than(quote):
    notes = f"Read the <a title={quote}Scores > 10{quote}>show notes</a> &amp; credits."
    xml = rss(item("ep", extra=f"<description><![CDATA[{notes}]]></description>"))

    assert parse_feed(xml, 1)["items"][0]["description"] == "Read the show notes & credits."


@pytest.mark.parametrize(
    ("notes", "expected"),
    [
        ("Read <span title=Kevin's>the</span> notes.", "Read the notes."),
        ('Photo <img alt=5" tall> below.', "Photo below."),
        ("<p class=it's>Hello</p>", "Hello"),
    ],
)
def test_rss_description_strips_unquoted_attributes_containing_quotes(notes, expected):
    xml = rss(item("ep", extra=f"<description><![CDATA[{notes}]]></description>"))

    assert parse_feed(xml, 1)["items"][0]["description"] == expected


@pytest.mark.parametrize(
    ("notes", "expected"),
    [
        ("Ap<b>pl</b>e &amp; pear", "Apple & pear"),
        ("Hel<span title=x>lo</span> there", "Hello there"),
        ("<p>One</p><p>Two</p>", "One Two"),
        ("Line one<br>Line two", "Line one Line two"),
        ("Intro<figure><figcaption>Cap</figcaption></figure>Next", "Intro Cap Next"),
        ("Intro<details><summary>More</summary>Body</details>", "Intro More Body"),
        ("Photo<img src=x>credit", "Photo credit"),
        ("a<h:br/>b", "a b"),
    ],
)
def test_rss_description_inline_tags_do_not_split_words(notes, expected):
    xml = rss(item("ep", extra=f"<description><![CDATA[{notes}]]></description>"))

    assert parse_feed(xml, 1)["items"][0]["description"] == expected


@pytest.mark.parametrize(
    "notes",
    [
        "Scores: 2 &lt; 3 and 5 &gt; 4.",
        "<![CDATA[<p>Scores: 2 < 3 and 5 > 4.</p>]]>",
    ],
)
def test_rss_description_preserves_comparisons_as_text(notes):
    xml = rss(item("ep", extra=f"<description>{notes}</description>"))

    assert parse_feed(xml, 1)["items"][0]["description"] == "Scores: 2 < 3 and 5 > 4."


@pytest.mark.parametrize(
    ("notes", "expected"),
    [
        ("Ap<!-- editorial <b>draft</b>\n> note -->ple &amp; pear", "Apple & pear"),
        ("First <!-- draft -->section<!-- note --> ends.", "First section ends."),
        ("Show notes<!-- unfinished <b>draft</b>", "Show notes"),
    ],
)
def test_rss_description_omits_html_comments(notes, expected):
    xml = rss(item("ep", extra=f"<description><![CDATA[{notes}]]></description>"))

    assert parse_feed(xml, 1)["items"][0]["description"] == expected


def test_cdata_and_html_descriptions_become_capped_plain_text():
    body = "<p>Hello &amp; <b>welcome</b></p>" + "x" * 1000
    xml = rss(item("ep", extra=f"<description><![CDATA[{body}]]></description>"))

    description = parse_feed(xml, 10)["items"][0]["description"]

    assert description.startswith("Hello & welcome xxx")
    assert len(description) == DESCRIPTION_LIMIT


def test_unparseable_date_is_kept_raw_and_sorted_last():
    xml = rss(
        item("undated")
        + item("weird", "sometime last week")
        + item("old", "Mon, 01 Jan 2024 00:00:00 GMT")
        + item("new", "Mon, 01 Jan 2026 00:00:00 GMT")
    )

    items = parse_feed(xml, 10)["items"]

    assert [i["guid"] for i in items] == ["new", "old", "undated", "weird"]
    assert items[3]["pubDate"] == "sometime last week"


def test_count_keeps_the_newest():
    xml = rss("".join(item(f"ep{n}", f"Mon, {n:02d} Jan 2026 00:00:00 GMT") for n in range(1, 10)))
    assert [i["guid"] for i in parse_feed(xml, 3)["items"]] == ["ep9", "ep8", "ep7"]


def test_guid_falls_back_to_audio_then_link():
    xml = rss(
        '<item><title>a</title><enclosure url="https://cdn/a.mp3"/></item>'
        "<item><title>b</title><link>https://show/b</link></item>"
    )
    assert [i["guid"] for i in parse_feed(xml, 10)["items"]] == [
        "https://cdn/a.mp3",
        "https://show/b",
    ]


def test_numeric_durations_become_seconds():
    xml = rss(
        item("a", extra="<itunes:duration>1929</itunes:duration>")
        + item("b", extra="<itunes:duration>61.5</itunes:duration>")
        + item("c", extra="<itunes:duration>inf</itunes:duration>")
    )
    durations = [i["enclosure"]["duration"] for i in parse_feed(xml, 10)["items"]]
    assert durations == [1929, 61, "inf"]


def test_entity_declarations_are_rejected():
    xml = b"""<?xml version="1.0"?>
    <!DOCTYPE rss [<!ENTITY a "aaaaaaaaaa"><!ENTITY b "&a;&a;&a;&a;&a;&a;&a;&a;">]>
    <rss><channel><title>&b;</title></channel></rss>"""
    with pytest.raises(FeedError, match="entities"):
        parse_feed(xml, 10)


@pytest.mark.parametrize(
    ("xml", "message"),
    [
        (b"<rss><channel>", "not valid XML"),
        (b"<html><body/></html>", "no RSS channel"),
        (b"<rss version='2.0'/>", "no RSS channel"),
    ],
)
def test_non_feeds_raise(xml, message):
    with pytest.raises(FeedError, match=message):
        parse_feed(xml, 10)


def test_large_feed_parses_quickly():
    episode = (
        "<item><title>Episode {n}</title><guid>{n}</guid>"
        "<pubDate>Mon, 01 Jan 2024 00:00:00 GMT</pubDate>"
        '<enclosure url="https://cdn/{n}.mp3" type="audio/mpeg" length="1"/>'
        "<description>" + "words " * 200 + "</description></item>"
    )
    xml = rss("".join(episode.format(n=n) for n in range(700)))

    started = time.perf_counter()
    data = parse_feed(xml, 300)

    assert len(data["items"]) == 300
    assert time.perf_counter() - started < 2


def test_relative_urls_resolve_against_the_fetched_url():
    xml = rss(
        item(
            "ep",
            extra='<enclosure url="audio/ep.mp3" type="audio/mpeg"/>'
            "<link>/episodes/ep</link>"
            '<itunes:image href="../art/ep.jpg"/>',
        )
        + '<item><title>abs</title><enclosure url="https://cdn/abs.mp3"/></item>',
        "<title>Show</title><link>/</link><image><url>art/show.png</url></image>",
    )

    data = parse_feed(xml, 10, "https://old.example/show.xml", "https://new.example/feeds/show")

    assert data["feed"]["url"] == "https://old.example/show.xml"
    assert data["feed"]["link"] == "https://new.example/"
    assert data["feed"]["image"] == "https://new.example/feeds/art/show.png"
    ep, absolute = data["items"]
    assert ep["enclosure"]["link"] == "https://new.example/feeds/audio/ep.mp3"
    assert ep["link"] == "https://new.example/episodes/ep"
    assert ep["thumbnail"] == "https://new.example/art/ep.jpg"
    assert absolute["enclosure"]["link"] == "https://cdn/abs.mp3"
    # The guid fallback uses the resolved enclosure, so it is a usable URL too.
    assert absolute["guid"] == "https://cdn/abs.mp3"


def test_relative_urls_default_to_the_requested_url():
    xml = rss('<item><title>a</title><enclosure url="a.mp3"/></item>')
    data = parse_feed(xml, 10, "https://feeds.example/show/rss")
    assert data["items"][0]["enclosure"]["link"] == "https://feeds.example/show/a.mp3"
    assert parse_feed(xml, 10)["items"][0]["enclosure"]["link"] == "a.mp3"


def test_rss_image_url_inherits_xml_base_from_image():
    xml = rss(
        "",
        '<title>Show</title><image xml:base="assets/">'
        '<url xml:base="covers/">show.png</url></image>',
    )

    data = parse_feed(xml, 10, "https://feeds.example/show/rss")

    assert data["feed"]["image"] == "https://feeds.example/show/assets/covers/show.png"


def test_atom_xml_base_is_inherited_and_nested():
    xml = b"""<feed xmlns="http://www.w3.org/2005/Atom" xml:base="https://site.example/podcast/">
      <title>Atom Show</title><link href="home"/><logo>img/logo.png</logo>
      <entry xml:base="episodes/1/"><title>A</title><id>urn:a</id>
        <link href="page"/>
        <link rel="enclosure" href="a.mp3" type="audio/mpeg"/></entry>
      <entry><title>B</title><id>urn:b</id>
        <link rel="enclosure" xml:base="https://cdn.example/b/" href="b.mp3"/></entry>
    </feed>"""

    data = parse_feed(xml, 10, "https://feeds.example/atom.xml")

    assert data["feed"]["link"] == "https://site.example/podcast/home"
    assert data["feed"]["image"] == "https://site.example/podcast/img/logo.png"
    links = {i["guid"]: (i["link"], i["enclosure"]["link"]) for i in data["items"]}
    assert links["urn:a"] == (
        "https://site.example/podcast/episodes/1/page",
        "https://site.example/podcast/episodes/1/a.mp3",
    )
    assert links["urn:b"] == ("", "https://cdn.example/b/b.mp3")


def test_relative_xml_base_resolves_against_the_fetched_url():
    xml = b"""<feed xmlns="http://www.w3.org/2005/Atom" xml:base="media/">
      <entry><id>urn:a</id><link rel="enclosure" href="a.mp3"/></entry></feed>"""
    data = parse_feed(xml, 10, "https://feeds.example/show/atom.xml")
    assert data["items"][0]["enclosure"]["link"] == "https://feeds.example/show/media/a.mp3"


def test_future_dates_sort_as_now_but_keep_their_pubdate():
    recent = (datetime.now(UTC) - timedelta(minutes=5)).strftime(RFC_822)
    xml = rss(
        item("older", "Mon, 01 Jan 2024 00:00:00 GMT")
        + item("typo", "Sat, 01 Jan 2099 00:00:00 GMT")
        + item("far-typo", "Fri, 01 Jan 2100 00:00:00 GMT")
        + item("recent", recent)
    )

    items = parse_feed(xml, 10)["items"]

    # Both future dates count as "now", so they tie and keep the publisher's order
    # instead of ranking by how far ahead they claim to be.
    assert [i["guid"] for i in items] == ["typo", "far-typo", "recent", "older"]
    assert items[1]["pubDate"] == "2100-01-01T00:00:00Z"


@pytest.mark.parametrize("duration", ["²", "³", "9" * 5000])
def test_durations_int_cannot_read_are_kept_as_written(duration):
    xml = rss(item("a", extra=f"<itunes:duration>{duration}</itunes:duration>"))
    assert parse_feed(xml, 10)["items"][0]["enclosure"]["duration"] == duration


def test_a_malformed_ipv6_url_is_kept_rather_than_failing_the_feed():
    xml = rss(
        item(
            "a", extra='<link>http://[oops</link><enclosure url="http://[::1" type="audio/mpeg"/>'
        ),
        channel="<title>Show</title><link>http://[bad</link>",
    )
    parsed = parse_feed(xml, 10, url="https://example.com/feed.xml")
    assert parsed["feed"]["link"] == "http://[bad"
    assert parsed["items"][0]["enclosure"]["link"] == "http://[::1"


@pytest.mark.parametrize("date", ["0001-01-01T00:00:00+01:00", "9999-12-31T23:59:59-01:00"])
def test_dates_outside_datetime_range_after_utc_are_kept_as_written(date):
    assert parse_feed(rss(item("a", date=date)), 10)["items"][0]["pubDate"] == date


def test_a_year_too_large_for_a_c_long_is_kept_raw_instead_of_failing_the_feed():
    # email.utils builds the datetime with C longs, so an oversized year raised
    # OverflowError, which /feed doesn't catch: one bad pubDate made the whole feed a 500.
    date = "Thu, 05 Dec 99999999999999999999 10:00:00 +0000"
    xml = rss(item("a", date=date) + item("b", "Mon, 01 Jan 2024 00:00:00 GMT"))

    items = parse_feed(xml, 10)["items"]

    assert [i["guid"] for i in items] == ["b", "a"]
    assert items[1]["pubDate"] == date


@pytest.mark.parametrize(
    ("date", "expected"),
    [
        ("Tue, 01 Jan 999 00:00:00 +0000", "0999-01-01T00:00:00Z"),
        ("0042-06-15T12:00:00Z", "0042-06-15T12:00:00Z"),
    ],
)
def test_years_before_1000_keep_four_digits(date, expected):
    # glibc's strftime("%Y") doesn't pad, so the Linux container reported "999-01-01..."
    assert parse_feed(rss(item("a", date=date)), 10)["items"][0]["pubDate"] == expected


@pytest.mark.parametrize("encoding", ["Shift_JIS", "GB2312", "Big5", "EUC-KR"])
def test_multibyte_encodings_are_decoded(encoding):
    title = {"Shift_JIS": "日本語", "GB2312": "中文", "Big5": "中文", "EUC-KR": "한국어"}[encoding]
    xml = (
        f'<?xml version="1.0" encoding="{encoding}"?>\n'
        f"<rss><channel><title>{title}</title></channel></rss>"
    )
    assert parse_feed(xml.encode(encoding), 10)["feed"]["title"] == title


@pytest.mark.parametrize("encoding", ["utf8", "UTF8", "utf_8", "U8"])
@pytest.mark.parametrize("bom", [b"", codecs.BOM_UTF8])
def test_utf8_aliases_keep_non_ascii_text(encoding, bom):
    xml = (
        f'<?xml version="1.0" encoding="{encoding}"?>\n'
        "<rss><channel><title>Café “Live” 🎙</title></channel></rss>"
    )
    assert parse_feed(bom + xml.encode(), 10)["feed"]["title"] == "Café “Live” 🎙"


@pytest.mark.parametrize("encoding", ["latin1", "l1", "cp819", "windows-1252"])
def test_single_byte_aliases_keep_non_ascii_text(encoding):
    xml = (
        f'<?xml version="1.0" encoding="{encoding}"?>\n'
        "<rss><channel><title>Café</title></channel></rss>"
    )
    assert parse_feed(xml.encode(encoding), 10)["feed"]["title"] == "Café"


# A UTF-8 byte order mark outranks a declaration that disagrees with it: the
# document was saved as UTF-8 and mislabelled. A Latin-1 label read the text as
# mojibake, and labels that are decoded here failed the whole feed on the BOM.
@pytest.mark.parametrize("encoding", ["ISO-8859-1", "windows-1252", "latin1", "Shift_JIS", "UTFi8"])
def test_a_utf8_byte_order_mark_outranks_the_declared_encoding(encoding):
    xml = (
        f'<?xml version="1.0" encoding="{encoding}"?>\n'
        "<rss><channel><title>Café “Live”</title></channel></rss>"
    )
    parsed = parse_feed(codecs.BOM_UTF8 + xml.encode(), 10)
    assert parsed["feed"]["title"] == "Café “Live”"


def test_an_unknown_encoding_is_a_feed_error():
    with pytest.raises(FeedError, match="unknown encoding"):
        parse_feed(b'<?xml version="1.0" encoding="UTFi8"?><rss><channel/></rss>', 10)


@pytest.mark.parametrize(
    "prolog",
    [
        b'<?xml-stylesheet type="text/xsl" href="feed.xsl" encoding="fake"?>',
        b'<?xml-stylesheet type="text/xsl" encoding="Shift_JIS" href="feed.xsl"?>',
        b'\xef\xbb\xbf<?xml-stylesheet type="text/xsl" encoding="fake"?>',
        b'<?xml version="1.0" x-encoding="fake"?>',
    ],
)
def test_xml_processing_instructions_are_not_treated_as_xml_declarations(prolog):
    from container_src.rss import _DECLARATION

    assert _DECLARATION.match(prolog) is None
    if not prolog.startswith(b'<?xml version="1.0"'):
        xml = prolog + "<rss><channel><title>Café Show</title></channel></rss>".encode()
        assert parse_feed(xml, 10)["feed"]["title"] == "Café Show"


# Python codecs that aren't character sets: the bytes-to-bytes ones raised
# LookupError and "undefined" UnicodeError, both 500s, and the rest decoded.
@pytest.mark.parametrize(
    "encoding",
    ["base64", "zlib", "rot13", "hex", "undefined", "punycode", "idna", "unicode_escape", "\x00"],
)
def test_python_only_codecs_are_unknown_encodings(encoding):
    with pytest.raises(FeedError, match="unknown encoding"):
        parse_feed(f'<?xml version="1.0" encoding="{encoding}"?><rss><channel/></rss>'.encode(), 10)


def test_a_punycode_declaration_is_refused_before_decoding():
    # Python's punycode decoder is quadratic: 400 KB took 13 seconds, so a
    # 25 MB feed would have held a parse thread for hours.
    xml = b'<?xml version="1.0" encoding="punycode"?><rss><channel/></rss>-' + b"a" * 300_000
    started = time.perf_counter()
    with pytest.raises(FeedError):
        parse_feed(xml, 10)
    assert time.perf_counter() - started < 1


@pytest.mark.parametrize(
    "prefix",
    [b"<!-- <x> -->", b"<?pi <x> ?>"],
)
def test_entity_declarations_hidden_behind_a_comment_or_pi_are_rejected(prefix):
    xml = (
        prefix
        + b'<!DOCTYPE rss [<!ENTITY a "hello">]><rss><channel><title>&a;</title></channel></rss>'
    )
    with pytest.raises(FeedError, match="entities"):
        parse_feed(xml, 10)


def test_entity_declarations_in_utf16_are_rejected():
    xml = (
        '<?xml version="1.0" encoding="UTF-16"?><!DOCTYPE rss [<!ENTITY a "hello">]>'
        "<rss><channel><title>&a;</title></channel></rss>"
    )
    with pytest.raises(FeedError, match="entities"):
        parse_feed(xml.encode("utf-16"), 10)


def test_a_doctype_without_entities_still_parses():
    xml = b'<!DOCTYPE rss PUBLIC "-//Netscape Communications//DTD RSS 0.91//EN" "http://my.netscape.com/publish/formats/rss-0.91.dtd"><rss><channel><title>Old</title></channel></rss>'
    assert parse_feed(xml, 10)["feed"]["title"] == "Old"


def test_unclosed_angle_brackets_in_a_description_strip_in_linear_time():
    xml = rss(item("a", extra="<description><![CDATA[" + "<" * 200_000 + "]]></description>"))
    start = time.perf_counter()
    parse_feed(xml, 10)
    assert time.perf_counter() - start < 2


@pytest.mark.parametrize(
    ("date", "expected"),
    [
        # Long month names other than the full name, with or without a period
        ("Thu, 05 Sept 2024 10:00:00 +0000", "2024-09-05T10:00:00Z"),
        ("Thu, 05 Sept. 2024 10:00:00 +0000", "2024-09-05T10:00:00Z"),
        ("Thu, 05 Dec. 2024 10:00:00 +0000", "2024-12-05T10:00:00Z"),
        # 12-hour clocks: "PM" was taken for the zone, dropping both
        ("Thu, 05 Dec 2024 10:00:00 PM EST", "2024-12-06T03:00:00Z"),
        ("Thu, 05 Dec 2024 12:30 AM -0500", "2024-12-05T05:30:00Z"),
        ("Thu, 05 Dec 2024 12:30 p.m. GMT", "2024-12-05T12:30:00Z"),
        # No time: noon UTC, the same calendar day almost everywhere
        ("Thu, 05 Dec 2024", "2024-12-05T12:00:00Z"),
        ("5 December 2024", "2024-12-05T12:00:00Z"),
        ("Thurs, 5 Sept 24", "2024-09-05T12:00:00Z"),
        ("Thurs 5 Sept 24", "2024-09-05T12:00:00Z"),
        # A trailing comment needs a space for email.utils to recognize the named zone.
        ("Thu, 05 Dec 2024 10:00:00 EST(studio time)", "2024-12-05T15:00:00Z"),
        ("Thu, 05 Dec 2024 10:00:00 pm pdt(local time)", "2024-12-06T05:00:00Z"),
        # Unchanged
        ("Wed, 15 Jan 2026 12:00:00 -0500", "2026-01-15T17:00:00Z"),
        ("Thu, 05 May 2024 10:00:00 MST", "2024-05-05T17:00:00Z"),
        ("Thu, 05 Mars 2024 10:00:00 +0000", "Thu, 05 Mars 2024 10:00:00 +0000"),
        # RFC 3339 allows lowercase "t" and "z".
        ("2026-01-15t12:00:00z", "2026-01-15T12:00:00Z"),
        # Colon-separated numeric offsets in RFC 822 dates must not be dropped as UTC.
        ("Thu, 05 Dec 2024 10:00:00 -05:00", "2024-12-05T15:00:00Z"),
        ("Thu, 05 Dec 2024 10:00:00 +05:30", "2024-12-05T04:30:00Z"),
        ("Thu, 05 Dec 2024 10:00:00-05:00", "2024-12-05T15:00:00Z"),
        ("Thu, 05 Dec 2024 10:00:00+05:30", "2024-12-05T04:30:00Z"),
        ("Thu, 05 Dec 2024 10:00:00 +5:30", "2024-12-05T04:30:00Z"),
        ("Thu, 05 Dec 2024 10:00:00 -5:00", "2024-12-05T15:00:00Z"),
        ("Thu, 05 Dec 2024 10:00:00 PM -05:00", "2024-12-06T03:00:00Z"),
        ("Thu, 05 Dec 2024 10:00:00PM-05:00", "2024-12-06T03:00:00Z"),
        ("Thu, 05 Dec 2024 10:00:00 -05:00 (EST)", "2024-12-05T15:00:00Z"),
        ("Thu, 05 Dec 2024 10:00:00-05:00 (EST)", "2024-12-05T15:00:00Z"),
        ("Thu, 05 Dec 2024 9:05-05:00", "2024-12-05T14:05:00Z"),
        ("Thu, 05 Dec 2024 9:05+05:30", "2024-12-05T03:35:00Z"),
        ("Thu, 05 Dec 2024 9:05-05:00 (EST)", "2024-12-05T14:05:00Z"),
        ("Thu, 05 Dec 2024 9:05-05:00(EST)", "2024-12-05T14:05:00Z"),
        # Compact RFC 822 numeric offsets immediately followed by a comment must not be dropped.
        ("Thu, 05 Dec 2024 10:00:00 -0500(EST)", "2024-12-05T15:00:00Z"),
        ("Thu, 05 Dec 2024 10:00:00-0500(EST)", "2024-12-05T15:00:00Z"),
        ("Thu, 05 Dec 2024 10:00:00 +0530(IST)", "2024-12-05T04:30:00Z"),
        ("Thu, 05 Dec 2024 10:00:00+0530(IST)", "2024-12-05T04:30:00Z"),
        ("Thu, 05 Dec 2024 9:05-0500(EST)", "2024-12-05T14:05:00Z"),
        ("Thu, 05 Dec 2024 10:00:00PM-0500(EST)", "2024-12-06T03:00:00Z"),
        # Unspaced and single-digit-hour compact offsets before whitespace or a comment.
        ("Thu, 05 Dec 2024 10:00:00-0500 (EST)", "2024-12-05T15:00:00Z"),
        ("Thu, 05 Dec 2024 10:00:00+0530 (IST)", "2024-12-05T04:30:00Z"),
        ("Thu, 05 Dec 2024 9:05-0500 (EST)", "2024-12-05T14:05:00Z"),
        ("Thu, 05 Dec 2024 10:00:00PM-0500 (EST)", "2024-12-06T03:00:00Z"),
        ("Thu, 05 Dec 2024 10:00:00+0530 GMT", "2024-12-05T04:30:00Z"),
        ("Thu, 05 Dec 2024 10:00:00+0530\t(IST)", "2024-12-05T04:30:00Z"),
        ("Thu, 05 Dec 2024 10:00:00 +530(IST)", "2024-12-05T04:30:00Z"),
        ("Thu, 05 Dec 2024 10:00:00-500 (EST)", "2024-12-05T15:00:00Z"),
        ("Thu, 05 Dec 2024 10:00:00-500(EST)", "2024-12-05T15:00:00Z"),
        # GMT/UTC prefixes with numeric offsets must not drop the offset as UTC.
        ("Thu, 05 Dec 2024 10:00:00 GMT+02:00", "2024-12-05T08:00:00Z"),
        ("Thu, 05 Dec 2024 10:00:00 GMT+0200", "2024-12-05T08:00:00Z"),
        ("Thu, 05 Dec 2024 10:00:00 UTC-05:00", "2024-12-05T15:00:00Z"),
        ("Thu, 05 Dec 2024 10:00:00 UTC-5:00", "2024-12-05T15:00:00Z"),
        ("Thu, 05 Dec 2024 10:00:00 GMT-0500 (EST)", "2024-12-05T15:00:00Z"),
        ("Thu, 05 Dec 2024 10:00:00 GMT +0200", "2024-12-05T08:00:00Z"),
        ("Thu, 05 Dec 2024 10:00:00 UTC +05:30", "2024-12-05T04:30:00Z"),
        ("Thu, 05 Dec 2024 10:00:00 GMT-5", "2024-12-05T15:00:00Z"),
        ("Thu, 05 Dec 2024 10:00:00 UTC+2", "2024-12-05T08:00:00Z"),
        ("Thu, 05 Dec 2024 10:00:00 gmt+05:30(IST)", "2024-12-05T04:30:00Z"),
        ("Thu, 05 Dec 2024 10:00:00GMT+02:00", "2024-12-05T08:00:00Z"),
        ("Thu, 05 Dec 2024 10:00:00 PM GMT+02:00", "2024-12-05T20:00:00Z"),
        ("Thu, 05 Dec 2024 10:00:00 +05:30 (GMT+05:30)", "2024-12-05T04:30:00Z"),
        # UT-prefixed numeric offsets (RFC 2822) must not drop the offset as UTC.
        ("Thu, 05 Dec 2024 10:00:00 UT+02:00", "2024-12-05T08:00:00Z"),
        ("Thu, 05 Dec 2024 10:00:00 UT-0500", "2024-12-05T15:00:00Z"),
        ("Thu, 05 Dec 2024 10:00:00 UT +05:30", "2024-12-05T04:30:00Z"),
        ("Thu, 05 Dec 2024 10:00:00 UT-5", "2024-12-05T15:00:00Z"),
        ("Thu, 05 Dec 2024 10:00:00 ut+02:00(CEST)", "2024-12-05T08:00:00Z"),
        ("Thu, 05 Dec 2024 10:00:00UT+02:00", "2024-12-05T08:00:00Z"),
        # Hour-only numeric offsets must not be misread as minutes or dropped before a comment.
        ("Thu, 05 Dec 2024 10:00:00 +05", "2024-12-05T05:00:00Z"),
        ("Thu, 05 Dec 2024 10:00:00 -05", "2024-12-05T15:00:00Z"),
        ("Thu, 05 Dec 2024 10:00:00 +5", "2024-12-05T05:00:00Z"),
        ("Thu, 05 Dec 2024 10:00:00 -5", "2024-12-05T15:00:00Z"),
        ("Thu, 05 Dec 2024 10:00:00+05", "2024-12-05T05:00:00Z"),
        ("Thu, 05 Dec 2024 10:00:00-05(EST)", "2024-12-05T15:00:00Z"),
        ("Thu, 05 Dec 2024 10:00:00 +12 (NZST)", "2024-12-04T22:00:00Z"),
        ("Thu, 05 Dec 2024 10:00:00 PM -05", "2024-12-06T03:00:00Z"),
        # Unspaced UTC zone suffixes immediately after the time must parse as UTC.
        ("Thu, 05 Dec 2024 10:00:00Z", "2024-12-05T10:00:00Z"),
        ("Thu, 05 Dec 2024 10:00:00z", "2024-12-05T10:00:00Z"),
        ("Thu, 05 Dec 2024 10:00Z", "2024-12-05T10:00:00Z"),
        ("Thu, 05 Dec 2024 10:00:00Z (UTC)", "2024-12-05T10:00:00Z"),
        ("Thu, 05 Dec 2024 10:00:00Z(UTC)", "2024-12-05T10:00:00Z"),
        ("Thu, 05 Dec 2024 10:00:00GMT", "2024-12-05T10:00:00Z"),
        ("Thu, 05 Dec 2024 10:00:00UTC", "2024-12-05T10:00:00Z"),
        ("Thu, 05 Dec 2024 10:00:00UT", "2024-12-05T10:00:00Z"),
        # 12-hour markers directly followed by UTC zone suffixes must not drop AM/PM.
        ("Thu, 05 Dec 2024 10:00:00 PMZ", "2024-12-05T22:00:00Z"),
        ("Thu, 05 Dec 2024 10:00:00 AMZ", "2024-12-05T10:00:00Z"),
        ("Thu, 05 Dec 2024 12:00:00 AMZ", "2024-12-05T00:00:00Z"),
        ("Thu, 05 Dec 2024 10:00:00 PMGMT", "2024-12-05T22:00:00Z"),
        ("Thu, 05 Dec 2024 10:00:00 PMUTC", "2024-12-05T22:00:00Z"),
        ("Thu, 05 Dec 2024 10:00:00 PMUT", "2024-12-05T22:00:00Z"),
        ("Thu, 05 Dec 2024 10:00:00 PMGMT+02:00", "2024-12-05T20:00:00Z"),
        ("Thu, 05 Dec 2024 10:00PMZ", "2024-12-05T22:00:00Z"),
        ("Thu, 05 Dec 2024 10:00:00pmz", "2024-12-05T22:00:00Z"),
    ],
)
def test_common_rfc_822_variants_are_read(date, expected):
    assert parse_feed(rss(item("a", date=date)), 10)["items"][0]["pubDate"] == expected


def test_a_date_without_a_time_sorts_with_the_dated_items():
    # A hand-added episode dated "Thu, 05 Dec 2024" used to sort after every
    # dated one, so a short count dropped the newest episode.
    xml = rss(
        item("ep1", "Mon, 04 Nov 2024 09:00:00 GMT")
        + item("ep2", "Mon, 18 Nov 2024 09:00:00 GMT")
        + item("ep3", "Thu, 05 Dec 2024")
    )
    assert [i["guid"] for i in parse_feed(xml, 2)["items"]] == ["ep3", "ep2"]


# --- Size of the parsed tree -----------------------------------------------------
# 24 MB of the shapes below, inside the 25 MB download cap, took 0.6 to 2.4 GB
# of memory and up to 9 s of CPU before the parser counted nodes.

BOMB_BYTES = 24 * 1024 * 1024


@pytest.mark.parametrize(
    ("unit", "message"),
    [
        (b"<item/>", "too many elements"),
        (b"<x/>", "too many elements"),
        (b"<x>", "too many elements"),  # nesting, never closed
        (b"<item><guid>1</guid></item>", "too many elements"),
    ],
)
def test_element_bombs_are_refused_before_the_tree_is_built(unit, message):
    xml = rss((unit * (BOMB_BYTES // len(unit))).decode())
    started = time.monotonic()
    with pytest.raises(FeedError, match=message):
        parse_feed(xml, 300)
    assert time.monotonic() - started < 5


def test_one_tag_with_millions_of_attributes_is_refused():
    attributes = b" ".join(b"a%07x=''" % n for n in range(BOMB_BYTES // 12))
    with pytest.raises(FeedError, match="too many attributes"):
        parse_feed(rss("<x " + attributes.decode() + "/>"), 300)


def test_attributes_count_towards_the_node_limit(monkeypatch):
    import container_src.rss as rss_module

    monkeypatch.setattr(rss_module, "MAX_NODES", 10)
    assert parse_feed(rss(item("ep")), 10)["items"]  # 7 elements
    with pytest.raises(FeedError, match="too many elements"):
        parse_feed(rss('<x a="1" b="2" c="3" d="4"/>' + item("ep")), 10)


def test_long_text_with_equals_signs_is_not_mistaken_for_attributes():
    # Show notes full of URLs: one run without "<", but its "=" are text.
    notes = "https://example.com/?a=1&amp;b=2 " * 20_000
    data = parse_feed(rss(item("ep", extra=f"<description>{notes}</description>")), 10)
    assert data["items"][0]["description"].startswith("https://example.com/?a=1&b=2")


def test_only_the_returned_items_are_built(monkeypatch):
    import container_src.rss as rss_module

    built = []
    real = rss_module._rss_item
    monkeypatch.setattr(rss_module, "_rss_item", lambda *a: built.append(1) or real(*a))
    dated = (item(f"ep{n}", f"Wed, 01 Jan 2025 00:00:{n % 60:02d} GMT") for n in range(5000))
    xml = rss("".join(dated))
    data = parse_feed(xml, 3)
    assert len(data["items"]) == 3
    assert len(built) == 3


def test_a_large_realistic_feed_is_under_the_node_limit():
    # About 2.8 KB and 19 elements and attributes an episode, as big hosted
    # feeds are: 24 MB of them parse.
    episode = (
        "<item><title>Episode {n}</title><itunes:title>Episode {n}</itunes:title>"
        "<description>{notes}</description><itunes:summary>{notes}</itunes:summary>"
        "<content:encoded><![CDATA[<p>{notes}</p>]]></content:encoded>"
        '<pubDate>Wed, 15 Jan 2025 12:00:00 GMT</pubDate><guid isPermaLink="false">{n}</guid>'
        '<enclosure url="https://cdn.example.com/{n}.mp3?source=feed" length="1" '
        'type="audio/mpeg"/><itunes:author>Host</itunes:author>'
        '<itunes:image href="https://cdn.example.com/{n}.jpg"/>'
        "<itunes:duration>3600</itunes:duration><itunes:explicit>false</itunes:explicit>"
        "<itunes:episodeType>full</itunes:episodeType></item>"
    )
    notes = "Show notes. " * 60
    one = episode.format(n=0, notes=notes)
    count = BOMB_BYTES // len(one)
    xml = rss(
        "".join(episode.format(n=n, notes=notes) for n in range(count)),
        '<title>Show</title><atom:link xmlns:atom="http://www.w3.org/2005/Atom" href="x"/>',
    ).replace(b"<rss ", b'<rss xmlns:content="http://purl.org/rss/1.0/modules/content/" ')
    assert len(xml) > 20 * 1024 * 1024
    assert len(parse_feed(xml, 300)["items"]) == 300


# --- Episode identity --------------------------------------------------------------


def test_repeated_guids_get_suffixes_that_survive_new_episodes():
    # The client keys played marks, resume positions and the queue by guid. It
    # told repeats apart by list position, which every new episode shifts.
    older = [
        item("rerun", "Wed, 01 Jan 2025 00:00:00 GMT", '<enclosure url="https://cdn/a.mp3"/>'),
        item("rerun", "Tue, 01 Jan 2024 00:00:00 GMT", '<enclosure url="https://cdn/b.mp3"/>'),
        item("copy", "Mon, 01 Jan 2023 00:00:00 GMT"),
        item("copy", "Mon, 01 Jan 2023 00:00:00 GMT"),
        item("copy", "Mon, 01 Jan 2023 00:00:00 GMT"),
    ]
    before = [i["guid"] for i in parse_feed(rss("".join(older)), 10)["items"]]
    assert len(set(before)) == len(before)
    assert before[0] == "rerun"
    assert before[2] == "copy"
    assert before[1].startswith("rerun#")
    assert before[3].startswith("copy#")
    assert before[4] == before[3] + "-2"

    newest = item("new", "Thu, 01 Jan 2026 00:00:00 GMT")
    after = [i["guid"] for i in parse_feed(rss(newest + "".join(older)), 10)["items"]]
    assert after == ["new", *before]


@pytest.mark.parametrize("plain_type", ["text/plain", "text/plain; charset=utf-8", "Text/Plain"])
def test_atom_descriptions_respect_their_text_type(plain_type):
    xml = f"""<feed xmlns="http://www.w3.org/2005/Atom">
      <subtitle>Read  &lt;bonus&gt;  &amp;copy;</subtitle>
      <entry><id>text</id><summary type="text">Read &lt;bonus&gt; &amp;copy;</summary>
        <content>Not selected</content></entry>
      <entry><id>content</id><summary>  </summary>
        <content type="{plain_type}">Read &lt;bonus&gt; &amp;copy;</content></entry>
      <entry><id>html</id>
        <summary type="html">Read &lt;b&gt;this&lt;/b&gt; &amp;copy;</summary></entry>
    </feed>""".encode()

    data = parse_feed(xml, 10)

    assert data["feed"]["description"] == "Read <bonus> &copy;"
    assert {i["guid"]: i["description"] for i in data["items"]} == {
        "text": "Read <bonus> &copy;",
        "content": "Read <bonus> &copy;",
        "html": "Read this ©",
    }


def test_atom_description_uses_content_when_html_summary_renders_blank():
    xml = b"""<feed xmlns="http://www.w3.org/2005/Atom">
      <entry><id>episode</id>
        <summary type="html">&lt;p&gt;&amp;nbsp;&lt;br&gt;&lt;/p&gt;</summary>
        <content type="html">&lt;p&gt;Episode notes&lt;/p&gt;</content>
      </entry>
    </feed>"""

    assert parse_feed(xml, 10)["items"][0]["description"] == "Episode notes"


@pytest.mark.parametrize(
    ("media_type", "content", "expected"),
    [
        ("audio/mpeg", "SUQz", ""),
        ("Application/Octet-Stream; name=notes.bin", "AAEC", ""),
        ("Text/HTML; charset=utf-8", "&lt;p&gt;Episode notes&lt;/p&gt;", "Episode notes"),
    ],
)
def test_atom_description_fallback_does_not_display_binary_content(media_type, content, expected):
    xml = f"""<feed xmlns="http://www.w3.org/2005/Atom">
      <entry><id>episode</id>
        <summary type="html">&lt;p&gt;&amp;nbsp;&lt;/p&gt;</summary>
        <content type="{media_type}">{content}</content>
      </entry>
    </feed>""".encode()

    assert parse_feed(xml, 10)["items"][0]["description"] == expected


def test_atom_description_reads_xhtml_media_type_children():
    # An application/xhtml+xml content is markup inside the element, so its
    # show notes are in the child elements, not in element.text.
    xml = b"""<feed xmlns="http://www.w3.org/2005/Atom">
      <entry><id>episode</id>
        <content type="application/xhtml+xml">
          <div xmlns="http://www.w3.org/1999/xhtml"><p>Hello</p><p>Tom &amp; Jerry</p></div>
        </content>
      </entry>
    </feed>"""

    assert parse_feed(xml, 10)["items"][0]["description"] == "Hello Tom & Jerry"


@pytest.mark.parametrize(
    "content",
    [b"&lt;p&gt;Hi &lt;b&gt;there&lt;/b&gt;&lt;/p&gt;", b"<![CDATA[<p>Hi <b>there</b></p>]]>"],
)
def test_atom_description_strips_markup_in_string_only_xhtml_media_type(content):
    xml = (
        b'<feed xmlns="http://www.w3.org/2005/Atom"><entry><id>episode</id>'
        b'<content type="application/xhtml+xml">' + content + b"</content></entry></feed>"
    )

    assert parse_feed(xml, 10)["items"][0]["description"] == "Hi there"


def test_atom_titles_respect_their_text_type():
    xml = b"""<feed xmlns="http://www.w3.org/2005/Atom">
      <title type="html">The &lt;i&gt;Daily&lt;/i&gt; &amp;amp; Friends</title>
      <entry><id>html</id>
        <title type="html">Episode &lt;b&gt;one&lt;/b&gt; &amp;copy;</title></entry>
      <entry><id>text</id><title>Episode &lt;two&gt; &amp;copy;</title></entry>
    </feed>"""

    data = parse_feed(xml, 10)

    assert data["feed"]["title"] == "The Daily & Friends"
    assert {i["guid"]: i["title"] for i in data["items"]} == {
        "html": "Episode one ©",
        "text": "Episode <two> &copy;",
    }


def test_atom_xhtml_text_constructs_are_read():
    # type="xhtml" puts the text inside a <div>; titles came back empty, and
    # the client showed every episode as "Untitled episode".
    div = '<div xmlns="http://www.w3.org/1999/xhtml">'
    xml = (
        '<feed xmlns="http://www.w3.org/2005/Atom">'
        f'<title type="xhtml">{div}My <b>Show</b></div></title>'
        f'<subtitle type="xhtml">{div}Intro<p>About</p><p>it</p>Outro</div></subtitle>'
        f'<entry><id>1</id><title type="xhtml">{div}Episode <i>one</i></div></title>'
        f'<content type="xhtml">{div}<p>Show<b>notes</b><br/>Read &lt;bonus&gt;</p>'
        "</div></content></entry>"
        "<entry><id>2</id><title>Plain</title><summary>Text</summary></entry></feed>"
    ).encode()
    data = parse_feed(xml, 10)
    assert data["feed"]["title"] == "My Show"
    assert data["feed"]["description"] == "Intro About it Outro"
    assert [(i["title"], i["description"]) for i in data["items"]] == [
        ("Episode one", "Shownotes Read <bonus>"),
        ("Plain", "Text"),
    ]


@pytest.mark.parametrize(
    "tag", ["address", "article", "aside", "footer", "header", "main", "nav", "section"]
)
def test_atom_xhtml_sections_keep_word_boundaries(tag):
    xml = (
        '<feed xmlns="http://www.w3.org/2005/Atom">'
        '<entry><id>1</id><summary type="xhtml">'
        '<div xmlns="http://www.w3.org/1999/xhtml">'
        f"Contact<{tag}>Studio <b>2</b></{tag}>Directions"
        "</div></summary></entry></feed>"
    ).encode()

    assert parse_feed(xml, 1)["items"][0]["description"] == "Contact Studio 2 Directions"


def test_atom_text_construct_types_match_case_insensitively():
    div = '<div xmlns="http://www.w3.org/1999/xhtml">'
    xml = (
        '<feed xmlns="http://www.w3.org/2005/Atom">'
        '<title type="HTML">The &lt;i&gt;Daily&lt;/i&gt; &amp;amp; Friends</title>'
        f'<subtitle type="XHTML">{div}Show &lt;bonus&gt; &amp;copy;</div></subtitle>'
        "<entry><id>upper-text</id>"
        '<summary type="TEXT">Read &lt;bonus&gt; &amp;copy;</summary></entry>'
        f'<entry><id>upper-xhtml</id><title type="XHTML">{div}Ep <b>one</b></div></title>'
        f'<content type=" XHTML ">{div}Notes &lt;tag&gt; &amp;copy;</div></content></entry>'
        '<entry><id>upper-html</id><title type=" HTML ">Ep &lt;b&gt;two&lt;/b&gt;</title></entry>'
        "</feed>"
    ).encode()

    data = parse_feed(xml, 10)

    assert data["feed"]["title"] == "The Daily & Friends"
    assert data["feed"]["description"] == "Show <bonus> &copy;"
    assert {i["guid"]: (i["title"], i["description"]) for i in data["items"]} == {
        "upper-text": ("", "Read <bonus> &copy;"),
        "upper-xhtml": ("Ep one", "Notes <tag> &copy;"),
        "upper-html": ("Ep two", ""),
    }


@pytest.mark.parametrize(
    "image_attrs",
    [
        'url="cover.jpg" type="image/jpeg"',
        'url="cover.png" type="IMAGE/PNG"',
        'url="cover.jpg" medium="image"',
    ],
)
def test_rss_skips_image_enclosures_when_choosing_episode_audio(image_attrs):
    xml = rss(
        item(
            "ep",
            "Mon, 01 Jan 2024 00:00:00 GMT",
            f'<enclosure {image_attrs} length="10"/>'
            '<enclosure url="ep.mp3" type="audio/mpeg" length="999"/>',
        )
    )

    episode = parse_feed(xml, 10, "https://feeds.example/show/rss")["items"][0]

    assert episode["enclosure"] == {
        "link": "https://feeds.example/show/ep.mp3",
        "type": "audio/mpeg",
        "length": "999",
        "duration": "",
    }
    assert episode["guid"] == "ep"


def test_rss_image_only_enclosure_is_not_episode_audio():
    xml = rss(
        item(
            "ep",
            "Mon, 01 Jan 2024 00:00:00 GMT",
            '<enclosure url="cover.jpg" type="image/jpeg" length="10"/>',
        )
    )

    episode = parse_feed(xml, 10, "https://feeds.example/show/rss")["items"][0]

    assert episode["enclosure"] == {"link": "", "type": "", "length": "", "duration": ""}
    assert episode["guid"] == "ep"


@pytest.mark.parametrize("media_type", ["audio/mpeg", "VIDEO/MP4"])
def test_rss_audio_or_video_type_outranks_image_medium(media_type):
    xml = rss(
        item(
            "ep",
            "Mon, 01 Jan 2024 00:00:00 GMT",
            f'<enclosure url="ep.bin" type="{media_type}" medium="image" length="999"/>',
        )
    )

    episode = parse_feed(xml, 10, "https://feeds.example/show/rss")["items"][0]

    assert episode["enclosure"]["link"] == "https://feeds.example/show/ep.bin"


@pytest.mark.parametrize(
    "enclosures",
    [
        '<enclosure url="cover.jpg" type="image/jpeg"/><enclosure url="ep.mp3" type="audio/mpeg"/>',
        '<enclosure url="cover.jpg" type="image/jpeg"/>',
    ],
)
def test_rss_guid_fallback_is_unchanged_for_image_enclosures(enclosures):
    # Clients key saved state by guid, so choosing other audio must not re-key.
    xml = (
        "<rss><channel><title>Show</title><item><title>Ep</title>"
        f"{enclosures}</item></channel></rss>"
    ).encode()

    episode = parse_feed(xml, 10, "https://feeds.example/show/rss")["items"][0]

    assert episode["guid"] == "https://feeds.example/show/cover.jpg"
    assert not episode["enclosure"]["link"].endswith("cover.jpg")
