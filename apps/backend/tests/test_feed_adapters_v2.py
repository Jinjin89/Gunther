"""Offline adapter checks. Every DNS answer and HTTP response is supplied by this module."""

import json
import time
from contextlib import contextmanager
from dataclasses import fields, replace
from datetime import UTC, datetime, timedelta
from email.utils import format_datetime
from hashlib import sha256
from unittest.mock import Mock
from urllib.parse import parse_qs, quote, quote_plus, urlsplit

import pytest

from gunther import feed_adapters as feeds
from gunther.feed_adapters import (
    ADAPTERS,
    BridgeHttp,
    FeedBridgeConfig,
    FeedHttp,
    FeedRateLimitError,
    clear_radar_cache,
    discover_and_preview,
    extract_structured_blocks,
    extract_structured_blocks_ex,
    fetch_public_image,
    infer_category,
    normalize_rsshub_route,
)
from gunther.web_capture import (
    PublicWebUrlPolicy,
    WebCaptureConflictError,
    WebCaptureFetchError,
    WebCaptureTimeoutError,
    WebCaptureTooLargeError,
    WebCaptureValidationError,
    WebFetchResponse,
)

SITE = "https://writing.example.org"
BRIDGE = "http://127.0.0.1:1200"
IP = "93.184.216.34"
RSS = """<rss version="2.0"><channel><title>Journal</title><item>
<title>A new dispatch</title><link>https://writing.example.org/story</link>
</item></channel></rss>"""
PAGE = """<html><head><title>Field journal</title></head><body>
<nav><a href="/menu">Latest navigation links</a></nav>
<main><header><h2><a href="/ignored">The header links here</a></h2></header>
<article><a href="/p/one">First <b>dispatch</b> from the coast</a></article>
<h2><a href="/p/two">The second expedition</a></h2>
<h3><a href="/p/two#again">The same expedition</a></h3>
<h3><a href="/short">Next</a></h3>
<aside><article><a href="/sidebar">A sidebar recommendation</a></article></aside>
<h2><a href="https://elsewhere.example.org/out">An external reference</a></h2>
<footer><article><a href="/about">About this publication</a></article></footer>
</main></body></html>"""


class Transport:
    def __init__(self):
        self.routes = {}
        self.calls = []
        self.headers = []
        self.timeouts = []
        self.resolutions = []

    def resolve(self, host, port):
        self.resolutions.append((host, port))
        return ["192.168.1.1" if host == "private.example.org" else IP]

    def fetch(self, target, *, timeout_seconds, accept=None, headers=None):
        self.calls.append(target)
        self.timeouts.append(timeout_seconds)
        self.headers.append(headers or {})
        return self.routes.get(target.url, WebFetchResponse(404, {}, b""))

    def add(self, url, body, media="application/xml", **headers):
        data = body.encode() if isinstance(body, str) else body
        self.routes[url] = WebFetchResponse(200, {"Content-Type": media, **headers}, data)

    def redirect(self, url, location):
        self.routes[url] = WebFetchResponse(302, {"Location": location}, b"")

    @property
    def urls(self):
        return [target.url for target in self.calls]


@pytest.fixture
def http(monkeypatch):
    monkeypatch.setattr(feeds, "HOST_INTERVAL", 0)
    monkeypatch.setattr(feeds, "_hosts", {})
    monkeypatch.setattr(feeds, "_next_host_sweep", 0.0)
    monkeypatch.setattr(feeds, "_radar_cache", {})
    monkeypatch.setattr(feeds, "_bridge_revision", 0)
    transport = Transport()
    return FeedHttp(PublicWebUrlPolicy(transport), transport)


def test_repository_offers_two_verified_endpoints_without_loading_a_page(http):
    url = "https://github.com/owner/project"
    result = discover_and_preview(url, http)
    assert [link["url"] for link in result.discovered_feeds] == [
        url + "/releases.atom", url + "/commits.atom",
    ]
    for link in result.discovered_feeds:
        assert link["category"] == "releases"
        assert link["adapter"] == "rss_atom"
        assert link["method"] == "official_route"
    assert http.fetcher.urls == []
    assert http.fetcher.resolutions == [("github.com", 443)]


@pytest.mark.parametrize(("page", "target", "category"), [
    ("github.com/org/code/releases", "github.com/org/code/releases.atom", "releases"),
    ("github.com/org/code/commits", "github.com/org/code/commits.atom", "releases"),
    ("youtube.com/channel/UC_123", "www.youtube.com/feeds/videos.xml?channel_id=UC_123", "media"),
    ("www.youtube.com/playlist?list=PL12&extra=x",
     "www.youtube.com/feeds/videos.xml?playlist_id=PL12", "media"),
    ("reddit.com/r/topics/", "www.reddit.com/r/topics/.rss", "discussions"),
    ("writing.substack.com", "writing.substack.com/feed", "articles"),
    ("bsky.app/profile/handle.example.org", "bsky.app/profile/handle.example.org/rss",
     "discussions"),
    ("social.example.org/@reader", "social.example.org/@reader.rss", "discussions"),
])
def test_single_official_route_is_decoded(page, target, category, http):
    endpoint = "https://" + target
    http.fetcher.add(endpoint, RSS, "text/html")
    preview = ADAPTERS["auto"].fetch({"url": "https://" + page}, http)
    assert preview.discovery_method == "official_route"
    assert preview.adapter == "rss_atom"
    assert preview.resolved_config == {"url": endpoint}
    assert preview.suggested_category == category
    assert preview.entries[0].title == "A new dispatch"
    assert http.fetcher.urls == [endpoint]


def test_selected_official_endpoint_retains_the_route_category_with_one_request(http):
    repo = "https://github.com/org/project"
    choice = discover_and_preview(repo, http).discovered_feeds[0]
    http.fetcher.add(choice["url"], RSS)
    result = discover_and_preview(choice["url"], http)
    assert result.suggested_category == choice["category"] == "releases"
    assert http.fetcher.urls == [choice["url"]]


def test_unconfirmed_profile_falls_back_to_the_pasted_page(http):
    url = SITE + "/@author"
    http.fetcher.add(url + ".rss", "<html>Not a feed</html>", "text/html")
    http.fetcher.add(url, PAGE, "text/html")
    result = discover_and_preview(url, http, include_common_paths=False)
    assert result.adapter == "page_links"
    assert result.suggested_category == "articles"
    assert http.fetcher.urls == [url + ".rss", url]


@pytest.mark.parametrize(("adapter", "url", "category"), [
    ("pubmed", "", "papers"), ("arxiv", "", "papers"), ("web_watch", "", "news"),
    ("rss_atom", SITE + "/podcasts/feed", "articles"),
    ("rss_atom", SITE + "/blog/changelog-notes/feed", "articles"),
    ("rss_atom", SITE + "/hn-team/feed", "articles"),
    ("rss_atom", "https://news.ycombinator.com/rss", "articles"),
    ("rss_atom", "https://lobste.rs/rss", "articles"),
    ("rss_atom", SITE + "/@someone.rss", "articles"),
    ("rss_atom", SITE + "/feed?type=podcast", "articles"),
])
def test_infer_category_uses_structured_fields(adapter, url, category):
    assert infer_category(adapter, url=url) == category


def test_academic_majority_counts_distinct_entries_not_the_number_of_identifiers(http):
    assert infer_category("rsshub", route="github/releases/a/b") == "articles"
    assert infer_category("rss_atom", identifiers=["doi:one", "pmid:2", ""]) == "papers"
    assert infer_category("rss_atom", media=[{"kind": "audio"}]) == "media"
    entries = [
        {"id": "doi:10.1234/abc", "url": SITE + "/a", "title": "First"},
        {"id": "second", "url": SITE + "/b", "title": "Second"},
    ]
    url = SITE + "/feed"
    http.fetcher.add(url, json.dumps({"title": "Reading", "items": entries}), "text/plain")
    preview = discover_and_preview(url, http)
    assert preview.suggested_category == "articles"
    entries.append({"id": "pmid:321", "url": SITE + "/c", "title": "Third"})
    http.fetcher.add(url, json.dumps({"title": "Reading", "items": entries}))
    assert discover_and_preview(url, http).suggested_category == "papers"


def test_inert_html_blocks_keep_text_and_only_safe_opt_in_links():
    html = """
    <header>Menu</header><h1>The <em>title</em></h1><p>Visit
    <a href="../ref" onclick="bad()">this source</a> and <a href="javascript:bad()">more</a></p>
    <blockquote><p>First</p><p>Second</p></blockquote>
    <ol><li>One</li><li>Two</li></ol><pre><code>if x:\n    run()</code></pre>
    <img src="/figure.png" alt="Figure one" onerror="bad()">
    <img src="/pixel" width="1" height="1"><img src="/t" height="1px">
    <img src="data:image/png,abc"><img src="http://127.0.0.1/secret">
    <script>bad()</script><style>bad()</style><noscript>bad()</noscript>
    <aside>bad()</aside><nav>bad()</nav><footer>bad()</footer><object>bad()</object>
    <svg>bad()</svg><form>bad()</form><iframe>bad()</iframe><template>bad()</template>
    <embed src="https://tracker.example.org"><code>finish()</code>"""
    blocks, images, text, minutes = extract_structured_blocks(html, SITE + "/dir/index")
    assert [block["kind"] for block in blocks] == [
        "heading", "paragraph", "quote", "list", "code", "image", "paragraph",
    ]
    assert blocks[0] == {
        "kind": "heading", "level": 2, "text": "The title",
        "runs": [{"start": 4, "end": 9, "marks": ["em"]}],
    }
    assert blocks[1]["links"] == [{"text": "this source", "url": SITE + "/ref"}]
    assert blocks[2]["text"] == "First Second"
    assert blocks[3]["items"] == ["One", "Two"]
    assert blocks[4]["text"] == "if x:\n    run()"
    assert blocks[-1]["text"] == "finish()"
    assert blocks[-1]["runs"] == [{"start": 0, "end": len("finish()"), "marks": ["code"]}]
    assert images == ({"kind": "image", "url": SITE + "/figure.png", "alt": "Figure one"},)
    assert blocks[5] == images[0]
    assert extract_structured_blocks_ex(html, SITE + "/dir/index")[:4] == (
        blocks, images, text, minutes,
    )
    assert text.count("this source") == 1 and "Figure one" not in text
    serialized = json.dumps([blocks, images, text])
    for value in ("Menu", "bad()", "javascript:", "data:", "<img", "tracker", "pixel", "127."):
        assert value not in serialized


