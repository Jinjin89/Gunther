"""Tests for Feeds v4 backend adapters, OPML folders, view_mode preference, and catalog."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit
from xml.etree import ElementTree as ET

import pytest

from gunther import feed_adapters as feeds
from gunther import web_capture
from gunther.feed_adapters import (
    ADAPTERS,
    BridgeHttp,
    FeedBridgeConfig,
    FeedHttp,
    infer_category,
    is_interstitial_url,
    reader_capability_for,
)
from gunther.feed_pack import export_opml, parse_opml
from gunther.service_settings import ServiceSettingsError, ServiceSettingsStore
from gunther.web_capture import PinnedHttpFetcher, PublicWebUrlPolicy, WebFetchResponse


class Transport:
    def __init__(self) -> None:
        self.targets = []
        self.responses = []
        self.resolutions = []

    def resolve(self, host: str, port: int) -> list[str]:
        self.resolutions.append((host, port))
        return ["93.184.216.34"]

    def fetch(self, target, **kwargs) -> WebFetchResponse:
        self.targets.append(target)
        return self.responses.pop(0)

    def respond(self, data, *, content_type: str = "application/json") -> None:
        if isinstance(data, dict | list):
            data = json.dumps(data)
        if isinstance(data, str):
            data = data.encode()
        self.responses.append(WebFetchResponse(200, {"Content-Type": content_type}, data))


@pytest.fixture
def http(monkeypatch: pytest.MonkeyPatch) -> FeedHttp:
    monkeypatch.setattr(feeds, "HOST_INTERVAL", 0)
    monkeypatch.setattr(feeds, "_hosts", {})
    monkeypatch.setattr(web_capture.urllib.request, "getproxies", lambda: {})
    transport = Transport()
    return FeedHttp(PublicWebUrlPolicy(transport), transport)


def test_view_mode_preference_persists_validates_and_falls_back(tmp_path: Path) -> None:
    path = tmp_path / "settings.json"
    store = ServiceSettingsStore(path)
    assert store.feeds_preferences() == {
        "reading_language": None,
        "display_mode": "original",
        "view_mode": "magazine",
    }

    saved = store.save_feeds_preferences(reading_language="zh", view_mode="split")
    assert saved == {
        "reading_language": "zh",
        "display_mode": "original",
        "view_mode": "split",
    }
    assert ServiceSettingsStore(path).feeds_preferences() == saved

    store.save_feeds_preferences(display_mode="bilingual")
    assert ServiceSettingsStore(path).feeds_preferences() == {
        "reading_language": "zh",
        "display_mode": "bilingual",
        "view_mode": "split",
    }

    for invalid in ("cards", "list", "", True, 42):
        with pytest.raises(ServiceSettingsError) as exc_info:
            store.save_feeds_preferences(view_mode=invalid)  # type: ignore[arg-type]
        assert exc_info.value.field == "view_mode"

    # Corrupt persisted view_mode falls back to magazine without dropping other fields.
    raw = json.loads(path.read_text(encoding="utf-8"))
    raw["feeds"]["view_mode"] = "unknown_layout"
    path.write_text(json.dumps(raw), encoding="utf-8")
    reloaded = ServiceSettingsStore(path).feeds_preferences()
    assert reloaded == {
        "reading_language": "zh",
        "display_mode": "bilingual",
        "view_mode": "magazine",
    }


def test_bridge_http_never_uses_system_proxy(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(web_capture.urllib.request, "proxy_bypass", lambda _host: False)
    monkeypatch.setattr(
        web_capture.urllib.request,
        "getproxies",
        lambda: {"http": "http://127.0.0.1:7890", "https": "http://127.0.0.1:7890"},
    )
    default_bridge = BridgeHttp(FeedBridgeConfig(url="https://bridge.example.org"))
    assert isinstance(default_bridge.fetcher, PinnedHttpFetcher)
    assert default_bridge.fetcher.use_system_proxy is False

    transport = Transport()
    transport.respond('{"title":"Hot","items":[]}')
    bridge = BridgeHttp(
        FeedBridgeConfig(url="http://127.0.0.1:1200"),
        policy=PublicWebUrlPolicy(transport, use_system_proxy=True),
        fetcher=transport,
    )
    bridge.get("weibo/search/hot", feed=True)
    assert len(transport.targets) == 1
    assert transport.targets[0].via_proxy is False


def test_rss_source_publisher_fallback(http: FeedHttp) -> None:
    rss = """<rss version="2.0"><channel><title>News Feed</title><item>
      <title>Headline</title>
      <link>https://news.example.org/story/1</link>
      <source url="https://paper.example.org">Daily Paper</source>
      <description>Summary line</description>
    </item></channel></rss>"""
    http.fetcher.respond(rss, content_type="application/rss+xml")
    result = ADAPTERS["rss_atom"].fetch({"url": "https://news.example.org/rss"}, http)
    assert len(result.entries) == 1
    assert result.entries[0].venue == "Daily Paper"


def test_interstitial_url_and_reader_capability() -> None:
    wrapper = "https://news.google.com/rss/articles/CBMiSkh0dHBz"
    assert is_interstitial_url(wrapper) is True
    assert is_interstitial_url("https://NEWS.GOOGLE.COM./rss/articles/abc") is True
    assert is_interstitial_url("https://example.org/article") is False
    assert is_interstitial_url("") is False

    assert reader_capability_for(wrapper, (), {}) == "none"
    assert reader_capability_for("https://example.org/article", (), {}) == "web"
    assert reader_capability_for(wrapper, ("arxiv:2501.01234",), {}) == "arxiv_html"
    assert reader_capability_for(wrapper, ("pmcid:PMC123456",), {}) == "pmc_jats"


def test_infer_category_for_v4_adapters() -> None:
    assert infer_category("google_news") == "news"
    assert infer_category("trending") == "trending"


def test_google_news_normalize_validation() -> None:
    adapter = ADAPTERS["google_news"]
    assert adapter.normalize({"mode": "topic", "topic": "technology"}) == {
        "mode": "topic", "topic": "TECHNOLOGY", "edition": "en-US",
    }
    assert adapter.normalize({"mode": "search", "query": " AI chips ", "edition": "zh-TW"}) == {
        "mode": "search", "query": "AI chips", "edition": "zh-TW",
    }
    for bad in (
        {"mode": "topic", "topic": "SPORTS"},
        {"mode": "topic", "topic": "BUSINESS", "query": "AAPL"},
        {"mode": "topic", "topic": "BUSINESS", "edition": "fr-FR"},
        {"mode": "topic", "topic": "BUSINESS", "url": "https://news.google.com/rss"},
        {"mode": "search", "query": ""},
        {"mode": "search", "query": "x" * 201},
        {"mode": "search", "query": "AAPL", "topic": "BUSINESS"},
        {"mode": "other"},
        {"mode": []},
        {"mode": 123},
    ):
        with pytest.raises(ValueError):
            adapter.normalize(bad)


def test_google_news_fetch_topic_and_search(http: FeedHttp) -> None:
    rss = """<rss version="2.0"><channel><title>Google News</title><language>zh-CN</language>
      <item>
        <title>Market update - Example Times</title>
        <link>https://news.google.com/rss/articles/CBMi123</link>
        <source url="https://times.example.org">Example Times</source>
        <description>Short blurb</description>
      </item>
    </channel></rss>"""
    adapter = ADAPTERS["google_news"]

    http.fetcher.respond(rss, content_type="application/rss+xml")
    topic_result = adapter.fetch(
        {"mode": "topic", "topic": "business", "edition": "zh-CN"}, http,
    )
    topic_url = urlsplit(http.fetcher.targets[-1].url)
    assert topic_url.path == "/rss/headlines/section/topic/BUSINESS"
    assert parse_qs(topic_url.query) == {"hl": ["zh-CN"], "gl": ["CN"], "ceid": ["CN:zh-Hans"]}
    assert topic_result.adapter == "google_news"
    assert topic_result.suggested_category == "news"
    assert topic_result.title == "Google News · Business"
    assert topic_result.entries[0].venue == "Example Times"

    http.fetcher.respond(rss, content_type="application/rss+xml")
    search_result = adapter.fetch(
        {"mode": "search", "query": "semiconductors", "edition": "en-US"}, http,
    )
    search_url = urlsplit(http.fetcher.targets[-1].url)
    assert search_url.path == "/rss/search"
    assert parse_qs(search_url.query) == {
        "q": ["semiconductors"], "hl": ["en-US"], "gl": ["US"], "ceid": ["US:en"],
    }
    assert search_result.title == "News watch · semiconductors"
    assert search_result.resolved_config == {
        "mode": "search", "query": "semiconductors", "edition": "en-US",
    }


def test_trending_normalize_validation() -> None:
    adapter = ADAPTERS["trending"]
    assert adapter.normalize({"source": "hacker_news"}) == {"source": "hacker_news"}
    assert adapter.normalize({"source": "google_trends"}) == {
        "source": "google_trends", "geo": "US",
    }
    assert adapter.normalize({"source": "google_trends", "geo": "jp"}) == {
        "source": "google_trends", "geo": "JP",
    }
    assert adapter.normalize({"source": "wikimedia_top"}) == {
        "source": "wikimedia_top", "project": "en.wikipedia",
    }
    assert adapter.normalize({"source": "wikimedia_top", "project": "zh.wikipedia"}) == {
        "source": "wikimedia_top", "project": "zh.wikipedia",
    }
    for bad in (
        {"source": "unknown"},
        {"source": "hacker_news", "geo": "US"},
        {"source": "hacker_news", "project": "en.wikipedia"},
        {"source": "google_trends", "geo": "USA"},
        {"source": "google_trends", "project": "en.wikipedia"},
        {"source": "wikimedia_top", "project": "evil.example.com"},
        {"source": "wikimedia_top", "geo": "US"},
        {"source": "lobsters", "url": "https://lobste.rs/hottest.json"},
    ):
        with pytest.raises(ValueError):
            adapter.normalize(bad)


def test_trending_sources_parse_correctly(http: FeedHttp) -> None:
    adapter = ADAPTERS["trending"]

    # 1. Hacker News
    http.fetcher.respond({
        "hits": [
            {
                "objectID": "424242",
                "title": "Show HN: Local notes",
                "url": "https://notes.example.org/post",
                "author": "alice",
                "points": 180,
                "num_comments": 45,
                "created_at_i": 1735430400,
            }
        ]
    })
    hn = adapter.fetch({"source": "hacker_news"}, http)
    assert hn.adapter == "trending" and hn.suggested_category == "trending"
    assert hn.entries[0].guid == "hn:424242"
    assert hn.entries[0].url == "https://notes.example.org/post"
    assert hn.entries[0].extra["_trending"] == {
        "rank": 1,
        "heat_label": "180 pts · 45 comments",
        "heat_value": 180,
        "heat_kind": "points",
        "discussion_url": "https://news.ycombinator.com/item?id=424242",
        "related_links": [],
    }

    # 2. Hugging Face Daily Papers (arXiv and non-arXiv IDs)
    http.fetcher.respond([
        {
            "paper": {
                "id": "2501.01234",
                "title": "Paper A",
                "summary": "Abstract text",
                "upvotes": 99,
                "authors": [{"name": "Bob"}],
            },
            "publishedAt": "2026-12-28T00:00:00.000Z",
        },
        {
            "paper": {
                "id": "custom-id-1",
                "title": "Paper B",
                "summary": "",
                "upvotes": 12,
                "authors": [],
            },
        },
    ])
    hf = adapter.fetch({"source": "hf_papers"}, http)
    assert hf.entries[0].url == "https://arxiv.org/abs/2501.01234"
    assert "arxiv:2501.01234" in hf.entries[0].identifiers
    assert hf.entries[0].extra["_trending"]["heat_kind"] == "upvotes"
    assert hf.entries[0].extra["_trending"]["discussion_url"] == "https://huggingface.co/papers/2501.01234"
    assert hf.entries[1].url == "https://huggingface.co/papers/custom-id-1"
    assert hf.entries[1].identifiers == ()

    # 3. Google Trends (caps related_links at 4 and drops private URLs)
    trends_xml = """<rss version="2.0" xmlns:ht="https://trends.google.com/trending/rss">
      <channel><title>Daily Search Trends</title><item>
        <title>Quantum chip</title>
        <pubDate>Mon, 28 Dec 2026 10:00:00 GMT</pubDate>
        <ht:approx_traffic>200K+</ht:approx_traffic>
        <ht:news_item><ht:news_item_title>Private</ht:news_item_title><ht:news_item_url>http://127.0.0.1/x</ht:news_item_url></ht:news_item>
        <ht:news_item><ht:news_item_title>Story 1</ht:news_item_title><ht:news_item_url>https://n1.example.org/a</ht:news_item_url><ht:news_item_source>N1</ht:news_item_source></ht:news_item>
        <ht:news_item><ht:news_item_title>Story 2</ht:news_item_title><ht:news_item_url>https://n2.example.org/b</ht:news_item_url></ht:news_item>
        <ht:news_item><ht:news_item_title>Story 3</ht:news_item_title><ht:news_item_url>https://n3.example.org/c</ht:news_item_url></ht:news_item>
        <ht:news_item><ht:news_item_title>Story 4</ht:news_item_title><ht:news_item_url>https://n4.example.org/d</ht:news_item_url></ht:news_item>
        <ht:news_item><ht:news_item_title>Story 5</ht:news_item_title><ht:news_item_url>https://n5.example.org/e</ht:news_item_url></ht:news_item>
      </item></channel></rss>"""
    http.fetcher.respond(trends_xml, content_type="application/rss+xml")
    gt = adapter.fetch({"source": "google_trends", "geo": "US"}, http)
    assert gt.entries[0].guid == "gtrends:US:dated:2026-12-28:quantum chip"
    assert gt.entries[0].url == "https://n1.example.org/a"
    gt_meta = gt.entries[0].extra["_trending"]
    assert gt_meta["heat_label"] == "200K+ searches"
    assert gt_meta["heat_value"] == 200_000
    assert gt_meta["heat_kind"] == "searches"
    assert len(gt_meta["related_links"]) == 4

    # 4. Lobsters
    http.fetcher.respond([
        {
            "short_id": "abc123",
            "title": "Compiler notes",
            "url": "https://compiler.example.org/notes",
            "comments_url": "https://lobste.rs/s/abc123/compiler_notes",
            "score": 55,
            "comment_count": 19,
            "submitter_user": "carol",
            "created_at": "2026-12-28T12:00:00Z",
        }
    ])
    lob = adapter.fetch({"source": "lobsters"}, http)
    assert lob.entries[0].guid == "lobsters:abc123"
    assert lob.entries[0].extra["_trending"]["heat_kind"] == "points"
    assert lob.entries[0].extra["_trending"]["heat_value"] == 55

    # 5. V2EX Hot
    http.fetcher.respond([
        {
            "id": 987654,
            "title": "开发工具讨论",
            "url": "https://www.v2ex.com/t/987654",
            "content": "大家平时用什么本地笔记工具？",
            "replies": 88,
            "created": 1735430400,
            "member": {"username": "dev"},
            "node": {"title": "程序员"},
        }
    ])
    v2ex = adapter.fetch({"source": "v2ex_hot"}, http)
    assert v2ex.entries[0].guid == "v2ex:987654"
    assert v2ex.entries[0].language is None
    assert v2ex.entries[0].extra["_trending"]["heat_kind"] == "replies"
    assert v2ex.entries[0].extra["_trending"]["heat_value"] == 88

    # 6. Wikimedia top (uses UTC yesterday, skips Main_Page & namespaces, caps at 25)
    yesterday = datetime.now(UTC).date() - timedelta(days=1)
    articles = [
        {"article": "Main_Page", "views": 999999},
        {"article": "Special:Search", "views": 500000},
        {"article": "Wikipedia:About", "views": 400000},
        *[{"article": f"Topic_{i}", "views": 100000 - i} for i in range(30)],
    ]
    http.fetcher.respond({"items": [{"articles": articles}]})
    wiki = adapter.fetch({"source": "wikimedia_top", "project": "en.wikipedia"}, http)
    assert http.fetcher.targets[-1].url.endswith(
        f"/en.wikipedia/all-access/{yesterday.year:04d}/{yesterday.month:02d}/{yesterday.day:02d}"
    )
    assert len(wiki.entries) == 25
    assert wiki.entries[0].title == "Topic 0"
    assert wiki.entries[0].guid == "wikimedia:en.wikipedia:Topic_0"
    assert wiki.entries[0].extra["_trending"]["heat_kind"] == "views"
    assert wiki.entries[0].extra["_trending"]["heat_value"] == 100000


def test_wikimedia_top_falls_back_on_404_and_ignores_stale_final_url(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(feeds, "HOST_INTERVAL", 0)
    monkeypatch.setattr(feeds, "_hosts", {})
    monkeypatch.setattr(web_capture.urllib.request, "getproxies", lambda: {})
    requested_urls: list[str] = []
    two_days_ago = datetime.now(UTC).date() - timedelta(days=2)

    class FallbackTransport:
        def resolve(self, host: str, port: int) -> list[str]:
            return ["93.184.216.34"]

        def fetch(self, target, **kwargs) -> WebFetchResponse:
            requested_urls.append(target.url)
            if len(requested_urls) == 1:
                return WebFetchResponse(404, {}, b"")
            return WebFetchResponse(
                200,
                {"Content-Type": "application/json"},
                json.dumps({
                    "items": [{
                        "year": f"{two_days_ago.year:04d}",
                        "month": f"{two_days_ago.month:02d}",
                        "day": f"{two_days_ago.day:02d}",
                        "articles": [{"article": "Alpha_Article", "views": 12345}],
                    }],
                }).encode(),
            )

    transport = FallbackTransport()
    stale_url = "https://wikimedia.org/api/rest_v1/metrics/pageviews/top/en.wikipedia/all-access/2020/01/01"
    http = FeedHttp(
        PublicWebUrlPolicy(transport), transport,
        final_url=stale_url, etag='"stale-etag"', last_modified="Wed, 01 Jan 2020 00:00:00 GMT",
    )
    result = ADAPTERS["trending"].fetch(
        {"source": "wikimedia_top", "project": "en.wikipedia"}, http,
    )
    assert len(requested_urls) == 2
    assert stale_url not in requested_urls
    assert result.entries[0].guid == "wikimedia:en.wikipedia:Alpha_Article"
    assert result.entries[0].published_at is not None
    assert result.entries[0].published_at.date() == two_days_ago


def test_feed_http_bridge_rev_snapshot_rejects_rotated_bridge(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(feeds, "HOST_INTERVAL", 0)
    monkeypatch.setattr(feeds, "_hosts", {})
    transport = Transport()
    snap_rev = feeds.get_bridge_revision()
    http = FeedHttp(
        PublicWebUrlPolicy(transport, use_system_proxy=False),
        transport,
        bridge=FeedBridgeConfig(url="http://127.0.0.1:1200", access_key="old-key"),
        bridge_rev=snap_rev,
    )
    feeds.bump_bridge_revision()
    with pytest.raises(web_capture.WebCaptureConflictError):
        feeds._bridge(http).get("weibo/search/hot", feed=True)
    assert transport.targets == []


def test_opml_folders_round_trip_and_depth_limit() -> None:
    groups = [
        SimpleNamespace(id="g1", name="Research"),
        SimpleNamespace(id="g2", name="Empty Group"),
    ]
    subs = [
        SimpleNamespace(
            adapter="rss_atom", title="Lab A", config={"url": "https://a.example/rss"},
            group_id="g1", group_name="Research",
        ),
        SimpleNamespace(
            adapter="rss_atom", title="Blog B", config={"url": "https://b.example/rss"},
            group_id=None, group_name=None,
        ),
        SimpleNamespace(
            adapter="google_news", title="Skip me",
            config={"mode": "topic", "topic": "BUSINESS"},
            group_id="g1", group_name="Research",
        ),
    ]
    xml = export_opml(subs, groups)
    root = ET.fromstring(xml)
    body = root.find("body")
    assert body is not None
    # Empty Group omitted; Research folder wraps Lab A; Blog B at root.
    assert [node.get("text") for node in body] == ["Research", "Blog B"]

    parsed = parse_opml(xml)
    assert parsed == [
        {"title": "Lab A", "url": "https://a.example/rss", "group_name": "Research"},
        {"title": "Blog B", "url": "https://b.example/rss"},
    ]

    # Backward-compatible export_opml(subs) without groups still groups by sub.group_name.
    assert export_opml([subs[1]]).startswith("<?xml")
    assert parse_opml(export_opml([subs[1]])) == [{"title": "Blog B", "url": "https://b.example/rss"}]

    # Nested folders pick the nearest named ancestor.
    nested = """<opml version="2.0"><head/><body >
      <outline text="Outer"><outline text="Inner">
        <outline text="Feed 1" type="rss" xmlUrl="https://f1.example/rss"/>
      </outline></outline>
    </body></opml>"""
    assert parse_opml(nested) == [
        {"title": "Feed 1", "url": "https://f1.example/rss", "group_name": "Inner"},
    ]

    # Excessive nesting is rejected.
    deep = '<opml version="2.0"><head/><body>' + '<outline text="F">' * 10
    deep += '<outline text="Feed" xmlUrl="https://deep.example/rss"/>'
    deep += '</outline>' * 10 + '</body></opml>'
    with pytest.raises(ValueError, match="nested at most 8"):
        parse_opml(deep)


def test_catalog_json_v4_entries_normalize_cleanly() -> None:
    catalog_path = (
        Path(__file__).resolve().parent.parent / "gunther" / "data" / "feeds" / "catalog.json"
    )
    raw_entries = json.loads(catalog_path.read_text(encoding="utf-8"))
    ids = [entry["id"] for entry in raw_entries]
    assert len(ids) == len(set(ids))

    expected_new_ids = {
        "google_news.business",
        "google_news.technology",
        "google_news.science",
        "google_news.health",
        "google_news.business_zh",
        "google_news.tech_zh",
        "trending.hacker_news",
        "trending.hf_papers",
        "trending.google_trends_us",
        "trending.lobsters",
        "trending.v2ex_hot",
        "trending.wikimedia_top",
        "rsshub.cls.telegraph",
        "rsshub.weibo.hot",
        "rsshub.zhihu.hot",
        "rsshub.baidu.hot",
        "rsshub.bilibili.hot",
        "rsshub.github.trending",
        "rsshub.twitter.trends",
    }
    assert expected_new_ids <= set(ids)

    for entry in raw_entries:
        assert entry["requires_bridge"] == (entry["adapter"] == "rsshub")
        for key in ("title", "title_zh", "publisher", "reason", "description", "description_zh"):
            assert entry[key].strip()
        ADAPTERS[entry["adapter"]].normalize(entry["config"])


def test_google_trends_without_pub_date_keeps_stable_guid(http: FeedHttp) -> None:
    trends_xml = """<rss version="2.0" xmlns:ht="https://trends.google.com/trending/rss">
      <channel><title>Daily Search Trends</title>
        <item>
          <title>  Quantum   Chip </title>
          <ht:approx_traffic>50K+</ht:approx_traffic>
        </item>
        <item>
          <guid>provider-123</guid>
          <title>Second Topic</title>
        </item>
      </channel></rss>"""
    http.fetcher.respond(trends_xml, content_type="application/rss+xml")
    result = ADAPTERS["trending"].fetch({"source": "google_trends", "geo": "US"}, http)
    assert result.entries[0].guid == "gtrends:US:undated:quantum chip"
    assert result.entries[1].guid == "gtrends:US:id:provider-123"


def test_google_trends_disjoint_keys_avoid_guid_and_title_collision(http: FeedHttp) -> None:
    def fetch_xml(items_xml: str):
        xml = f"""<rss version="2.0" xmlns:ht="https://trends.google.com/trending/rss">
          <channel><title>Trends</title>{items_xml}</channel></rss>"""
        http.fetcher.respond(xml, content_type="application/rss+xml")
        return ADAPTERS["trending"].fetch({"source": "google_trends", "geo": "US"}, http)

    item_guid = "<item><guid>alpha</guid><title>Other Title</title></item>"
    item_undated = "<item><title>Alpha</title></item>"
    item_dated = (
        "<item><title>Alpha</title><pubDate>Mon, 28 Dec 2026 10:00:00 GMT</pubDate></item>"
    )

    first = fetch_xml(item_guid + item_undated + item_dated)
    second = fetch_xml(item_undated + item_dated + item_guid)
    assert len({e.guid for e in first.entries}) == 3
    assert {e.guid for e in first.entries} == {e.guid for e in second.entries}
    assert {
        "gtrends:US:id:alpha",
        "gtrends:US:undated:alpha",
        "gtrends:US:dated:2026-12-28:alpha",
    } == {e.guid for e in first.entries}


def test_arxiv_preserves_explicit_xml_language_and_omits_synthetic_default(http: FeedHttp) -> None:
    atom = """<feed xmlns="http://www.w3.org/2005/Atom">
      <title>arXiv</title>
      <entry xml:lang="zh-Hans">
        <id>http://arxiv.org/abs/2501.00001v1</id>
        <title>Chinese Title</title>
        <summary>Summary</summary>
      </entry>
      <entry>
        <id>http://arxiv.org/abs/2501.00002v1</id>
        <title>Untagged Title</title>
        <summary>Summary</summary>
      </entry>
    </feed>"""
    http.fetcher.respond(atom, content_type="application/atom+xml")
    result = ADAPTERS["arxiv"].fetch({"categories": ["cs.AI"], "query": ""}, http)
    assert result.entries[0].language == "zh"
    assert result.entries[1].language is None


def test_legacy_gtrends_dated_entry_reconciles_and_retires_stale_rank(tmp_path: Path) -> None:
    from sqlalchemy import select

    from gunther import feeds as feeds_mod
    from gunther.database import Base, create_database_engine, create_session_factory
    from gunther.models import FeedEntry, FeedItem, FeedSubscription, utc_now

    engine = create_database_engine(f"sqlite+pysqlite:///{tmp_path / 'trends.sqlite'}")
    try:
        Base.metadata.create_all(engine)
        factory = create_session_factory(engine)
        now = utc_now()
        with factory.begin() as db:
            sub = FeedSubscription(
                id="sub_tr", adapter="trending", title="Trends", category="trending",
                config_json=json.dumps({"source": "google_trends", "geo": "US"}),
                config_fingerprint="fp_tr", enabled=True, last_fetched_at=now,
            )
            item = FeedItem(
                id="fi_tr",
                url="https://news.example.org/q",
                canonical_url="https://news.example.org/q",
                title="Quantum chip", summary="", state="read", bookmarked=False,
                first_seen_at=now, version_digest="v1", extra_json="{}",
            )
            db.add_all([sub, item])
            db.flush()
            db.add(FeedEntry(
                subscription_id=sub.id,
                item_id=item.id,
                guid="gtrends:US:2026-12-28:quantum chip",
                first_seen_at=now,
                trending_json=json.dumps({"rank": 1, "heat_kind": "searches"}),
            ))

        refreshed_entry = feeds.FeedEntry(
            guid="gtrends:US:dated:2026-12-28:quantum chip",
            url="https://news.example.org/q",
            title="Quantum chip",
            extra={
                "_legacy_guid": "gtrends:US:2026-12-28:quantum chip",
                "_trending": {"rank": 8, "heat_kind": "searches"},
            },
        )
        with factory.begin() as db:
            sub = db.get(FeedSubscription, "sub_tr")
            feeds_mod._publish(
                db, sub,
                feeds.FetchResult(
                    title="Google Trends · US",
                    entries=(refreshed_entry,),
                    final_url="https://trends.google.com/trending/rss?geo=US",
                ),
            )
        with factory() as db:
            items = db.scalars(select(FeedItem)).all()
            entries = db.scalars(select(FeedEntry)).all()
            assert len(items) == 1
            assert items[0].state == "read"
            assert len(entries) == 1
            assert entries[0].guid == "gtrends:US:dated:2026-12-28:quantum chip"
            assert json.loads(entries[0].trending_json)["rank"] == 8
    finally:
        engine.dispose()


def test_legacy_gtrends_explicit_alias_reconciles_provider_guid_with_changed_url(
    tmp_path: Path,
) -> None:
    from sqlalchemy import select

    from gunther import feeds as feeds_mod
    from gunther.database import Base, create_database_engine, create_session_factory
    from gunther.models import FeedEntry, FeedItem, FeedSubscription, utc_now

    engine = create_database_engine(f"sqlite+pysqlite:///{tmp_path / 'trends_id.sqlite'}")
    try:
        Base.metadata.create_all(engine)
        factory = create_session_factory(engine)
        now = utc_now()
        with factory.begin() as db:
            sub = FeedSubscription(
                id="sub_tr2", adapter="trending", title="Trends", category="trending",
                config_json=json.dumps({"source": "google_trends", "geo": "US"}),
                config_fingerprint="fp_tr2", enabled=True, last_fetched_at=now,
            )
            item = FeedItem(
                id="fi_tr2",
                url="https://old.example.org/story",
                canonical_url="https://old.example.org/story",
                title="Quantum chip", summary="", state="read", bookmarked=True,
                first_seen_at=now, version_digest="v1", extra_json="{}",
            )
            db.add_all([sub, item])
            db.flush()
            db.add(FeedEntry(
                subscription_id=sub.id,
                item_id=item.id,
                guid="gtrends:US:2026-12-28:quantum chip",
                first_seen_at=now,
                trending_json=json.dumps({"rank": 1, "heat_kind": "searches"}),
            ))

        refreshed = feeds.FeedEntry(
            guid="gtrends:US:id:provider-999",
            url="https://new.example.org/story",
            title="Quantum chip",
            extra={
                "_legacy_guid": "gtrends:US:2026-12-28:quantum chip",
                "_trending": {"rank": 4, "heat_kind": "searches"},
            },
        )
        with factory.begin() as db:
            sub = db.get(FeedSubscription, "sub_tr2")
            feeds_mod._publish(
                db, sub,
                feeds.FetchResult(
                    title="Google Trends · US",
                    entries=(refreshed,),
                    final_url="https://trends.google.com/trending/rss?geo=US",
                ),
            )
        with factory() as db:
            items = db.scalars(select(FeedItem)).all()
            entries = db.scalars(select(FeedEntry)).all()
            assert len(items) == 1
            assert items[0].state == "read" and items[0].bookmarked is True
            assert len(entries) == 1
            assert entries[0].guid == "gtrends:US:id:provider-999"
            assert json.loads(entries[0].trending_json)["rank"] == 4
    finally:
        engine.dispose()