def test_reader_selects_largest_visible_article_before_spending_the_text_budget():
    chrome = "Menu and cookie notice " * 2000
    html = f"""<html><body><div>{chrome}<img src="/banner"></div>
      <aside><article>{chrome}</article></aside>
      <main><div>{chrome}</div>
        <article>Brief<script>{chrome}</script></article>
        <article>
          <h2>Field notes</h2><p>Read <a href="/source">the source</a>.</p>
          <img src="/figure" alt="Illustration">
        </article>
        <article>Short note</article>
      </main><div>{chrome}</div></body></html>"""
    blocks, images, text, _, truncated = extract_structured_blocks_ex(html, SITE)
    assert text == "Field notes\nRead the source." and not truncated
    assert blocks[1]["links"] == [{"text": "the source", "url": SITE + "/source"}]
    assert [image["url"] for image in images] == [SITE + "/figure"]


def test_reader_uses_largest_main_when_articles_are_empty_and_keeps_unscoped_prose():
    html = """<div>Menu</div><main>Brief</main>
        <main><article><nav>Ignored</nav>  </article><p>The complete account.</p></main>
        <div>More chrome</div>"""
    assert extract_structured_blocks(html, SITE)[2] == "The complete account."
    fragment = "<div>Introduction</div><script>'<article>hidden</article>'</script><p>End</p>"
    assert extract_structured_blocks(fragment, SITE)[2] == "Introduction\nEnd"


def test_reader_applies_truncation_to_the_selected_subtree_only():
    html = "<div>" + "menu" * 500 + "</div><ARTICLE><p>" + "text" * 100 + "</p></ARTICLE>"
    _, _, text, _, truncated = extract_structured_blocks_ex(html, SITE, max_chars=80)
    assert text == "text" * 20 and truncated


def test_reading_budgets_cjk_lists_images_and_links():
    html = "<p>" + "".join(f'<a href="/{i}">Link {i}</a> ' for i in range(12)) + "</p>"
    html += "<ul>" + "".join(f"<li>{i}</li>" for i in range(40)) + "</ul>"
    html += "".join(f'<img src="/pic/{i}">' for i in range(10)) + "<p>" + "文" * 40_000
    blocks, images, text, minutes, truncated = extract_structured_blocks_ex(html, SITE)
    assert len(blocks[0]["links"]) == len(images) == 8
    assert len(blocks[1]["items"]) == 30
    encoded = json.dumps([blocks, images], separators=(",", ":"), ensure_ascii=False).encode()
    assert len(encoded) <= 32_000 and text.endswith("文") and minutes is not None and truncated
    assert extract_structured_blocks("文" * 880, SITE)[3] == 2
    assert extract_structured_blocks("word " * 220 + "文" * 440, SITE)[3] == 2
    assert extract_structured_blocks("short", SITE)[3] is None
    assert extract_structured_blocks("<p>one</p><p>two</p>", SITE, max_chars=5)[2] == "one\nt"


@pytest.mark.parametrize("tag", ["ul", "ol"])
def test_lists_and_quotes_preserve_safe_links_with_their_own_labels(tag):
    html = f"""<{tag}><li>See <a href="/pr">the change</a></li>
        <li><a href="/issue">Discussion</a> and <a href="javascript:bad()">more</a></li></{tag}>
        <blockquote><p>Read <a href="notes"><b>release</b> notes</a>.</p></blockquote>"""
    blocks, images, text, minutes, truncated = extract_structured_blocks_ex(html, SITE + "/blog/")
    assert blocks[0]["items"] == ["See the change", "Discussion and more"]
    assert blocks[0]["links"] == [
        {"text": "the change", "url": SITE + "/pr"},
        {"text": "Discussion", "url": SITE + "/issue"},
    ]
    assert blocks[1]["links"] == [{"text": "release notes", "url": SITE + "/blog/notes"}]
    assert not truncated
    assert extract_structured_blocks(html, SITE + "/blog/") == (blocks, images, text, minutes)


def test_block_and_link_caps_span_all_paragraphs_and_report_exact_limits(http):
    links = "".join(f'<p><a href="/{i}">Reference {i}</a></p>' for i in range(40))
    exact = links + "<p>Next</p>" * 80
    assert not extract_structured_blocks_ex(exact, SITE)[-1]
    overflow = links + '<p><a href="/overflow">More text</a></p>' + "<p>Next</p>" * 80
    blocks, _, text, _, truncated = extract_structured_blocks_ex(overflow, SITE)
    assert len(blocks) == 120 and truncated
    assert sum(len(block.get("links", [])) for block in blocks) == 40
    assert "More text" in text and "links" not in blocks[40]
    assert extract_structured_blocks_ex("文a", SITE, max_chars=4)[-1] is False
    assert extract_structured_blocks_ex("文文", SITE, max_chars=4)[2:] == ("文", None, True)
    http.fetcher.add(SITE + "/feed", json.dumps({"title": "News", "items": [
        {"id": "one", "url": "/article", "content_html": overflow},
    ]}))
    entry, = discover_and_preview(SITE + "/feed", http).entries
    assert entry.extra["truncated"] is True


def test_expanded_relative_links_share_one_byte_budget_and_keep_fitting_text():
    base = SITE + "/" + "x" * 3200 + "/"
    html = "".join(f'<p><a href="ref-{i}">Reference {i}</a></p>' for i in range(40))
    blocks, images, text, _, truncated = extract_structured_blocks_ex(html, base)
    assert truncated and text.endswith("Reference 39")
    assert 0 < sum(len(block.get("links", [])) for block in blocks) < 40
    assert len(json.dumps([blocks, images], separators=(",", ":")).encode()) <= 32_000
    code = "<pre>" + '"\\' * 15_000 + "</pre>"
    blocks, images, _, _, truncated = extract_structured_blocks_ex(code, SITE)
    assert truncated and blocks[0]["kind"] == "code"
    assert len(json.dumps([blocks, images], separators=(",", ":")).encode()) <= 32_000


def test_fragment_links_and_poll_endpoints_never_become_public_resources(http):
    requested = SITE + "/feed?token=original"
    effective = SITE + "/redirected?token=rotated"
    blocks, images, text, _ = extract_structured_blocks(
        '<a href=" #note">Note</a><img src="#image">', requested,
    )
    assert text == "Note" and "links" not in blocks[0] and not images

    http.fetcher.redirect(requested, effective)
    http.fetcher.add(effective, f"""<rss><channel><item><link>/article</link>
        <description><![CDATA[<p><a href="#note">Note</a>
        <a href="{requested}#one">Original</a> <a href="{effective}">Redirect</a>
        <a href="/read#more">More</a></p>
        <img src="{requested}"><img src="{effective}#art"><img src="/public.png">]]></description>
        <enclosure type="audio/ogg" url="{requested}"/>
        <enclosure type="video/mp4" url="{effective}#video"/>
        </item></channel></rss>""")
    result = discover_and_preview(requested, http)
    entry, = result.entries
    assert "token=" not in repr(entry)
    assert entry.blocks[0]["text"] == "Note Original Redirect More"
    assert entry.blocks[0]["links"] == [{"url": SITE + "/read", "text": "More"}]
    assert [image["url"] for image in entry.images] == [SITE + "/public.png"]
    assert not entry.media and result.suggested_category == "articles"
    assert http.fetcher.urls == [requested, effective]


def test_self_linking_entries_are_skipped_before_category_inference(http):
    requested = SITE + "/private?token=original"
    effective = SITE + "/current?token=temporary"
    http.fetcher.redirect(requested, effective)
    http.fetcher.add(effective, f"""<rss><channel>
        <item><link>{requested}#one</link><enclosure url="/audio" type="audio/ogg"/></item>
        <item><guid>{effective}#two</guid></item>
        <item><title>Missing URL</title></item>
        <item><link>/article</link></item>
        </channel></rss>""")
    result = discover_and_preview(requested, http)
    assert result.skipped_count == 3
    assert [entry.url for entry in result.entries] == [SITE + "/article"]
    assert result.suggested_category == "articles"
    assert "token=" not in repr(result.entries)
    assert result.resolved_config == {"url": requested} and result.final_url == effective


@pytest.mark.parametrize(("count", "incomplete"), [(500, False), (501, True)])
def test_feed_cap_distinguishes_exactly_full_from_incomplete_observations(http, count, incomplete):
    url = SITE + "/feed"
    items = "".join(f"<item><link>/item/{i}</link></item>" for i in range(count))
    http.fetcher.add(url, f"<rss><channel>{items}</channel></rss>", ETag='"v1"')
    result = ADAPTERS["rss_atom"].fetch({"url": url}, http)
    assert result.incomplete is incomplete
    assert len(result.entries) == 500 and result.entries[-1].url == SITE + "/item/499"
    assert result.skipped_count == 0 and result.etag == '"v1"'


def test_atom_id_cannot_turn_the_signed_poll_url_into_an_article(http):
    url = SITE + "/atom?token=private"
    http.fetcher.add(url, f"""<feed xmlns="http://www.w3.org/2005/Atom">
        <entry><id>{url}#post</id></entry>
        </feed>""")
    result = ADAPTERS["rss_atom"].fetch({"url": url}, http)
    assert not result.entries and result.skipped_count == 1


def test_truncated_xml_declaration_does_not_backtrack_over_whitespace():
    assert feeds._HTML_ROOT.match(b'<?xml \n version="1.0"?><html>')
    truncated = b"<?xml" + b" " * (64 * 1024)
    started = time.thread_time()
    assert not feeds._HTML_ROOT.match(truncated)
    # Even on a slow runner, sniffing a single prefix should take well under a second.
    assert time.thread_time() - started < 1


def test_xml_bounds_namespace_bytes_before_expanding_names():
    uri = "urn:" + "x" * 2044
    assert feeds._xml(f'<root xmlns:p="{uri}"><p:item/></root>')[0].tag == f"{{{uri}}}item"
    for oversized in (uri + "x", "urn:" + "界" * 700):
        with pytest.raises(ValueError, match="The XML document exceeds name limits"):
            feeds._xml(f'<root xmlns:p="{oversized}"/>')


def test_xml_budgets_expanded_attribute_and_element_names_together():
    uri = "urn:" + "x" * 1020
    attrs = " ".join(f'p:a{i}="x"' for i in range(140))
    tags = "".join(f"<p:n{i}/>" for i in range(140))
    with pytest.raises(ValueError, match="The XML document exceeds name limits"):
        feeds._xml(f'<root xmlns:p="{uri}" {attrs}>{tags}</root>')


def test_rss_uses_full_content_for_blocks_and_separates_media_from_identity(http):
    url = SITE + "/feed"
    http.fetcher.add(url, """<rss xmlns:itunes="http://www.itunes.com/dtds/podcast-1.0.dtd"
        xmlns:media="http://search.yahoo.com/mrss/"
        xmlns:content="http://purl.org/rss/1.0/modules/content/">
        <channel><item><title>Episode</title><link>/show/1</link><description>Brief</description>
        <content:encoded><![CDATA[<h3>Introduction</h3><p>Full story.</p>
          <img src="/art" alt="Cover">]]></content:encoded>
        <enclosure url="/1.mp3" type="audio/mpeg"/><itunes:duration>1:02:03</itunes:duration>
        <media:content url="/1.mp4" type="video/mp4" duration="125">
          <media:title>Video version</media:title></media:content>
        <enclosure url="http://10.0.0.1/private" type="audio/mpeg"/>
        </item></channel></rss>""")
    preview = discover_and_preview(url, http)
    entry, = preview.entries
    assert entry.summary == "Brief"
    assert entry.blocks[0] == {"kind": "heading", "text": "Introduction", "level": 3}
    assert entry.images[0]["url"] == SITE + "/art"
    assert entry.url == SITE + "/show/1"
    assert entry.media == (
        {"kind": "audio", "url": SITE + "/1.mp3", "mime_type": "audio/mpeg",
         "duration_seconds": 3723, "title": None},
        {"kind": "video", "url": SITE + "/1.mp4", "mime_type": "video/mp4",
         "duration_seconds": 125, "title": "Video version"},
    )
    assert preview.suggested_category == "media"
    assert http.fetcher.urls == [url]


def test_atom_xhtml_and_relative_enclosure_respect_xml_base(http):
    url = SITE + "/atom"
    http.fetcher.add(url, """<feed xmlns="http://www.w3.org/2005/Atom" xml:base="/articles/">
      <entry><link href="post"/><link rel="enclosure" href="video" type="video/webm"/>
      <content type="xhtml"><div xmlns="http://www.w3.org/1999/xhtml">
      <p>See <a href="ref">source</a>.</p><script>ignore</script><img src="photo" alt="Photo"/>
      </div></content></entry></feed>""")
    entry, = discover_and_preview(url, http).entries
    assert entry.blocks[0]["links"][0]["url"] == SITE + "/articles/ref"
    assert entry.images[0]["url"] == SITE + "/articles/photo"
    assert entry.media[0]["url"] == SITE + "/articles/video"
    assert entry.media[0]["duration_seconds"] is None
    assert "ignore" not in entry.summary


def test_json_feed_content_and_attachments(http):
    url = SITE + "/stream"
    http.fetcher.add(url, json.dumps({"title": "Episodes", "items": [{
        "id": "episode", "url": "/episode", "content_html": "<blockquote>Audio</blockquote>",
        "image": SITE + "/cover.png", "attachments": [
            {"url": SITE + "/audio", "mime_type": "audio/ogg", "duration_in_seconds": 91},
            {"url": "data:video/mp4,123", "mime_type": "video/mp4"},
        ],
    }]}), "text/html")
    entry, = discover_and_preview(url, http).entries
    assert entry.blocks == ({"kind": "quote", "text": "Audio"},)
    assert entry.images[0]["url"] == SITE + "/cover.png"
    assert len(entry.media) == 1 and entry.media[0]["duration_seconds"] == 91
    assert http.fetcher.urls == [url]


def test_json_images_share_the_inline_block_and_image_byte_budget(http):
    url = SITE + "/stream"
    body = "a" * 31_600
    http.fetcher.add(url, json.dumps({"title": "News", "items": [{
        "id": "post", "url": "/post", "content_html": f'<p>{body}</p><img src="/inline">',
        "image": SITE + "/cover.png",
        "attachments": [
            {"url": SITE + "/photo", "mime_type": "image/jpeg", "title": "界" * 200},
        ],
    }]}))
    entry, = discover_and_preview(url, http).entries
    assert entry.blocks[0]["text"] == body
    assert [image["url"] for image in entry.images] == [SITE + "/inline", SITE + "/cover.png"]
    assert entry.extra["truncated"]
    payload = json.dumps([entry.blocks, entry.images], ensure_ascii=False, separators=(",", ":"))
    assert len(payload.encode()) <= 32_000


def test_json_plain_text_keeps_the_body_separate_from_the_short_summary(http):
    url = SITE + "/stream"
    text = "first " * 900 + "last"
    http.fetcher.add(url, json.dumps({"title": "Journal", "items": [
        {"id": "one", "url": "/entry", "content_text": text},
    ]}))
    entry, = discover_and_preview(url, http).entries
    assert entry.summary == text[:4000]
    assert entry.blocks == ({"kind": "paragraph", "text": text},)
    assert entry.reading_minutes == 4


def test_declared_alternate_feed_menu_and_explicit_same_origin_hints(http):
    site = SITE + "/"
    http.fetcher.add(site, """<html><head>
      <link rel="alternate" type="application/rss+xml" href="/actual">
      <link rel="feed" href="/menu.xml" title="Feed menu">
      <link rel="alternate" type="application/atom+xml" href="https://private.example.org/feed">
      </head><nav><a href="/menu.xml">same</a><a href="/feed/">Feed</a>
      <a href="https://foreign.example.org/feed">foreign</a><a href="/post">post</a></nav>
      </html>""", "text/html")
    result = ADAPTERS["rss_atom"].fetch({"url": site}, http, discover=True)
    assert [choice["url"] for choice in result.discovered_feeds] == [
        SITE + "/actual", SITE + "/menu.xml", SITE + "/feed/",
    ]
    assert http.fetcher.urls == [site]


def test_one_explicit_feed_is_followed_and_common_probes_stop_at_first_valid_feed(http):
    url = SITE + "/notes"
    http.fetcher.add(url, '<html><a href="/blog/rss/">Updates</a></html>', "text/html")
    http.fetcher.add(SITE + "/blog/rss/", RSS)
    result = discover_and_preview(url, http)
    assert result.resolved_config == {"url": SITE + "/blog/rss/"}
    assert http.fetcher.urls == [url, SITE + "/blog/rss/"]
    http.fetcher.add(url, PAGE, "text/html")
    http.fetcher.add(SITE + "/atom.xml", RSS, "text/plain")
    http.fetcher.redirect(SITE + "/feed", "https://offsite.example.org/feed")
    result = discover_and_preview(url, http)
    assert result.discovery_method == "common_path"
    assert http.fetcher.urls[2:] == [url, SITE + "/feed", SITE + "/rss.xml", SITE + "/atom.xml"]
    assert http.fetcher.timeouts[2:] == sorted(http.fetcher.timeouts[2:], reverse=True)


@pytest.mark.parametrize(("adapter", "body", "path"), [
    ("rss_atom", RSS.replace(SITE + "/story", "story"), "/issues/story"),
    ("page_links", PAGE, "/p/one"),
])
def test_temporary_redirect_keeps_the_stable_url_and_recovers_on_expiry(adapter, body, path, http):
    requested = SITE + "/latest"
    origin = "https://archive.example.org"
    effective = origin + "/issues/today?token=temporary"
    http.fetcher.redirect(requested, effective)
    http.fetcher.add(effective, body, ETag='"v1"')
    preview = discover_and_preview(requested, http, include_common_paths=False)
    assert preview.adapter == adapter and preview.resolved_config == {"url": requested}
    assert preview.final_url == effective and preview.entries[0].url == origin + path

    http.fetcher.routes[effective] = WebFetchResponse(404, {}, b"")
    http.fetcher.add(requested, body)
    poll = replace(http, final_url=preview.final_url, etag=preview.etag)
    recovered = ADAPTERS[adapter].fetch(preview.resolved_config, poll)
    assert recovered.entries and recovered.resolved_config == {"url": requested}
    assert http.fetcher.urls[-2:] == [effective, requested]
    assert http.fetcher.headers[-2:] == [{"If-None-Match": '"v1"'}, {}]


def test_discovered_feed_retains_selected_candidate_through_redirect(http):
    page, candidate, effective = SITE + "/blog", SITE + "/feed", SITE + "/feed-v2"
    http.fetcher.add(page, '<link rel="alternate" type="application/rss+xml" href="/feed">')
    http.fetcher.redirect(candidate, effective)
    http.fetcher.add(effective, RSS)
    result = discover_and_preview(page, http)
    assert result.resolved_config == {"url": candidate}
    assert result.final_url == effective


@pytest.fixture
def publisher_clock(monkeypatch):
    class Clock:
        now = 10.0

        def monotonic(self):
            return self.now

        def sleep(self, seconds):
            self.now += seconds

    clock = Clock()
    monkeypatch.setattr(feeds, "time", clock)
    monkeypatch.setattr(feeds, "_hosts", {})
    monkeypatch.setattr(feeds, "_next_host_sweep", 0.0)
    return clock


def test_only_requests_in_the_same_preview_share_shorter_spacing(publisher_clock):
    preview = object()
    starts = []
    for token in (preview, preview, object(), None, None):
        with feeds._host_slot("writing.example.org", 60, preview=token):
            starts.append(publisher_clock.now)
    assert starts == pytest.approx([10, 10.4, 13.4, 16.4, 19.4])


def test_host_sweep_respects_spacing_backoff_and_active_requests(publisher_clock):
    with feeds._host_slot("reader.example.org", 60):
        pass
    with pytest.raises(WebCaptureFetchError), feeds._host_slot("busy.example.org", 60):
        raise WebCaptureFetchError(status=429, retry_after="20")
    busy = feeds._hosts["busy.example.org"]
    assert busy.users == 0 and busy.retry_at == publisher_clock.now + 20
    with feeds._host_slot("image.example.org", 60):
        active = feeds._hosts["image.example.org"]
        assert active.users == 1 and "reader.example.org" in feeds._hosts
        publisher_clock.sleep(feeds.HOST_INTERVAL)
        with feeds._host_slot("next.example.org", 60):
            assert "reader.example.org" not in feeds._hosts
            assert feeds._hosts["image.example.org"] is active
            assert feeds._hosts["busy.example.org"] is busy
    assert active.users == 0 and "image.example.org" not in feeds._hosts
    with pytest.raises(WebCaptureFetchError), feeds._host_slot("busy.example.org", 60):
        pytest.fail("Backoff should prevent the request")
    assert busy.users == 0
    publisher_clock.sleep(20)
    with feeds._host_slot("last.example.org", 60):
        assert set(feeds._hosts) == {"last.example.org"}


def test_host_waiter_survives_sweep_and_is_released_on_timeout(publisher_clock):
    host = "waiting.example.org"
    slot = feeds._Host(lock=Mock(), next_start=publisher_clock.now + feeds.HOST_INTERVAL)
    feeds._hosts[host] = slot

    def wait(*, timeout):
        assert slot.users == 1
        publisher_clock.sleep(timeout)
        with feeds._host_slot("other.example.org", 60):
            assert feeds._hosts[host] is slot
        return False

    slot.lock.acquire.side_effect = wait
    with pytest.raises(WebCaptureTimeoutError, match="publisher"), feeds._host_slot(host, 20):
        pytest.fail("A timed-out waiter must not enter the slot")
    slot.lock.release.assert_not_called()
    assert slot.users == 0 and host not in feeds._hosts


def test_web_watch_bounds_slot_wait_and_releases_only_acquired_slots(http, monkeypatch):
    slots = Mock()
    slots.acquire.return_value = False
    monkeypatch.setattr(feeds, "_network_slots", slots)
    search = Mock(available=True)
    client = replace(http, search=search)
    config = {"query": "field journal", "topic": "news"}
    with pytest.raises(WebCaptureTimeoutError, match="Timed out waiting for a feed request slot"):
        ADAPTERS["web_watch"].fetch(config, client)
    slots.acquire.assert_called_once_with(timeout=feeds.TOTAL_TIMEOUT_SECONDS)
    slots.release.assert_not_called()
    search.search.assert_not_called()

    slots.acquire.return_value = True
    search.search.side_effect = ValueError("invalid response")
    with pytest.raises(ValueError, match="malformed response"):
        ADAPTERS["web_watch"].fetch(config, client)
    slots.release.assert_called_once_with()


def test_page_links_reuses_response_honors_validators_and_requires_coherent_rows(http):
    url = SITE + "/notes"
    http.fetcher.add(url, PAGE, "text/html", ETag='"old"')
    preview = discover_and_preview(url, http, include_common_paths=False)
    assert preview.adapter == preview.discovery_method == "page_links"
    assert preview.resolved_config == {"url": url}
    assert preview.warning == "Monitors new links listed on this page only."
    first, second = preview.entries
    assert first.guid == first.url == SITE + "/p/one"
    assert first.title == "First dispatch from the coast"
    assert second.guid == SITE + "/p/two"
    assert http.fetcher.urls == [url]
    http.fetcher.routes[url] = WebFetchResponse(304, {}, b"")
    poll = replace(http, final_url=url, etag=preview.etag)
    assert ADAPTERS["page_links"].fetch(preview.resolved_config, poll).not_modified
    assert http.fetcher.headers[-1] == {"If-None-Match": '"old"'}
    http.fetcher.add(url, '<main><h2><a href="/only">Just one heading</a></h2></main>')
    with pytest.raises(ValueError, match="article links"):
        ADAPTERS["page_links"].fetch({"url": url}, http)


@pytest.mark.parametrize(("encoding", "content_type", "meta", "title"), [
    ("gbk", "text/html; charset=GBK", '<meta charset="utf-8">', "来自海岸的第一篇长篇研究报告"),
    ("gb2312", "text/html", "<meta charset=GB2312>", "来自海岸的第二篇长篇研究报告"),
    ("shift_jis", "text/html", '<meta charset="Shift_JIS">', "海岸から届いた最初の調査報告書"),
    ("cp1252", "text/html", '<meta http-equiv="Content-Type" '
     'content="text/html; charset=windows-1252">', "Le café d’aujourd’hui"),
    ("utf-8", "text/html", "", "Résumé de l’expédition"),
])
def test_page_discovery_and_refresh_share_charset_decoding(
    encoding, content_type, meta, title, http,
):
    url = SITE + "/archive"
    html = f"""<html><head>{meta}<title>{title}</title></head><body><main>
        <h2><a href="/first">{title}</a></h2>
        <h2><a href="/second">{title} 2</a></h2></main></body></html>"""
    http.fetcher.add(url, html.encode(encoding), content_type)
    preview = discover_and_preview(url, http, include_common_paths=False)
    poll = ADAPTERS["page_links"].fetch(preview.resolved_config, http)
    for result in (preview, poll):
        assert result.adapter == "page_links" and result.title == title
        assert [entry.title for entry in result.entries] == [title, title + " 2"]


def test_json_ld_collections_take_precedence_and_stay_on_origin(http):
    url = SITE + "/archive/"
    schema = {
        "@context": "https://schema.org", "@graph": [
            {"@type": "CollectionPage", "mainEntity": {
                "@type": "ItemList", "itemListElement": [
                    {"@type": "ListItem", "item": {
                        "@type": "BlogPosting", "headline": "A dispatch", "url": "dispatch",
                        "datePublished": "2024-01-02", "description": "A description.",
                    }},
                    {"name": "A report", "url": "/report"},
                    {"@type": "ListItem", "name": "A digest", "item": "/digest"},
                    {"@type": "ListItem", "name": "A review", "item": {"@id": "/review"}},
                    {"name": "External", "url": "https://elsewhere.example.org/article"},
                    {"name": "Secret", "url": "http://localhost/private"},
                ],
            }},
            {"@type": "Blog", "blogPost": [
                {"@type": "NewsArticle", "name": "Third", "url": "/third"},
            ]},
        ],
    }
    ld = '<script type="application/ld+json">' + json.dumps(schema) + "</script>"
    http.fetcher.add(url, PAGE.replace("</head>", ld + "</head>"), "text/html")
    result = discover_and_preview(url, http, include_common_paths=False)
    assert [entry.title for entry in result.entries] == [
        "A dispatch", "A report", "A digest", "A review", "Third",
    ]
    assert result.entries[0].guid == url + "dispatch"
    assert result.entries[0].published_at == datetime(2024, 1, 2)
    assert http.fetcher.urls == [url]


def test_invalid_or_oversized_json_ld_does_not_discard_semantic_links(http):
    url = SITE + "/archive"
    nested = "[" * 80 + "]" * 80
    ld = f'<script type="application/ld+json">{nested}</script>'
    http.fetcher.add(url, PAGE.replace("</head>", ld + "</head>"), "text/html")
    result = ADAPTERS["page_links"].fetch({"url": url}, http)
    assert len(result.entries) == 2


def sitemap(*items):
    return (
        '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9" '
        'xmlns:news="http://www.google.com/schemas/sitemap-news/0.9">'
        + "".join(items) + "</urlset>"
    )


@pytest.mark.parametrize(("pasted", "paths", "expected"), [
    ("/blog/2026/hello", ["/blog/2026/hello", "/blog/2026/next", "/elsewhere"], "/blog/2026"),
    ("/blog/2026/hello.html", ["/blog/2025/one", "/blog/2025/two", "/elsewhere"], "/blog"),
    ("/archive/post", ["/archive/post", "/news"], "/"),
    ("/a/b/c/d/e/f/story", ["/a/b/c/d/e/f/story", "/a/b/c/other", "/news"], "/a/b/c"),
    ("/a/b/c/d/e/f/story", ["/a/b/c/d/e/f/story", "/a/b/other", "/news"], "/"),
])
def test_discovery_walks_up_to_the_nearest_sitemap_scope_without_refetching(
    http, pasted, paths, expected,
):
    page, feed = SITE + pasted, SITE + "/sitemap.xml"
    http.fetcher.add(page, "<html><article>A single story</article></html>")
    http.fetcher.add(feed, sitemap(*(f"<url><loc>{SITE}{path}</loc></url>" for path in paths)))
    result = discover_and_preview(page, http, include_common_paths=False)
    assert result.resolved_config == {"url": feed, "prefix": expected}
    assert result.site_url == SITE + expected
    assert [entry.url for entry in result.entries] == [
        SITE + path for path in paths if path.startswith(expected.rstrip("/") + "/")
    ]
    assert http.fetcher.urls == [page, SITE + "/robots.txt", feed]


def test_discovery_skips_a_sitemap_that_only_repeats_the_pasted_article(http):
    page = SITE + "/journal/only"
    http.fetcher.add(page, "<html><article>One post</article></html>")
    http.fetcher.add(SITE + "/sitemap.xml", sitemap(f"<url><loc>{page}</loc></url>"))
    with pytest.raises(ValueError, match="matching sitemap"):
        discover_and_preview(page, http, include_common_paths=False)


def test_explicit_sitemap_scope_never_expands_on_an_empty_poll(http):
    feed = SITE + "/sitemap.xml"
    http.fetcher.add(feed, sitemap(f"<url><loc>{SITE}/blog/different</loc></url>"))
    with pytest.raises(ValueError, match="No sitemap entries"):
        ADAPTERS["sitemap"].fetch({"url": feed, "prefix": "/blog/pinned"}, http)


def test_robots_and_sitemap_index_choose_scoped_child_and_never_fetch_articles(http):
    url = SITE + "/news/"
    index = SITE + "/index-map.xml"
    child = SITE + "/news/map.xml"
    http.fetcher.add(url, "<html><h1>Collection</h1></html>")
    http.fetcher.add(SITE + "/robots.txt", (
        "Sitemap: https://elsewhere.example.org/map.xml\n" + "Sitemap: " + index
    ))
    http.fetcher.add(index, f"""<sitemapindex>
        <sitemap><loc>{SITE}/other.xml</loc><lastmod>2026-01-30</lastmod></sitemap>
        <sitemap><loc>{child}</loc><lastmod>2025-01-30</lastmod></sitemap>
        </sitemapindex>""")
    http.fetcher.add(child, sitemap(
        f"<url><loc>{SITE}/newsletter/other</loc></url>",
        f"<url><loc>{SITE}/news/%2e%2e/other</loc></url>",
        "<url><loc>https://foreign.example.org/news/ignored</loc></url>",
        f"<url><loc>{SITE}/news/first-post.html</loc><lastmod>2024-01-02</lastmod></url>",
        f"""<url><loc>{SITE}/news/latest</loc><lastmod>2025-03-20</lastmod>
          <news:news><news:title>Latest dispatch</news:title>
          <news:publication_date>2023-05-01</news:publication_date></news:news></url>""",
    ))
    result = discover_and_preview(url, http, include_common_paths=False)
    assert result.adapter == "sitemap"
    assert result.resolved_config == {"url": index, "prefix": "/news"}
    assert result.warning == "Checking 1 of 2 sitemap sections."
    latest, older = result.entries
    assert latest.title == "Latest dispatch" and latest.published_at == datetime(2023, 5, 1)
    assert older.title == "first post" and older.published_at is None
    assert http.fetcher.urls == [url, SITE + "/robots.txt", index, child]
    assert all(call.max_response_bytes == 2 * 1024 * 1024 for call in http.fetcher.calls[1:])


@pytest.mark.parametrize(("last", "warn"), [("2026-02-01", True), ("2026-01-01", False)])
def test_sitemap_warns_only_if_modified_dates_tie_across_the_cutoff(http, last, warn):
    feed = SITE + "/sitemap.xml"
    rows = [
        f"<url><loc>{SITE}/p/{i}</loc><lastmod>2026-02-01</lastmod></url>" for i in range(100)
    ]
    rows.append(f"<url><loc>{SITE}/p/100</loc><lastmod>{last}</lastmod></url>")
    http.fetcher.add(feed, sitemap(*rows))
    result = ADAPTERS["sitemap"].fetch({"url": feed}, http)
    assert len(result.entries) == 100
    assert bool(result.warning) is warn
    if warn:
        assert "100" in result.warning


def test_sitemap_bounds_depth_size_and_entry_count(http):
    adapter = ADAPTERS["sitemap"]
    url = SITE + "/sitemap.xml"
    config = adapter.normalize({"url": url})
    http.fetcher.add(url, sitemap(*(f"<url><loc>{SITE}/p/{i}</loc></url>" for i in range(300))))
    result = adapter.fetch(config, http)
    assert len(result.entries) == 100 and "100" in result.warning
    http.fetcher.add(url, b"x" * (2 * 1024 * 1024 + 1))
    with pytest.raises(WebCaptureTooLargeError):
        adapter.fetch(config, http)
    index = "<sitemapindex><sitemap><loc>{}</loc></sitemap></sitemapindex>"
    http.fetcher.add(url, index.format(SITE + "/child"))
    http.fetcher.add(SITE + "/child", index.format(SITE + "/grandchild"))
    with pytest.raises(ValueError, match="one sitemap index"):
        adapter.fetch(config, http)
    assert SITE + "/grandchild" not in http.fetcher.urls


@pytest.mark.parametrize("route", [
    "", "../private", "rsshub://host/../admin", "/..%2fadmin", "%2e%2e/secret", "a%5cb",
    "a%252fb", "x\\y", "//foreign.example.org/path", "rsshub:////foreign.example.org",
    "user:pass@other.example.org/path", "https://example.org", "http:whatever", "a%40b",
    "channel?key=untrusted", "channel%3Fkey=abc", "channel#other", "bad\npath", "a%0db",
    "x" * 301,
])
def test_rsshub_route_is_only_a_relative_path(route):
    with pytest.raises(ValueError):
        normalize_rsshub_route(route)


def test_rsshub_route_configuration_is_portable_and_never_a_bridge_credential(http):
    uri = "rsshub://channel/42"
    assert normalize_rsshub_route("/channel/42") == "channel/42"
    assert ADAPTERS["rsshub"].normalize({"route": uri}) == {"route": "channel/42"}
    with pytest.raises(ValueError, match="Configure your RSSHub bridge"):
        discover_and_preview(uri, http)
    assert not http.fetcher.calls
    bridge = FeedBridgeConfig(BRIDGE, access_key="key & value")
    http = replace(http, bridge=bridge)
    endpoint = BRIDGE + "/channel/42?format=json"
    http.fetcher.add(endpoint, json.dumps({
        "title": "News", "items": [
            {"id": "one", "title": "First", "url": SITE + "/first"},
            {"id": "two", "url": "http://127.0.0.1:1200/admin"},
            {"id": "three", "url": "/local"},
        ],
    }), "application/json")
    result = discover_and_preview(uri, http)
    assert result.adapter == "rsshub" and result.resolved_config == {"route": "channel/42"}
    assert [entry.url for entry in result.entries] == [SITE + "/first"]
    assert result.skipped_count == 2
    call, = http.fetcher.calls
    assert call.address == "127.0.0.1" and call.port == 1200
    assert parse_qs(urlsplit(call.request_target).query) == {
        "format": ["json"], "key": ["key & value"],
    }
    assert "key & value" not in repr(bridge) + repr(result)
    assert "127.0.0.1" not in repr(result)
    assert not http.fetcher.resolutions


def bridge_client(http, base, key=None):
    return BridgeHttp(FeedBridgeConfig(base, key), policy=http.policy, fetcher=http.fetcher)


@pytest.mark.parametrize("blocked", [
    "127.0.0.1", "::1", "10.2.3.4", "169.254.169.254", "0.0.0.0", "ff02::1",
    "::ffff:127.0.0.1", "64:ff9b::7f00:1", "64:ff9b:1::1", "2001::1", "2002:7f00:1::",
])
def test_bridge_rejects_entire_mixed_dns_answer_before_request(http, monkeypatch, blocked):
    monkeypatch.setattr(http.fetcher, "resolve", lambda host, port: [IP, blocked])
    bridge = bridge_client(http, "https://bridge.example.org")
    with pytest.raises(ValueError, match="public addresses"):
        bridge.get("healthz")
    assert not http.fetcher.calls


@pytest.mark.parametrize("base", [
    "http://[2001:3::1]", "http://[fec0::1]", "https://[fec0::1]",
])
def test_bridge_rejects_nonlocal_http_and_site_local_ipv6_literals(http, base):
    with pytest.raises(ValueError):
        bridge_client(http, base).get("healthz")
    assert not http.fetcher.calls and not http.fetcher.resolutions


@pytest.mark.parametrize("literal", [
    "0.0.0.1", "::7f00:1", "::ffff:0:a9fe:a9fe", "255.255.255.255", "100::1", "169.254.169.254",
])
def test_bridge_requires_local_or_public_literals_even_over_https(http, literal):
    # Exercise the connection guard independently of settings validation.
    with pytest.raises(ValueError):
        bridge_client(http, BRIDGE)._address(literal, 443)
    host = f"[{literal}]" if ":" in literal else literal
    with pytest.raises(ValueError):
        bridge_client(http, f"https://{host}").get("healthz")
    assert not http.fetcher.calls and not http.fetcher.resolutions


def test_https_bridge_accepts_a_public_literal_without_dns(http):
    base = f"https://{IP}"
    http.fetcher.add(base + "/healthz", "ok")
    bridge_client(http, base).get("healthz")
    target, = http.fetcher.calls
    assert target.address == IP and not http.fetcher.resolutions


@pytest.mark.parametrize("answers", [[IP, "fec0::1"], ["fec0::1", IP]])
def test_site_local_dns_answers_block_bridge_and_redirected_images(http, monkeypatch, answers):
    host = "bridge.example.org"
    base = "https://" + host
    monkeypatch.setattr(
        http.fetcher, "resolve", lambda name, port: answers if name == host else [IP],
    )
    with pytest.raises(ValueError, match="public addresses"):
        bridge_client(http, base).get("healthz")
    url = SITE + "/image"
    http.fetcher.redirect(url, base + "/image")
    with pytest.raises(WebCaptureValidationError):
        fetch_public_image(url, http)
    assert http.fetcher.urls == [url]


@pytest.mark.parametrize("literal", ["::ffff:7f00:1", "64:ff9b::7f00:1", "2002:7f00:1::"])
def test_transition_literals_cannot_use_the_local_bridge_exception(http, literal):
    with pytest.raises(ValueError):
        bridge_client(http, f"https://[{literal}]").get("healthz")
    assert not http.fetcher.calls


@pytest.mark.parametrize(("host", "address"), [
    ("localhost", "127.0.0.1"), ("[::1]", "::1"), ("192.168.2.3", "192.168.2.3"),
    ("[fd00::1]", "fd00::1"), ("100.64.0.1", "100.64.0.1"),
])
def test_local_bridge_exceptions_require_explicit_destinations(http, host, address):
    base = f"http://{host}:1200"
    http.fetcher.add(base + "/healthz", "ok")
    bridge_client(http, base).get("healthz")
    assert http.fetcher.calls[0].address == address
    assert not http.fetcher.resolutions


@pytest.mark.parametrize("location", [
    "/admin", "/rsshub2/items", "../rsshub/items", "/rsshub/../admin", "/rsshub/a/../items",
    "/rsshub/%2e%2e/admin", "/rsshub/%252e%252e/admin", "/rsshub/%2fadmin",
    "/rsshub/a%5c..%5cadmin", "/rsshub/..;session=x/admin",
])
def test_bridge_redirect_cannot_escape_mount_or_hide_traversal(http, location):
    base = BRIDGE + "/rsshub"
    http.fetcher.redirect(base + "/healthz", location)
    with pytest.raises(ValueError):
        bridge_client(http, base, "private-key").get("healthz")
    assert http.fetcher.urls == [base + "/healthz"]


def test_bridge_rebuilds_keyed_redirects_without_showing_any_key(http):
    base = BRIDGE + "/rsshub"
    secret = "sensitive+value /&"
    encoded = quote_plus(secret)
    http.fetcher.redirect(
        base + "/healthz", f"/rsshub?key={encoded}&page=1&%6bey=wrong&echo={encoded}",
    )
    http.fetcher.redirect(base + "?page=1", "/rsshub/canonical/?format=json&KEY=stale")
    http.fetcher.add(base + "/canonical/?format=json", "ok")
    response = bridge_client(http, base + "/", secret).get("healthz")
    assert response.body == b"ok"
    assert http.fetcher.urls == [
        base + "/healthz", base + "?page=1", base + "/canonical/?format=json",
    ]
    for target in http.fetcher.calls:
        assert parse_qs(urlsplit(target.request_target).query)["key"] == [secret]
        assert encoded not in target.url and "key=" not in target.url.casefold()


def test_reflecting_bridge_cannot_publish_credentials_in_identity_or_content(http):
    base = "https://bridge.example.org/rsshub"
    secret = "private+token /&"
    http = replace(http, bridge=FeedBridgeConfig(base, secret))
    echo = base + "/posts?key=" + quote_plus(secret)
    encoded = quote(secret, safe="")
    nested = SITE + "/view?next=" + quote(echo, safe="")
    http.fetcher.add(base + "/posts?format=json", json.dumps({
        "title": "Public news", "home_page_url": echo, "items": [
            {"id": "bad", "url": echo},
            {"id": "nested", "url": nested},
            {"id": "text", "url": SITE + "/leak", "title": secret},
            {
                "id": echo, "url": SITE + "/safe", "title": "Clean story",
                "image": SITE + "/" + encoded,
                "attachments": [
                    {"url": echo, "mime_type": "audio/ogg"},
                    {"url": SITE + "/episode", "mime_type": "audio/ogg"},
                ],
                "content_html": (
                    f'<p><a href="{nested}">Reflected</a> <a href="/safe">OK</a></p>'
                    f'<img src="{echo}"><img src="/safe.png">'
                ),
            },
        ],
    }))
    result = discover_and_preview("rsshub://posts", http)
    assert result.site_url is result.final_url is None
    assert result.skipped_count == 3
    entry, = result.entries
    assert entry.guid == entry.url == SITE + "/safe"
    assert [item["url"] for item in entry.media] == [SITE + "/episode"]
    assert [item["url"] for item in entry.images] == [SITE + "/safe.png"]
    assert entry.blocks[0]["links"] == [{"text": "OK", "url": SITE + "/safe"}]
    for leaked in (secret, encoded, quote_plus(secret), nested, "key="):
        assert leaked not in repr(result)


@pytest.mark.parametrize("echo", ["demo-key-12345", "demo%2Dkey%2D12345", "demo&#45;key-12345"])
def test_bridge_checks_full_json_fields_before_clipping(http, echo):
    http = replace(http, bridge=FeedBridgeConfig(BRIDGE, "demo-key-12345"))
    http.fetcher.add(BRIDGE + "/posts?format=json", json.dumps({
        "title": "x" * 149 + echo,
        "items": [
            {"id": "bad", "url": SITE + "/bad", "title": "x" * 489 + echo},
            {"id": "summary", "url": SITE + "/summary", "summary": "x" * 3990 + echo},
            {
                "id": "x" * 489 + echo, "url": SITE + "/body", "title": "Clean",
                "content_html": f'<p>{"x" * 31950}{echo}</p>',
                "attachments": [
                    {"url": SITE + "/track", "mime_type": "audio/ogg", "title": "x" * 489 + echo},
                ],
            },
        ],
    }))
    result = discover_and_preview("rsshub://posts", http)
    assert "demo" not in repr(result)
    assert result.title == "posts" and result.skipped_count == 1
    summary, body = result.entries
    assert not summary.summary and not summary.blocks
    assert body.guid == body.url == SITE + "/body"
    assert body.title == "Clean" and not body.blocks and not body.media


def test_bridge_drops_reflected_author_and_attachment_labels_before_clipping(http):
    http = replace(http, bridge=FeedBridgeConfig(BRIDGE, "demo-key-12345"))
    echo = "demo-<b>key</b>-12345"
    http.fetcher.add(BRIDGE + "/posts?format=json", json.dumps({
        "title": "News", "items": [{
            "id": "post", "url": SITE + "/post",
            "authors": [
                {"name": "x" * 227 + echo}, {"name": "demo-key-12345"},
                {"name": "Public <b>Author</b>"},
            ],
            "attachments": [
                {"url": "/audio", "mime_type": "audio/ogg", "title": "x" * 487 + echo},
                {"url": "/cover", "mime_type": "image/png", "title": "x" * 487 + echo},
            ],
        }],
    }))
    entry, = discover_and_preview("rsshub://posts", http).entries
    assert entry.authors == ("Public Author",)
    assert entry.media[0]["url"] == SITE + "/audio" and entry.media[0]["title"] is None
    assert entry.images[0]["url"] == SITE + "/cover" and entry.images[0]["alt"] == ""
    assert "demo-" not in repr(entry)


def test_bridge_checks_metadata_joined_across_xml_nodes(http):
    http = replace(http, bridge=FeedBridgeConfig(BRIDGE, "demo-key-12345"))
    echo = "demo-<b>key</b>-12345"
    http.fetcher.add(BRIDGE + "/posts?format=json", f"""
        <rss xmlns:media="http://search.yahoo.com/mrss/"><channel><item>
        <link>{SITE}/post</link><author>{"x" * 227}{echo}</author><author>Public Author</author>
        <media:content url="{SITE}/audio" type="audio/ogg">
            <media:title>{"x" * 487}{echo}</media:title>
        </media:content></item></channel></rss>""")
    entry, = discover_and_preview("rsshub://posts", http).entries
    assert entry.authors == ("Public Author",)
    assert entry.media[0]["title"] is None and "demo-" not in repr(entry)


@pytest.mark.parametrize("echo", ["demo&#45;key-12345", "demo-<b>key</b>-12345"])
def test_bridge_checks_full_xml_values_before_clipping(http, echo):
    http = replace(http, bridge=FeedBridgeConfig(BRIDGE, "demo-key-12345"))
    http.fetcher.add(BRIDGE + "/posts?format=json", f"""<rss><channel>
        <title>{"x" * 149}demo-key-12345</title><item><link>{SITE}/post</link>
        <title>{"x" * 489}{echo}</title>
        <description>{"x" * 3990}{echo}</description>
        <guid>demo-key-12345</guid>
        </item></channel></rss>""")
    result = discover_and_preview("rsshub://posts", http)
    assert "demo" not in repr(result)
    entry, = result.entries
    assert entry.title == entry.guid == entry.url == SITE + "/post"
    assert not entry.summary and not entry.blocks


def test_bridge_discards_a_reflected_pdf_but_keeps_the_public_atom_entry(http):
    base = "https://bridge.example.org"
    secret = "private-token"
    http = replace(http, bridge=FeedBridgeConfig(base, secret))
    http.fetcher.add(base + "/papers?format=json", f"""
        <feed xmlns="http://www.w3.org/2005/Atom">
          <link href="{base}/?key={secret}"/>
          <entry><id>{secret}</id><link href="{SITE}/public"/>
            <link href="{base}/pdf?key={secret}" type="application/pdf"/>
          </entry>
        </feed>""")
    result = discover_and_preview("rsshub://papers", http)
    entry, = result.entries
    assert entry.url == entry.guid == SITE + "/public" and entry.pdf_url is None
    assert result.site_url is None and secret not in repr(result)


def test_bridge_pins_origin_and_dns_across_at_most_two_redirects(http):
    base = "https://bridge.example.org:8443"
    http = replace(http, bridge=FeedBridgeConfig(base))
    http.fetcher.redirect(base + "/test?format=json", "/next")
    http.fetcher.redirect(base + "/next", "/final")
    http.fetcher.add(base + "/final", RSS)
    result = ADAPTERS["rsshub"].fetch({"route": "test"}, http)
    assert result.entries[0].url == SITE + "/story"
    assert http.fetcher.resolutions == [("bridge.example.org", 8443)]
    assert all(target.address == IP for target in http.fetcher.calls)
    http.fetcher.redirect(base + "/final", "/too-far")
    with pytest.raises(ValueError, match="redirect"):
        ADAPTERS["rsshub"].fetch({"route": "test"}, http)
    assert base + "/too-far" not in http.fetcher.urls


def test_bridge_decodes_rss_shaped_json_and_caps_response_bytes(http):
    endpoint = BRIDGE + "/posts?format=json"
    http = replace(http, bridge=FeedBridgeConfig(BRIDGE))
    http.fetcher.add(endpoint, json.dumps({"title": "Posts", "item": [
        {"title": "First", "link": SITE + "/story", "description": "<p>Body</p>"},
    ]}))
    entry, = discover_and_preview("rsshub://posts", http).entries
    assert entry.guid == entry.url == SITE + "/story"
    assert entry.blocks == ({"kind": "paragraph", "text": "Body"},)
    http.fetcher.add(endpoint, b"x" * (2 * 1024 * 1024 + 1))
    with pytest.raises(ValueError, match="2 MiB"):
        discover_and_preview("rsshub://posts", http)
    assert http.fetcher.calls[-1].max_wire_bytes == 2 * 1024 * 1024


@pytest.mark.parametrize("location", [
    "https://other.example.org/feed", "http://127.0.0.1:9999/feed",
    "//10.0.0.2:1200/feed", "http://user:secret@127.0.0.1:1200/secret",
])
def test_bridge_rejects_different_origins_before_second_request(location, http):
    bridge = FeedBridgeConfig(BRIDGE, access_key="sensitive-key")
    http.fetcher.redirect(BRIDGE + "/healthz", location)
    with pytest.raises(ValueError, match="origin") as failure:
        BridgeHttp(bridge, fetcher=http.fetcher).get("healthz")
    assert "sensitive-key" not in str(failure.value)
    assert http.fetcher.urls == [BRIDGE + "/healthz"]


def test_bridge_rejects_public_cleartext_and_hides_exception_details(http, monkeypatch):
    with pytest.raises(ValueError):
        BridgeHttp(FeedBridgeConfig("http://bridge.example.org"), fetcher=http.fetcher)

    def fail(target, **kwargs):
        raise RuntimeError(target.request_target)

    monkeypatch.setattr(http.fetcher, "fetch", fail)
    bridge = BridgeHttp(FeedBridgeConfig(BRIDGE, "very-private"), fetcher=http.fetcher)
    with pytest.raises(WebCaptureFetchError) as error:
        bridge.get("healthz")
    assert "very-private" not in str(error.value)


@pytest.mark.parametrize("error", [WebCaptureTimeoutError, WebCaptureTooLargeError])
def test_bridge_preserves_transport_timeout_and_size_errors(http, monkeypatch, error):
    failure = error("Request limit reached.")
    monkeypatch.setattr(http.fetcher, "fetch", Mock(side_effect=failure))
    with pytest.raises(error) as raised:
        bridge_client(http, BRIDGE).get("healthz")
    assert raised.value is failure


def test_radar_requires_two_opt_ins_and_only_matches_literal_routes(http):
    page = SITE + "/posts/42"
    rules = BRIDGE + "/api/radar/rules"
    http.fetcher.add(page, PAGE, "text/html")
    http.fetcher.add(rules, json.dumps({"example.org": {"writing": [
        {"title": "Posts", "source": ["/posts/:id"], "target": "/journal/:id"},
        {"source": "/posts/:id", "target": "(params) => '/very/unsafe'"},
        {"source": "/posts/:id", "target": "/dom/:id", "selector": "body"},
        {"source": "/posts/.*", "target": "/regex"},
        {"source": "/posts/:id", "target": "/extra/:other"},
        {"source": "posts/:id", "target": "/unanchored"},
        {"source": "/posts/:id", "target": "/outside/:id?key=bad&format=html"},
        {"source": "/posts/:id", "target": "/optional/:id?"},
        {"source": "/posts/:id", "target": "/../escape?x=bad"},
        {"source": "/posts/:id", "target": "/script/:id", "js": "function(){}"},
    ]}}))
    disabled = replace(http, bridge=FeedBridgeConfig(BRIDGE))
    enabled = replace(http, bridge=FeedBridgeConfig(BRIDGE, radar_enabled=True))
    discover_and_preview(page, disabled, include_common_paths=False, allow_bridge_radar=True)
    discover_and_preview(page, enabled, include_common_paths=False)
    assert rules not in http.fetcher.urls
    for _ in range(2):
        result = discover_and_preview(
            page, enabled, include_common_paths=False, allow_bridge_radar=True,
        )
        local, radar, with_query, optional = result.discovered_feeds
        assert local["adapter"] == "page_links"
        assert radar["url"] == "rsshub://journal/42"
        assert radar["adapter"] == "rsshub" and radar["method"] == "rsshub_radar"
        assert radar["bridge_origin"] == BRIDGE
        assert radar["note"] == "Via 127.0.0.1:1200"
        assert with_query["url"] == "rsshub://outside/42"
        assert optional["url"] == "rsshub://optional/42"
        assert "key=bad" not in repr(result)
    assert http.fetcher.urls.count(rules) == 1
    assert not any("/journal/" in url for url in http.fetcher.urls)


def test_radar_filters_decoded_titles_before_caching_and_checks_bound_routes(http):
    base = BRIDGE + "/mount"
    http = replace(http, bridge=FeedBridgeConfig(base + "/", "demo-key", True))
    page = SITE + "/posts/demo-key"
    http.fetcher.add(page, PAGE)
    http.fetcher.add(base + "/api/radar/rules", json.dumps({"writing.example.org": [
        {"title": "demo&#45;key", "source": "/posts/:id", "target": "/entity"},
        {"title": "<b>demo</b>-key", "source": "/posts/:id", "target": "/markup"},
        {"title": "x" * 155 + "demo-key", "source": "/posts/:id", "target": "/clipped"},
        {"title": "Bound", "source": "/posts/:id", "target": "/post/:id"},
        {"title": "News &amp; notes", "source": "/posts/:id", "target": "/journal"},
    ]}))
    result = discover_and_preview(page, http, include_common_paths=False, allow_bridge_radar=True)
    radar, = (link for link in result.discovered_feeds if link["adapter"] == "rsshub")
    assert radar["url"] == "rsshub://journal" and radar["title"] == "News & notes"
    assert radar["bridge_origin"] == base
    assert "demo-key" not in repr(radar)
    cached = repr(feeds._radar_cache)
    for reflected in ("demo-key", "demo&#45;key", "entity", "markup", "clipped"):
        assert reflected not in cached


def test_radar_parses_each_target_once_and_enforces_deadline_on_cache_hits(http, monkeypatch):
    http = replace(http, bridge=FeedBridgeConfig(BRIDGE, radar_enabled=True))
    page = SITE + "/posts/42"
    sources = [f"/other{i}/:id" for i in range(100)] + ["/posts/:id"]
    target = "/journal/:id?" + "x" * 10_000
    http.fetcher.add(BRIDGE + "/api/radar/rules", json.dumps([{
        "host": "writing.example.org", "source": sources, "target": target,
    }]))
    original = feeds._radar_segments
    targets = []

    def record(value, *, target=False):
        if target:
            targets.append(value)
        return original(value, target=target)

    monkeypatch.setattr(feeds, "_radar_segments", record)
    for _ in range(2):
        candidate, = feeds._radar_candidates(page, http, time.monotonic() + 10)
        assert candidate["url"] == "rsshub://journal/42"
    assert targets == [target]
    with pytest.raises(WebCaptureTimeoutError):
        feeds._radar_candidates(page, http, 0)


def test_radar_normalizes_domain_names_and_never_matches_a_bare_tld(http):
    page = SITE + "/posts/42"
    http.fetcher.add(page, PAGE)
    http.fetcher.add(BRIDGE + "/api/radar/rules", json.dumps({
        "org": {".": [{"source": "/posts/:id", "target": "/all/:id"}]},
        "ORG.": {".": [{"source": "/posts/:id", "target": "/dotted/:id"}]},
        "EXAMPLE.ORG.": {".": [{"source": "/posts/:id", "target": "/journal/:id"}]},
    }))
    http = replace(http, bridge=FeedBridgeConfig(BRIDGE, radar_enabled=True))
    result = discover_and_preview(page, http, include_common_paths=False, allow_bridge_radar=True)
    assert [c["url"] for c in result.discovered_feeds] == [page, "rsshub://journal/42"]
    (_, rules), = feeds._radar_cache.values()
    assert set(rules) == {("example.org", True)}
    # Even an already cached single-label suffix must not participate in matching.
    assert not list(feeds._host_rules({("org", True): ["ignored"]}, "writing.example.org"))


def test_domain_wide_radar_rules_join_specific_rules_once(http):
    page = SITE + "/posts/42"
    http.fetcher.add(page, PAGE)
    http.fetcher.add(BRIDGE + "/api/radar/rules", json.dumps({"example.org": {
        "writing": [{"source": "/posts/:id", "target": "/local/:id"}],
        ".": [{"source": "/posts/:id", "target": "/all/:id"}],
        "other": [{"source": "/posts/:id", "target": "/other/:id"}],
    }}))
    http = replace(http, bridge=FeedBridgeConfig(BRIDGE, radar_enabled=True))
    result = discover_and_preview(page, http, include_common_paths=False, allow_bridge_radar=True)
    assert [c["url"] for c in result.discovered_feeds] == [
        page, "rsshub://local/42", "rsshub://all/42",
    ]


def test_radar_cache_separates_workspace_mount_and_credential_and_can_be_cleared(http):
    page = SITE + "/posts"
    http.fetcher.add(page, PAGE)
    base = BRIDGE + "/one"
    other = BRIDGE + "/two"
    first = "private-one"

    def preview(workspace, url, key, route):
        endpoint = url.rstrip("/") + "/api/radar/rules"
        http.fetcher.add(endpoint, json.dumps({"example.org": {".": [
            {"source": "/posts", "target": "/" + route},
        ]}}))
        client = replace(http, workspace_key=workspace, bridge=FeedBridgeConfig(url, key, True))
        result = discover_and_preview(
            page, client, include_common_paths=False, allow_bridge_radar=True,
        )
        return result.discovered_feeds[-1]["url"]

    assert preview("a", base, first, "original") == "rsshub://original"
    assert preview("a", base + "/", first, "same") == "rsshub://original"
    assert preview("b", base, first, "second") == "rsshub://second"
    assert preview("a", base, "private-two", "rotated") == "rsshub://rotated"
    assert preview("a", other, None, "mounted") == "rsshub://mounted"
    assert ("a", base, sha256(first.encode()).hexdigest()) in feeds._radar_cache
    assert ("a", other, "") in feeds._radar_cache
    assert first not in repr(feeds._radar_cache)
    clear_radar_cache(base + "/")
    assert preview("a", base, first, "new") == "rsshub://new"
    assert preview("a", other, None, "later") == "rsshub://mounted"
    clear_radar_cache()
    assert not feeds._radar_cache


def test_bridge_probe_cannot_reuse_credentials_after_disconnect(http):
    client = bridge_client(http, BRIDGE, "private-key")
    http.fetcher.add(BRIDGE + "/healthz", "ok")
    client.get("healthz")
    clear_radar_cache()
    with pytest.raises(WebCaptureConflictError):
        client.get("api/radar/rules")
    assert http.fetcher.urls == [BRIDGE + "/healthz"]


def test_bridge_change_during_page_get_prevents_even_a_radar_lookup(http, monkeypatch):
    page = SITE + "/posts"
    bridge = "https://bridge.example.org"
    http = replace(http, bridge=FeedBridgeConfig(bridge, "private-key", True))
    http.fetcher.add(page, PAGE)
    original = http.fetcher.fetch
    revision = feeds.get_bridge_revision()

    def disconnect_during_page_get(target, **kwargs):
        response = original(target, **kwargs)
        if target.url == page:
            feeds.bump_bridge_revision()
        return response

    monkeypatch.setattr(http.fetcher, "fetch", disconnect_during_page_get)
    result = discover_and_preview(page, http, include_common_paths=False, allow_bridge_radar=True)
    assert feeds.get_bridge_revision() == revision + 1
    assert result.adapter == "page_links" and result.entries and not result.discovered_feeds
    assert http.fetcher.urls == [page]
    assert ("bridge.example.org", 443) not in http.fetcher.resolutions
    assert not feeds._radar_cache


@pytest.mark.parametrize("on_redirect", [False, True])
def test_radar_rechecks_revision_after_each_bridge_slot_wait(http, monkeypatch, on_redirect):
    page = SITE + "/posts"
    endpoint = BRIDGE + "/api/radar/rules"
    bridge_host = urlsplit(BRIDGE).hostname
    http = replace(http, bridge=FeedBridgeConfig(BRIDGE, "private-key", True))
    http.fetcher.add(page, PAGE)
    http.fetcher.redirect(endpoint, "/new-rules")
    original = feeds._host_slot
    revision = feeds.get_bridge_revision()

    @contextmanager
    def disconnect_at_slot(host, deadline, **kwargs):
        with original(host, deadline, **kwargs):
            if host == bridge_host and (not on_redirect or endpoint in http.fetcher.urls):
                clear_radar_cache()
            yield

    monkeypatch.setattr(feeds, "_host_slot", disconnect_at_slot)
    result = discover_and_preview(page, http, include_common_paths=False, allow_bridge_radar=True)
    assert feeds.get_bridge_revision() > revision
    assert http.fetcher.urls == ([page, endpoint] if on_redirect else [page])
    assert result.adapter == "page_links" and not result.discovered_feeds
    assert not feeds._radar_cache


def test_revision_change_during_rule_validation_prevents_cache_write(http, monkeypatch):
    page = SITE + "/posts"
    http = replace(http, bridge=FeedBridgeConfig(BRIDGE, "private-key", True))
    http.fetcher.add(page, PAGE)
    http.fetcher.add(BRIDGE + "/api/radar/rules", json.dumps({"writing.example.org": [
        {"source": "/posts", "target": "/stale"},
    ]}))
    original = feeds._validated_radar_rules

    def disconnect_after_validation(*args):
        rules = original(*args)
        feeds.bump_bridge_revision()
        return rules

    monkeypatch.setattr(feeds, "_validated_radar_rules", disconnect_after_validation)
    result = discover_and_preview(page, http, include_common_paths=False, allow_bridge_radar=True)
    assert not feeds._radar_cache and not result.discovered_feeds


def test_cache_clear_during_radar_fetch_prevents_stale_repopulation(http, monkeypatch):
    page = SITE + "/posts"
    endpoint = BRIDGE + "/api/radar/rules"
    http.fetcher.add(page, PAGE)
    http.fetcher.add(endpoint, json.dumps({"writing.example.org": [
        {"source": "/posts", "target": "/stale"},
    ]}))
    original = http.fetcher.fetch

    def invalidate_before_return(target, **kwargs):
        response = original(target, **kwargs)
        if target.url == endpoint:
            clear_radar_cache()
        return response

    monkeypatch.setattr(http.fetcher, "fetch", invalidate_before_return)
    http = replace(http, bridge=FeedBridgeConfig(BRIDGE, radar_enabled=True))
    result = discover_and_preview(page, http, include_common_paths=False, allow_bridge_radar=True)
    assert endpoint in http.fetcher.urls
    assert not feeds._radar_cache and not result.discovered_feeds


def test_radar_never_contacts_the_bridge_when_native_feed_exists(http):
    http = replace(http, bridge=FeedBridgeConfig(BRIDGE, radar_enabled=True))
    http.fetcher.add(SITE + "/feed", RSS)
    assert discover_and_preview(SITE + "/feed", http, allow_bridge_radar=True).entries
    assert http.fetcher.urls == [SITE + "/feed"]


def test_radar_choices_preserve_the_scoped_sitemap_configuration(http):
    page = SITE + "/posts"
    http = replace(http, bridge=FeedBridgeConfig(BRIDGE, radar_enabled=True))
    http.fetcher.add(page, "<html><main>No links here</main></html>")
    http.fetcher.add(SITE + "/sitemap.xml", sitemap(
        f"<url><loc>{SITE}/posts/scoped</loc></url>", f"<url><loc>{SITE}/elsewhere</loc></url>",
    ))
    http.fetcher.add(BRIDGE + "/api/radar/rules", json.dumps([
        {"host": "writing.example.org", "source": "/posts", "target": "/journal/posts"},
    ]))
    result = discover_and_preview(page, http, include_common_paths=False, allow_bridge_radar=True)
    assert [choice["adapter"] for choice in result.discovered_feeds] == ["sitemap", "rsshub"]
    assert result.resolved_config == {"url": SITE + "/sitemap.xml", "prefix": "/posts"}
    assert [entry.url for entry in result.entries] == [SITE + "/posts/scoped"]


@pytest.mark.parametrize(("data", "mime"), [
    (b"\x89PNG\r\n\x1a\npayload", "image/png"), (b"\xff\xd8\xff\xe0payload", "image/jpeg"),
    (b"GIF87apayload", "image/gif"), (b"GIF89apayload", "image/gif"),
    (b"RIFF\x0c\x00\x00\x00WEBPVP8 payload", "image/webp"),
])
def test_opted_in_public_image_uses_raster_signature_and_pinned_fetch(http, data, mime):
    url = SITE + "/illustration"
    http.fetcher.add(url, data, "text/html")
    assert fetch_public_image(url, http) == (data, mime)
    target, = http.fetcher.calls
    assert target.address == IP
    assert target.max_wire_bytes == target.max_response_bytes == 4 * 1024 * 1024


@pytest.mark.parametrize("data", [
    b"<svg onload='bad()'/>", b"<html>bad</html>", b"<?xml version='1.0'?><svg/>",
    b"alert('bad')", b"RIFF1234WAVE", b"GIF", b"\x89PNG",
])
def test_public_image_rejects_active_or_unrecognized_bytes_despite_content_type(http, data):
    url = SITE + "/cover.png"
    http.fetcher.add(url, data, "image/png")
    with pytest.raises(ValueError, match="image"):
        fetch_public_image(url, http)


def test_public_image_checks_private_redirects_and_wire_size_before_return(http):
    url = SITE + "/cover"
    http.fetcher.redirect(url, "https://private.example.org/cover")
    with pytest.raises(WebCaptureValidationError):
        fetch_public_image(url, http)
    assert http.fetcher.urls == [url]
    http.fetcher.add(url, b"GIF89a", "image/gif", **{"Content-Length": str(4 * 1024 * 1024 + 1)})
    with pytest.raises(WebCaptureTooLargeError):
        fetch_public_image(url, http)


def test_fetch_results_have_no_retry_state():
    assert "retry_after_seconds" not in {field.name for field in fields(feeds.FetchResult)}


@pytest.mark.parametrize("status", [429, 503])
def test_rate_limit_surfaces_publisher_backoff_and_holds_host_slot(status, http):
    url = SITE + "/feed"
    http.fetcher.routes[url] = WebFetchResponse(status, {"Retry-After": "120"}, b"")
    with pytest.raises(FeedRateLimitError) as failure:
        discover_and_preview(url, http)
    assert failure.value.retry_after_seconds == 120
    with pytest.raises(FeedRateLimitError):
        ADAPTERS["rss_atom"].fetch({"url": url}, http)
    assert http.fetcher.urls == [url]


def test_rate_limit_uses_http_dates_for_the_bridge(http, monkeypatch):
    now = datetime(2026, 3, 4, tzinfo=UTC)
    monkeypatch.setattr(feeds.time, "time", now.timestamp)
    date = format_datetime(now + timedelta(minutes=4), usegmt=True)
    http.fetcher.routes[BRIDGE + "/healthz"] = WebFetchResponse(503, {"Retry-After": date}, b"")
    with pytest.raises(FeedRateLimitError) as failure:
        BridgeHttp(FeedBridgeConfig(BRIDGE), fetcher=http.fetcher).get("healthz")
    assert failure.value.retry_after_seconds == 240
