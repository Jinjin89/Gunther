"""Exercise the public feed API against a pinned, offline HTTP transport."""

import asyncio
import json
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from hashlib import sha256
from threading import Event, get_ident
from urllib.parse import parse_qs, urlsplit

import pytest
from sqlalchemy import event, func, select
from sqlalchemy.exc import SQLAlchemyError
from test_asset_capture import pdf_bytes, png_bytes
from test_device_pairing import create_pairing, exchange_pairing
from test_outputs import library as library_with_notes
from test_search_and_build import saved_web_snapshot, web_hit
from test_search_meaning import SIDECAR, library, make_client
from test_web_capture import PUBLIC_IP, FakeResolver, html_response

from gunther import feed_adapters, feeds, home_service
from gunther.feed_adapters import ACCEPT, FeedHttp
from gunther.feed_pack import parse_opml
from gunther.feeds import FeedService
from gunther.library_lookup import annotate_library_sources
from gunther.models import (
    Asset,
    FeedEntry,
    FeedItem,
    FeedItemKey,
    FeedSubscription,
    NotebookNote,
    Source,
    SourceIndexHead,
    SourcePaper,
    WebSnapshot,
    utc_now,
)
from gunther.online_search import DisabledOnlineSearch
from gunther.schemas import FeedItemImportInput, SearchedHitOut, WebSearchOut, WebSearchSourceOut
from gunther.web_capture import (
    PDF_FALLBACK_NOTE,
    PublicWebUrlPolicy,
    WebCaptureService,
    WebFetchResponse,
)

FEED = "https://journal.example.com/feed"
PAPER = "https://journal.example.com/paper"
PRESET = "https://export.arxiv.org/api/query"
EUTILS = "https://eutils.ncbi.nlm.nih.gov/entrez/eutils/"


class Transport:
    def __init__(self):
        self.responses = {}
        self.calls = []
        self.targets = []

    def fetch(self, target, *, timeout_seconds, accept=None, headers=None):
        assert target.address == PUBLIC_IP
        assert timeout_seconds > 0
        self.targets.append(target)
        self.calls.append((target.url, accept, headers or {}))
        return self.responses[target.url.partition("?")[0]]


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setattr(feed_adapters, "HOST_INTERVAL", 0)
    monkeypatch.setattr(feed_adapters, "_hosts", {})
    with make_client(tmp_path) as client:
        state = client.app.state
        state.web_capture_fetcher = Transport()
        state.web_capture_resolver = FakeResolver({"private.example.com": ["10.0.0.4"]})
        client.headers.update(SIDECAR)
        client.headers["X-Gunther-Workspace-Id"] = state.device_auth.workspace().workspace_id
        yield client


def transport(client):
    return client.app.state.web_capture_fetcher


def sessions(client):
    return client.app.state.knowledge_service.sessions


def feed_service(client):
    state = client.app.state
    return FeedService(
        state.knowledge_service, None,
        FeedHttp(PublicWebUrlPolicy(state.web_capture_resolver), transport(client)),
    )


def response(body, media="application/xml", **headers):
    return WebFetchResponse(200, {"Content-Type": media, **headers}, body.encode())


def rss(*entries):
    contents = "".join(entries) or article()
    return (
        '<rss version="2.0" xmlns:dc="http://purl.org/dc/elements/1.1/">'
        '<channel><title>Research</title><link>https://journal.example.com/</link>'
        f"{contents}</channel></rss>"
    )


def article(guid="g", *, url=PAPER, title="An article", extra=""):
    return (
        f'<item><guid isPermaLink="false">{guid}</guid><title>{title}</title>'
        f"<link>{url}</link><description>Summary {guid}</description>{extra}</item>"
    )


ATOM = """<feed xmlns="http://www.w3.org/2005/Atom" xml:base="https://arxiv.org/">
<title>Papers</title>
<entry xml:base="abs/">
  <id>https://arxiv.org/abs/2401.01234v2</id>
  <link rel="self" href="/wrong"/>
  <link rel="alternate" href="2401.01234v2"/>
  <link title="pdf" href="../pdf/2401.01234v2"/>
  <title>First</title>
  <updated>2025-02-01T00:00:00Z</updated><published>2024-01-13T10:00:00Z</published>
  <author><name>First Author</name></author><category term="cs.AI"/>
  <summary>A study.</summary>
</entry>
<entry><title>Second</title><link href="/abs/2402.04321"/>
  <updated>2024-02-03T09:10:11Z</updated></entry></feed>"""


def request(url=FEED):
    return {"adapter": "rss_atom", "config": {"url": url}}


def subscribe(client, payload=None):
    return client.post("/api/feeds", json=payload or request()).raise_for_status().json()


def refresh(client, **params):
    return client.post("/api/feeds/refresh", params=params).raise_for_status().json()


def page(client, **params):
    return client.get("/api/feeds/items", params=params).raise_for_status().json()


def pair_reader(client):
    client.headers.pop("X-Gunther-Workspace-Id", None)
    client.headers.pop("X-Gunther-Token")
    credentials = exchange_pairing(client, create_pairing(client))
    client.headers.update({
        "Authorization": "Bearer " + credentials["accessToken"],
        "X-Gunther-Workspace-Id": credentials["workspaceId"],
    })


def category_counts(**values):
    return {
        "articles": 0, "news": 0, "papers": 0, "trending": 0, "media": 0,
        "discussions": 0, "releases": 0,
        **values,
    }


def edit(client, ids, **fields):
    return client.post("/api/feeds/items/state", json={
        "itemIds": ids, **fields,
    }).raise_for_status().json()


def test_rss_preview_dates_structured_identifiers_and_no_active_content(client):
    transport(client).responses[FEED] = response(rss("""
      <item><guid>opaque</guid><title>Notes</title><link>/paper</link>
      <dc:creator>One</dc:creator><dc:identifier>10.1234/ABC</dc:identifier>
      <pubDate>Sat, 13 Jan 2024 10:00:00 GMT</pubDate>
      <description><![CDATA[<p>Body 10.4321/irrelevant</p><img src="https://pixel.test">
        <script>tracking</script><style>hidden</style><svg>vector</svg>
        <iframe>remote</iframe>]]></description></item>""",
        article("b", url="/b", extra="<pubDate>2023-10</pubDate>"),
        "<item><link>file:///local</link></item>",
    ))
    preview = client.post("/api/feeds/preview", json=request()).raise_for_status().json()
    assert preview["suggestedTitle"] == "Research"
    assert preview["skippedCount"] == 1
    first, second = preview["entries"]
    assert first["url"] == PAPER and first["authors"] == ["One"]
    assert first["summary"] == "Body 10.4321/irrelevant"
    assert first["identifiers"] == ["doi:10.1234/abc"]
    assert first["publishedAt"] == "2024-01-13T10:00:00Z"
    assert second["publishedAt"] is None and second["publishedText"] == "2023-10"
    assert transport(client).calls == [(FEED, ACCEPT, {})]
    assert client.get("/api/feeds").json() == []


def test_atom_and_arxiv_share_the_parser_and_cross_feed_identity(client):
    http = transport(client)
    http.responses[FEED] = response(ATOM)
    entries = client.post("/api/feeds/preview", json=request()).json()["entries"]
    assert entries[0]["publishedAt"].startswith("2024-01-13")
    assert entries[1]["publishedAt"].startswith("2024-02-03")
    http.responses[PRESET] = response(ATOM)
    first = subscribe(client, {
        "adapter": "arxiv", "config": {"categories": ["cs.AI"], "query": 'ti:"model"'},
    })
    assert parse_qs(urlsplit(http.calls[-1][0]).query) == {
        "search_query": ['(cat:cs.AI) AND (ti:"model")'], "sortBy": ["submittedDate"],
        "sortOrder": ["descending"], "max_results": ["30"],
    }
    two, one = page(client)["items"]
    assert one["pdfUrl"] == "https://arxiv.org/pdf/2401.01234v2"
    assert one["url"] == "https://arxiv.org/abs/2401.01234v2"
    assert one["authors"] == ["First Author"]
    assert one["extra"]["categories"] == ["cs.AI"]
    assert "arxiv:2401.01234" in one["identifiers"]
    assert two["publishedAt"].startswith("2024-02-03")
    edit(client, [one["id"]], state="read", bookmarked=True)
    http.responses[FEED] = response(rss(article(
        title="Edited", extra="<dc:identifier>arXiv:2401.01234</dc:identifier>",
    )))
    second = subscribe(client)
    assert second["unreadCount"] == 0
    assert page(client)["counts"] == {
        "all": 2, "saved": 1, "unread": 1, "byCategory": category_counts(papers=1),
    }
    saved, = page(client, tab="saved", subscriptionId=second["id"])["items"]
    assert saved["id"] == one["id"] and saved["title"] == one["title"]
    assert refresh(client, subscriptionId=second["id"])["added"] == 0
    saved, = page(client, tab="saved")["items"]
    assert saved["url"] == one["url"] and saved["title"] == one["title"]
    assert set(saved["subscriptionIds"]) == {first["id"], second["id"]}
    assert saved["state"] == "read" and saved["bookmarked"]
    assert client.delete("/api/feeds/" + first["id"]).status_code == 204
    assert page(client, tab="all")["counts"]["all"] == 1


def test_json_feed_main_fields_and_bad_items(client):
    transport(client).responses[FEED] = response(json.dumps({
        "version": "https://jsonfeed.org/version/1.1", "title": "Archive",
        "items": [
            {"id": "one", "title": "First", "external_url": PAPER,
             "date_published": "2024-03-12T22:00:00-03:00", "authors": [{"name": "A. Person"}],
             "content_html": "<p>Hello</p><img src='https://tracker.example.com'>",
             "attachments": [{"url": PAPER + ".mp3", "mime_type": "audio/mpeg"}]},
            {"id": "two", "url": "/two", "content_text": "X" * 6000},
            None, {"id": "bad", "url": "javascript:alert(1)"},
        ],
    }), "application/feed+json")
    preview = client.post("/api/feeds/preview", json=request()).raise_for_status().json()
    assert preview["suggestedCategory"] == "media"
    assert preview["entries"][0]["media"][0]["kind"] == "audio"
    assert preview["entries"][1]["readingMinutes"] == 1
    result = subscribe(client)
    assert result["category"] == "media"
    assert result["skippedEntriesCount"] == 2
    two, one = page(client)["items"]
    assert one["url"] == PAPER and one["authors"] == ["A. Person"]
    assert one["publishedAt"] == "2024-03-13T01:00:00Z"
    assert one["summary"] == "Hello"
    assert one["blocks"][0]["text"] == "Hello"
    assert one["images"][0]["url"].startswith("https://tracker.example.com")
    assert one["media"] == preview["entries"][0]["media"]
    assert two["readingMinutes"] == 1
    assert all(not key.startswith("_") for key in one["extra"])
    assert len(two["summary"]) == 4000


def test_rss_body_wins_over_misleading_html_media_type(client):
    transport(client).responses[FEED] = response(rss(), "text/html")
    assert subscribe(client)["unreadCount"] == 1
    assert page(client)["items"][0]["url"] == PAPER


def test_category_filters_precede_pagination_and_counts_deduplicate_shared_items(client):
    http = transport(client)
    http.responses[FEED] = response(rss(article(), article("alias")))
    first = subscribe(client, {**request(), "category": "papers"})
    assert first["category"] == "papers"
    other = FEED + "-other"
    http.responses[other] = response(rss(article(), article("second", url=PAPER + "/second")))
    second = subscribe(client, {**request(other), "category": "news"})
    assert page(client, limit=1)["items"][0]["url"] == PAPER + "/second"
    filtered = page(client, limit=1, category="papers")
    assert filtered["nextCursor"] is None
    assert filtered["counts"] == {
        "unread": 1, "all": 1, "saved": 0, "byCategory": category_counts(papers=1, news=2),
    }
    shared, = filtered["items"]
    assert shared["url"] == PAPER and shared["categories"] == ["news", "papers"]
    assert {s["category"] for s in shared["sources"]} == {"news", "papers"}
    assert not page(client, category="papers", subscriptionId=second["id"])["items"]
    client.patch("/api/feeds/" + first["id"], json={"category": "news"}).raise_for_status()
    assert {s["category"] for s in client.get("/api/feeds").json()} == {"news"}
    assert page(client)["counts"]["byCategory"] == category_counts(news=2)
    assert not page(client, category="papers")["items"]
    edit(client, [shared["id"]], state="read")
    assert page(client)["counts"]["byCategory"] == category_counts(news=1)
    assert client.get("/api/feeds/items?category=unknown").status_code == 422


def test_homepage_only_proposes_declared_public_links(client):
    http = transport(client)
    site = "https://journal.example.com/dir/index.html"
    http.responses[FEED] = WebFetchResponse(302, {"Location": site}, b"")
    http.responses[site] = html_response(b"""<html><head>
      <link rel="alternate" type="application/rss+xml" title="RSS" href="stream">
      <link rel="alternate" type="application/feed+json" href="/json">
      <link rel="alternate" type="application/atom+xml" href="http://private.example.com/a">
      <link rel="self" type="application/rss+xml" href="/not-alternate">
      <link rel="alternate" type="text/html" href="/html">
    </head></html>""")
    preview = client.post("/api/feeds/preview", json=request()).raise_for_status().json()
    assert preview["finalUrl"] == site
    assert [i["url"] for i in preview["discoveredFeeds"]] == [
        "https://journal.example.com/dir/stream", "https://journal.example.com/json",
    ]
    for link in preview["discoveredFeeds"]:
        assert link["method"] == "alternate" and link["adapter"] == "rss_atom"
        assert link["category"] == "articles" and "note" in link
    assert [call[0] for call in http.calls] == [FEED, site]
    assert client.post("/api/feeds", json=request()).status_code == 422
    assert client.get("/api/feeds").json() == []


@pytest.mark.parametrize("adapter", ["page_links", "sitemap"])
def test_feedless_baseline_is_bounded_and_does_not_resurface(client, adapter):
    http = transport(client)
    url = "https://journal.example.com/updates"
    links = [f"{PAPER}/{i}" for i in range(14)]
    if adapter == "page_links":
        rows = "".join(
            f'<article><h2><a href="{link}">A recent publication {i}</a></h2></article>'
            for i, link in enumerate(links)
        )
        http.responses[url] = html_response(f"<html><main>{rows}</main></html>".encode())
        preview = client.post("/api/feeds/preview", json={
            "adapter": "auto", "config": {"url": url}, "includeCommonPaths": False,
        }).raise_for_status().json()
        assert preview["adapter"] == preview["discoveryMethod"] == "page_links"
        assert preview["warning"] and preview["resolvedConfig"] == {"url": url}
        assert [item["url"] for item in preview["entries"]] == links[:5]
        assert len(http.calls) == 1
    else:
        rows = "".join(f"<url><loc>{link}</loc></url>" for link in links)
        http.responses[url] = response(f"<urlset>{rows}</urlset>")
    sub = subscribe(client, {"adapter": adapter, "config": {"url": url}})
    assert sub["unreadCount"] == 10
    assert page(client, tab="all")["counts"]["all"] == len(links)
    assert refresh(client)["newUnread"] == 0
    assert page(client)["counts"]["unread"] == 10
    assert all(call[0] == url for call in http.calls)


def test_bridge_save_validation_key_masking_and_reset(client, monkeypatch):
    endpoint = "/api/feeds/bridge"
    invalidations = []
    revision = feed_adapters.get_bridge_revision()

    def record_invalidation():
        invalidations.append(feed_adapters.get_bridge_revision())

    monkeypatch.setattr(feed_adapters, "clear_radar_cache", record_invalidation)
    empty = client.get(endpoint).raise_for_status().json()
    assert empty == {"url": "", "hasAccessKey": False, "accessKeyHint": None, "radarEnabled": False}
    assert not client.post(endpoint + "/test").raise_for_status().json()["ok"]
    for url in ("file:///local", "http://example.com", "https://name:pass@bridge.example.com"):
        assert client.put(endpoint, json={"url": url}).status_code == 422
        assert client.post(endpoint + "/test", json={"url": url}).status_code == 422
    assert not invalidations
    local = "http://127.0.0.1:1200"
    secret = "saved-secret-1234"
    saved = client.put(endpoint, json={
        "url": local + "/", "accessKey": secret, "radarEnabled": True,
    }).raise_for_status().json()
    assert saved == {
        "url": local, "hasAccessKey": True, "accessKeyHint": "1234", "radarEnabled": True,
    }
    for change in ({"accessKey": "replacement"}, {"accessKey": "replacement", "url": "  "}):
        rejected = client.put(endpoint, json=change)
        assert rejected.status_code == 422
        assert rejected.json()["detail"] == "Set a bridge URL before saving an access key."
    assert client.get(endpoint).json() == saved
    assert len(invalidations) == 1 and invalidations[0] > revision
    assert client.app.state.settings.feed_bridge_access_key == secret
    assert client.app.state.service_settings.values()["feed_bridge_url"] == local
    retained = client.put(endpoint, json={"url": local}).raise_for_status().json()
    assert retained["hasAccessKey"] and not retained["radarEnabled"]
    cleared = client.put(endpoint, json={"url": local, "clearAccessKey": True}).json()
    assert not cleared["hasAccessKey"] and cleared["accessKeyHint"] is None
    for key in ("abcd", "abcde"):
        short = client.put(endpoint, json={
            "url": local, "accessKey": key,
        }).raise_for_status().json()
        assert short["hasAccessKey"] and short["accessKeyHint"] is None
        assert client.get(endpoint).json() == short
    invalidations.clear()
    revision = feed_adapters.get_bridge_revision()
    changed = client.put(endpoint, json={"url": "https://bridge.example.com"}).json()
    assert not changed["hasAccessKey"]
    assert client.put(endpoint, json={"url": ""}).json() == empty
    assert len(invalidations) == 2 and revision < invalidations[0] < invalidations[1]
    assert not transport(client).calls


def test_bridge_probe_uses_active_or_submitted_settings_without_retargeting_secret(client):
    http = transport(client)
    endpoint = "/api/feeds/bridge"
    url, draft = "https://bridge.example.com", "https://other.example.com"
    secret = "test-key-for-rsshub"
    client.put(endpoint, json={"url": url, "accessKey": secret}).raise_for_status()
    http.responses[url + "/healthz"] = WebFetchResponse(404, {}, b"")
    http.responses[url + "/api/namespace"] = response("{}", "application/json")
    http.responses[url + "/api/radar/rules"] = response("[]", "application/json")
    checked = client.post(endpoint + "/test").raise_for_status().json()
    assert checked["ok"] and checked["radarAvailable"]
    assert secret not in json.dumps(checked)
    assert len(http.targets) == 3
    assert all("key=" + secret in target.request_target for target in http.targets)
    http.responses[draft + "/healthz"] = response("ok", "text/plain")
    http.responses[draft + "/api/radar/rules"] = WebFetchResponse(404, {}, b"")
    tested = client.post(endpoint + "/test", json={"url": draft}).raise_for_status().json()
    assert tested["ok"] and not tested["radarAvailable"]
    assert all("key=" not in target.request_target for target in http.targets[3:])
    assert client.get(endpoint).json()["url"] == url
    http.responses[url + "/api/namespace"] = WebFetchResponse(403, {}, secret.encode())
    failed = client.post(endpoint + "/test").raise_for_status().json()
    assert not failed["ok"] and secret not in json.dumps(failed)


def test_auto_preview_rsshub_route_uses_live_bridge_without_persisting_credentials(client):
    http = transport(client)
    payload = {"adapter": "auto", "config": {"url": "rsshub://community/updates"}}
    assert client.post("/api/feeds/preview", json=payload).status_code == 422
    assert not http.calls
    base = "https://bridge.example.com"
    secret = "example-route-secret"
    client.put("/api/feeds/bridge", json={
        "url": base + "/", "accessKey": secret,
    }).raise_for_status()
    http.responses[base + "/community/updates"] = response(json.dumps({
        "title": "Updates", "items": [{"id": "a", "url": PAPER, "title": "A new publication"}],
    }), "application/json")
    preview = client.post("/api/feeds/preview", json=payload).raise_for_status().json()
    assert preview["adapter"] == preview["discoveryMethod"] == "rsshub"
    assert preview["resolvedConfig"] == {"route": "community/updates", "bridgeOrigin": base}
    assert preview["entries"][0]["url"] == PAPER
    sub = subscribe(client, {"adapter": preview["adapter"], "config": preview["resolvedConfig"]})
    assert sub["config"] == preview["resolvedConfig"]
    assert page(client)["items"][0]["url"] == PAPER
    for target in http.targets:
        assert parse_qs(urlsplit(target.request_target).query) == {
            "format": ["json"], "key": [secret],
        }
    output = json.dumps([preview, sub, page(client)])
    assert secret not in output
    with sessions(client)() as db:
        stored = db.get(FeedSubscription, sub["id"])
        assert json.loads(stored.config_json) == preview["resolvedConfig"]
        assert secret not in stored.config_json
    http.calls.clear()
    client.put("/api/feeds/bridge", json={"url": base + "/new-mount"}).raise_for_status()
    assert client.post("/api/feeds", json={
        "adapter": "rsshub", "config": preview["resolvedConfig"],
    }).status_code == 409
    failed = refresh(client, subscriptionId=sub["id"])
    assert failed["failed"] == 1
    assert failed["results"][0]["error"] == (
        "Bridge URL changed since subscribing. Re-preview or update this stream before polling."
    )
    assert not http.calls


def test_radar_choice_preview_rejects_a_changed_bridge_before_contact(client):
    http = transport(client)
    base = "https://bridge.example.com/first"
    client.put("/api/feeds/bridge", json={
        "url": base + "/", "radarEnabled": True,
    }).raise_for_status()
    site = "https://journal.example.com/posts/42"
    http.responses[site] = html_response(b"""<html><main>
      <article><h2><a href="/one">First field report</a></h2></article>
      <article><h2><a href="/two">Second field report</a></h2></article>
    </main></html>""")
    http.responses[base + "/api/radar/rules"] = response(json.dumps([
        {"host": "journal.example.com", "source": "/posts/:id", "target": "/journal/:id"},
    ]), "application/json")
    preview = client.post("/api/feeds/preview", json={
        "adapter": "auto", "config": {"url": site},
        "includeCommonPaths": False, "allowBridgeRadar": True,
    }).raise_for_status().json()
    choice, = [link for link in preview["discoveredFeeds"] if link["adapter"] == "rsshub"]
    assert choice["bridgeOrigin"] == base
    assert choice["url"] == "rsshub://journal/42"
    client.put("/api/feeds/bridge", json={
        "url": "https://bridge.example.com/second", "radarEnabled": True,
    }).raise_for_status()
    http.calls.clear()
    stale = client.post("/api/feeds/preview", json={
        "adapter": "rsshub",
        "config": {"route": choice["url"], "bridgeOrigin": choice["bridgeOrigin"]},
    })
    assert stale.status_code == 409
    assert stale.json()["detail"] == "The RSSHub bridge address changed. Run Find updates again."
    assert not http.calls


@pytest.mark.parametrize("change", ["disconnect", "move", "rotate"])
def test_queued_rsshub_poll_rechecks_live_settings(client, monkeypatch, change):
    base = "https://bridge.example.com"
    http = transport(client)
    http.responses[base + "/community/posts"] = response(rss())
    client.put("/api/feeds/bridge", json={
        "url": base, "accessKey": "previous-credential",
    }).raise_for_status()
    sub = subscribe(client, {"adapter": "rsshub", "config": {"route": "community/posts"}})
    assert sub["config"]["bridgeOrigin"] == base
    http.targets.clear()
    original = FeedService._refresh

    def dispatch(service, before, publish_after):
        # The request's FeedHttp has already been constructed and queued.
        changes = {
            "disconnect": {"feed_bridge_url": "", "feed_bridge_access_key": ""},
            "move": {"feed_bridge_url": "https://elsewhere.example.com"},
            "rotate": {"feed_bridge_url": base, "feed_bridge_access_key": "current-credential"},
        }
        client.app.state.service_settings.update(changes[change])
        return original(service, before, publish_after)

    monkeypatch.setattr(FeedService, "_refresh", dispatch)
    result = refresh(client, subscriptionId=sub["id"])
    if change == "rotate":
        assert result["failed"] == 0
        target, = http.targets
        assert parse_qs(urlsplit(target.request_target).query)["key"] == ["current-credential"]
    else:
        assert result["failed"] == 1 and not http.targets


def test_legacy_rsshub_route_binds_on_first_successful_poll(client):
    base = "https://bridge.example.com"
    http = transport(client)
    http.responses[base + "/community/posts"] = response(rss())
    client.put("/api/feeds/bridge", json={"url": base}).raise_for_status()
    legacy = {"route": "community/posts"}
    sub = subscribe(client, {"adapter": "rsshub", "config": legacy})
    with sessions(client).begin() as db:
        row = db.get(FeedSubscription, sub["id"])
        row.config_json = json.dumps(legacy)
        row.config_fingerprint = feeds._fingerprint("rsshub", legacy)
    assert refresh(client)["failed"] == 0
    assert client.get("/api/feeds").json()[0]["config"] == {**legacy, "bridgeOrigin": base}
    http.targets.clear()
    client.put("/api/feeds/bridge", json={
        "url": "https://elsewhere.example.com",
    }).raise_for_status()
    assert refresh(client)["failed"] == 1 and not http.targets


def test_pubmed_structured_abstract_bounded_search_and_private_key(client, monkeypatch):
    monkeypatch.setenv("NCBI_API_KEY", "secret-test-key")
    http = transport(client)
    http.responses[EUTILS + "esearch.fcgi"] = response(
        '{"esearchresult":{"idlist":["12345"]}}', "application/json",
    )
    http.responses[EUTILS + "efetch.fcgi"] = response("""<?xml version="1.0" encoding="UTF-8"?>
    <!DOCTYPE PubmedArticleSet PUBLIC "-//NLM//DTD PubMedArticle, 1st January 2025//EN"
      "https://dtd.nlm.nih.gov/ncbi/pubmed/out/pubmed_250101.dtd">
    <PubmedArticleSet><PubmedArticle><MedlineCitation><PMID>12345</PMID><Article>
      <ArticleTitle>A <i>report</i></ArticleTitle>
      <Abstract><AbstractText Label="BACKGROUND">An <b>idea</b>.</AbstractText>
      <AbstractText Label="METHODS">A method.</AbstractText></Abstract>
      <AuthorList><Author><LastName>Person</LastName><ForeName>A</ForeName></Author></AuthorList>
      <Journal><Title>Journal</Title><JournalIssue><PubDate>
        <Year>2024</Year><Month>May</Month></PubDate></JournalIssue></Journal></Article>
      </MedlineCitation>
      <PubmedData><ArticleIdList><ArticleId IdType="doi">10.1234/XYZ</ArticleId>
      </ArticleIdList></PubmedData></PubmedArticle></PubmedArticleSet>""")
    sub = subscribe(client, {
        "adapter": "pubmed", "config": {"query": "memory", "max_results": 400},
    })
    assert "secret-test-key" not in json.dumps(sub)
    first, second = (parse_qs(urlsplit(call[0]).query) for call in http.calls)
    assert first["retmax"] == ["30"] and first["term"] == ["memory"]
    assert second["id"] == ["12345"] and second["api_key"] == ["secret-test-key"]
    item, = page(client)["items"]
    assert item["title"] == "A report" and item["venue"] == "Journal"
    assert item["authors"] == ["A Person"]
    assert item["url"] == "https://pubmed.ncbi.nlm.nih.gov/12345/"
    assert set(item["identifiers"]) == {"pmid:12345", "doi:10.1234/xyz"}
    assert item["publishedAt"] is None and item["publishedText"] == "2024 May"
    assert item["summary"] == "#### BACKGROUND\n\nAn idea.\n\n#### METHODS\n\nA method."


def test_pubmed_rejects_internal_subset_even_with_a_public_external_id(client):
    http = transport(client)
    http.responses[EUTILS + "esearch.fcgi"] = response(
        '{"esearchresult":{"idlist":["12345"]}}', "application/json",
    )
    http.responses[EUTILS + "efetch.fcgi"] = response("""
      <!DOCTYPE PubmedArticleSet SYSTEM "https://dtd.nlm.nih.gov/paper.dtd"
           [<!ENTITY hidden "unsafe">]>
      <PubmedArticleSet><PubmedArticle>&hidden;</PubmedArticle></PubmedArticleSet>""")
    failed = client.post("/api/feeds", json={"adapter": "pubmed", "config": {"query": "memory"}})
    assert failed.status_code == 422
    assert client.get("/api/feeds").json() == []


def test_web_watch_uses_only_the_explicit_query(client):
    payload = {"adapter": "web_watch", "config": {"query": "new work", "topic": "news"}}
    client.app.state.online_search = DisabledOnlineSearch()
    failed = client.post("/api/feeds/preview", json=payload)
    assert failed.status_code == 422
    assert failed.json()["detail"] == "Set up web search in Settings → Search."

    class Search:
        available = True

        def search(self, query, *, topic, answer):
            assert (query, topic, answer) == ("new work", "news", False)
            return WebSearchOut(query=query, mode="tavily", answer="", sources=[
                WebSearchSourceOut(title="Result", url=PAPER, snippet="The snippet."),
            ])

    client.app.state.online_search = Search()
    subscribe(client, payload)
    assert page(client)["items"][0]["summary"] == "The snippet."
    assert not transport(client).calls


@pytest.mark.parametrize("body", [
    '<!DOCTYPE rss [<!ENTITY file SYSTEM "file:///etc/passwd">]><rss>&file;</rss>',
    "<!DOCTYPE rss><rss><channel/></rss>", "<rss>" + "<a>" * 64 + "</a>" * 64 + "</rss>",
    "<rss><channel>" + "<a/>" * 50_000 + "</channel></rss>",
    '{"items":' + "[" * 2000 + "]" * 2000 + "}", "<rss><channel>",
])
def test_unsafe_or_broken_documents_do_not_subscribe(client, body):
    transport(client).responses[FEED] = response(body)
    assert client.post("/api/feeds", json=request()).status_code == 422
    assert client.get("/api/feeds").json() == []


@pytest.mark.parametrize("url", ["http://127.0.0.1/", "https://private.example.com/"])
def test_private_addresses_never_reach_transport(client, url):
    assert client.post("/api/feeds/preview", json=request(url)).status_code == 422
    assert not transport(client).calls


def test_conditional_refresh_preserves_items_on_304_and_failed_fetch(client):
    http = transport(client)
    date = "Mon, 10 Feb 2025 09:00:00 GMT"
    http.responses[FEED] = response(rss(), ETag='"one"', **{"Last-Modified": date})
    sub = subscribe(client)
    assert client.post("/api/feeds", json=request(FEED + "#dup")).status_code == 409
    assert len(http.calls) == 1
    original, = page(client)["items"]
    edit(client, [original["id"]], state="read", bookmarked=True)
    before = page(client, tab="all")
    with sessions(client)() as db:
        last_seen = db.get(FeedItem, original["id"]).last_seen_at
    http.responses[FEED] = WebFetchResponse(304, {}, b"")
    result = refresh(client, subscriptionId=sub["id"])
    assert result["unchanged"] == 1 and result["failed"] == 0
    assert http.calls[-1][2] == {"If-None-Match": '"one"', "If-Modified-Since": date}
    with sessions(client)() as db:
        assert db.get(FeedItem, original["id"]).last_seen_at == last_seen
    assert page(client, tab="all") == before
    http.responses[FEED] = response("<bad>", ETag='"two"')
    assert refresh(client)["failed"] == 1
    assert client.get("/api/feeds").json()[0]["lastStatus"] == "error"
    assert page(client, tab="all") == before
    with sessions(client).begin() as db:
        db.get(FeedSubscription, sub["id"]).retry_after = utc_now() - timedelta(seconds=1)
    http.responses[FEED] = WebFetchResponse(304, {}, b"")
    assert refresh(client)["unchanged"] == 1
    recovered = client.get("/api/feeds").json()[0]
    assert recovered["lastStatus"] == "ok" and recovered["lastError"] is None
    assert page(client, tab="all") == before
    http.responses[FEED] = response(rss(article(title="Revised")), ETag='"three"')
    assert refresh(client)["updated"] == 1
    assert http.calls[-1][2]["If-None-Match"] == '"one"'
    updated, = page(client, tab="saved")["items"]
    assert updated["id"] == original["id"] and updated["title"] == "Revised"
    assert updated["versionDigest"] != original["versionDigest"]
    assert updated["state"] == "read" and updated["bookmarked"]


def test_validators_remain_bound_to_the_effective_url_and_retry_after_defers(client):
    http = transport(client)
    landing = "https://other.example.com/stream"
    http.responses[FEED] = WebFetchResponse(301, {"Location": landing}, b"")
    http.responses[landing] = response(rss(), ETag='"private"')
    subscribe(client)
    assert refresh(client)["failed"] == 0
    assert http.calls[-1] == (landing, ACCEPT, {"If-None-Match": '"private"'})
    assert all(not headers for url, _, headers in http.calls if url == FEED)
    http.responses[landing] = WebFetchResponse(429, {"Retry-After": "120"}, b"")
    http.responses[FEED] = WebFetchResponse(429, {"Retry-After": "120"}, b"")
    assert refresh(client)["failed"] == 1
    count = len(http.calls)
    waiting = refresh(client)
    assert waiting["failed"] == waiting["refreshed"] == 0
    assert waiting["results"][0]["status"] == "waiting" and len(http.calls) == count
    assert page(client)["counts"]["unread"] == 1


def test_due_only_respects_four_hour_interval_for_recent_and_overdue_streams(client):
    http = transport(client)
    older_url = FEED + "-older"
    http.responses[FEED] = http.responses[older_url] = response(rss())
    recent = subscribe(client, {**request(), "refreshIntervalMinutes": 240})
    older = subscribe(client, {**request(older_url), "refreshIntervalMinutes": 240})
    now = utc_now()
    with sessions(client).begin() as db:
        db.get(FeedSubscription, recent["id"]).last_fetched_at = now - timedelta(seconds=1)
        db.get(FeedSubscription, older["id"]).last_fetched_at = now - timedelta(minutes=241)
    http.calls.clear()
    result = refresh(client, dueOnly=True)
    assert result["refreshed"] == 1
    assert [row["subscriptionId"] for row in result["results"]] == [older["id"]]
    assert [call[0] for call in http.calls] == [older_url]


def test_due_only_skips_manual_recent_and_paused_streams_and_counts_arrivals(client):
    http = transport(client)
    for suffix in ("", "-manual", "-recent", "-paused", "-also-due"):
        http.responses[FEED + suffix] = response(rss(), ETag='"initial"')
    due = subscribe(client, {**request(), "refreshIntervalMinutes": 30})
    manual = subscribe(client, {**request(FEED + "-manual"), "refreshIntervalMinutes": 0})
    recent = subscribe(client, request(FEED + "-recent"))
    paused = subscribe(client, request(FEED + "-paused"))
    other = subscribe(client, request(FEED + "-also-due"))
    with sessions(client).begin() as db:
        db.get(FeedSubscription, paused["id"]).enabled = False
        for sub in (due, paused):
            db.get(FeedSubscription, sub["id"]).last_fetched_at = utc_now() - timedelta(days=1)
    http.calls.clear()
    for skipped in (manual, recent, paused):
        assert not refresh(client, subscriptionId=skipped["id"], dueOnly=True)["results"]
    missing = client.post("/api/feeds/refresh", params={
        "subscriptionId": "missing", "dueOnly": True,
    })
    assert missing.status_code == 404
    assert not http.calls
    http.responses[FEED] = WebFetchResponse(304, {}, b"")
    result = refresh(client, subscriptionId=due["id"], dueOnly=True)
    assert result["unchanged"] == 1 and result["newUnread"] == 0
    assert result["results"][0]["newUnread"] == 0
    assert http.calls == [(FEED, ACCEPT, {"If-None-Match": '"initial"'})]
    assert not refresh(client, dueOnly=True)["results"]
    with sessions(client).begin() as db:
        for sub in (due, other):
            db.get(FeedSubscription, sub["id"]).last_fetched_at = utc_now() - timedelta(days=1)
    http.responses[FEED] = http.responses[FEED + "-also-due"] = response(rss(
        article(title="Revised"), article("arrival", url=PAPER + "/new"),
    ))
    result = refresh(client, dueOnly=True)
    assert result["added"] == result["newUnread"] == 1
    assert result["updated"] == 1
    assert sorted(row["newUnread"] for row in result["results"]) == [0, 1]
    assert page(client)["counts"]["unread"] == 2


def test_refresh_intersects_category_with_enabled_streams_and_subscription_id(client):
    http = transport(client)
    subs = []
    for suffix, category in (("", "papers"), ("-paused", "papers"), ("-manual", "news")):
        http.responses[FEED + suffix] = response(rss())
        subs.append(subscribe(client, {
            **request(FEED + suffix), "category": category, "refreshIntervalMinutes": 0,
        }))
    papers, paused, news = subs
    client.patch("/api/feeds/" + paused["id"], json={"enabled": False}).raise_for_status()
    http.calls.clear()
    assert not refresh(client, category="papers", dueOnly=True)["results"]
    assert not refresh(client, category="papers", subscriptionId=news["id"])["results"]
    assert not refresh(client, category="papers", subscriptionId=paused["id"])["results"]
    assert client.post("/api/feeds/refresh?category=unknown").status_code == 422
    result = refresh(client, category="papers")
    assert [row["subscriptionId"] for row in result["results"]] == [papers["id"]]
    assert [call[0] for call in http.calls] == [FEED]


@pytest.mark.parametrize(("minutes", "delay"), [(1, 300), (30, 1800), (240, 3600)])
def test_failed_polls_wait_for_bounded_retry_and_clear_it_on_recovery(client, minutes, delay):
    http = transport(client)
    http.responses[FEED] = response(rss())
    sub = subscribe(client, {**request(), "refreshIntervalMinutes": minutes})
    previous = utc_now() - timedelta(days=1)
    with sessions(client).begin() as db:
        db.get(FeedSubscription, sub["id"]).last_fetched_at = previous
    http.responses[FEED] = WebFetchResponse(500, {}, b"")
    started = utc_now()
    assert refresh(client, dueOnly=True)["failed"] == 1
    with sessions(client)() as db:
        row = db.get(FeedSubscription, sub["id"])
        assert row.last_fetched_at == previous
        assert started <= row.retry_after - timedelta(seconds=delay) <= utc_now()
    http.calls.clear()
    assert not refresh(client, dueOnly=True)["results"]
    assert not refresh(client, subscriptionId=sub["id"], dueOnly=True)["results"]
    assert not http.calls
    with sessions(client).begin() as db:
        db.get(FeedSubscription, sub["id"]).retry_after = utc_now() - timedelta(seconds=1)
    http.responses[FEED] = response(rss())
    assert refresh(client, dueOnly=True)["refreshed"] == 1
    recovered, = client.get("/api/feeds").json()
    assert recovered["retryAfter"] is None and recovered["lastStatus"] == "ok"


@pytest.mark.parametrize("action", ["preview", "subscribe", "reader"])
def test_rate_limits_return_429_with_retry_after(client, action):
    http = transport(client)
    limited = WebFetchResponse(429, {"Retry-After": "120"}, b"")
    if action == "reader":
        http.responses[FEED] = response(rss())
        subscribe(client)
        item, = page(client)["items"]
        http.responses[PAPER] = limited
        result = client.post(f"/api/feeds/items/{item['id']}/reader", json={})
    else:
        http.responses[FEED] = limited
        path = "/api/feeds/preview" if action == "preview" else "/api/feeds"
        result = client.post(path, json=request())
    assert result.status_code == 429 and result.headers["Retry-After"] == "120"


@pytest.mark.parametrize(("status", "delay", "expected"), [(429, 1, 60), (503, 90000, 86400)])
def test_publisher_backoff_persists_and_preserves_previous_success(
    client, monkeypatch, status, delay, expected,
):
    http = transport(client)
    http.responses[FEED] = response(rss(), ETag='"initial"')
    sub = subscribe(client)
    with sessions(client).begin() as db:
        previous = utc_now() - timedelta(days=1)
        db.get(FeedSubscription, sub["id"]).last_fetched_at = previous
    http.responses[FEED] = WebFetchResponse(status, {"Retry-After": str(delay)}, b"")
    start = utc_now()
    assert refresh(client, dueOnly=True)["failed"] == 1
    with sessions(client)() as db:
        row = db.get(FeedSubscription, sub["id"])
        assert row.last_fetched_at == previous
        assert start <= row.retry_after - timedelta(seconds=expected) <= utc_now()
    retry_after = client.get("/api/feeds").json()[0]["retryAfter"]
    assert retry_after
    # The persisted retry window also applies after restarting the transport.
    monkeypatch.setattr(feed_adapters, "_hosts", {})
    http.calls.clear()
    assert refresh(client, dueOnly=True)["results"] == []
    assert refresh(client, subscriptionId=sub["id"], dueOnly=True)["results"] == []
    waiting = refresh(client, subscriptionId=sub["id"])
    assert waiting["failed"] == waiting["refreshed"] == waiting["unchanged"] == 0
    deferred, = waiting["results"]
    assert deferred["status"] == "waiting" and deferred["retryAfter"] == retry_after
    assert deferred["added"] == deferred["newUnread"] == 0
    assert deferred["error"] is None
    assert not http.calls
    with sessions(client).begin() as db:
        db.get(FeedSubscription, sub["id"]).retry_after = utc_now() - timedelta(seconds=1)
    http.responses[FEED] = WebFetchResponse(304, {}, b"")
    assert refresh(client, dueOnly=True)["unchanged"] == 1
    assert client.get("/api/feeds").json()[0]["retryAfter"] is None


def test_rename_during_rate_limit_preserves_durable_backoff(client, monkeypatch):
    http = transport(client)
    http.responses[FEED] = response(rss())
    sub = subscribe(client)

    def rename_and_limit(*args, **kwargs):
        with sessions(client).begin() as db:
            db.get(FeedSubscription, sub["id"]).title = "Renamed"
        return WebFetchResponse(429, {"Retry-After": "120"}, b"")

    monkeypatch.setattr(http, "fetch", rename_and_limit)
    result, = refresh(client)["results"]
    stored, = client.get("/api/feeds").json()
    assert result["status"] == stored["lastStatus"] == "error"
    assert result["title"] == stored["title"] == "Renamed"
    assert result["retryAfter"] and result["retryAfter"] == stored["retryAfter"]
    assert refresh(client)["results"][0]["status"] == "waiting"


def test_status_write_failure_preserves_other_streams_committed_arrivals(client):
    http = transport(client)
    broken = "https://other.example.com/stream"
    http.responses[FEED] = http.responses[broken] = response(rss())
    subscribe(client)
    other = subscribe(client, request(broken))
    http.responses[FEED] = response(rss(article("new", url=PAPER + "/new")))
    http.responses[broken] = WebFetchResponse(500, {}, b"")

    def fail_error_write(session, context, instances):
        for row in session.dirty:
            if (
                isinstance(row, FeedSubscription) and row.id == other["id"]
                and row.last_status == "error"
            ):
                raise SQLAlchemyError("sensitive database details")

    factory = sessions(client)
    event.listen(factory, "before_flush", fail_error_write)
    try:
        batch = refresh(client)
    finally:
        event.remove(factory, "before_flush", fail_error_write)
    assert batch["newUnread"] == batch["added"] == batch["failed"] == 1
    failure, = [result for result in batch["results"] if result["status"] == "error"]
    assert failure["subscriptionId"] == other["id"] and failure["retryAfter"] is None
    assert failure["error"] == "Could not refresh this feed. Try again later."
    with factory() as db:
        assert db.get(FeedSubscription, other["id"]).last_status == "ok"


def test_manual_and_due_refresh_share_inflight_poll(client, monkeypatch):
    http = transport(client)
    http.responses[FEED] = response(rss())
    sub = subscribe(client)
    with sessions(client).begin() as db:
        db.get(FeedSubscription, sub["id"]).last_fetched_at = utc_now() - timedelta(days=1)
    http.responses[FEED] = response(rss(article("new", url=PAPER + "/new")))
    http.calls.clear()
    started, joined = Event(), Event()
    scheduled = []
    original_fetch, original_schedule = http.fetch, FeedService._schedule_poll

    def fetch(*args, **kwargs):
        started.set()
        assert joined.wait(timeout=5)
        return original_fetch(*args, **kwargs)

    def schedule(*args):
        task = original_schedule(*args)
        scheduled.append(task)
        if len(scheduled) == 2:
            joined.set()
        return task

    monkeypatch.setattr(http, "fetch", fetch)
    monkeypatch.setattr(FeedService, "_schedule_poll", schedule)
    with ThreadPoolExecutor(max_workers=1) as pool:
        manual = pool.submit(refresh, client, subscriptionId=sub["id"])
        assert started.wait(timeout=5)
        client.patch("/api/feeds/" + sub["id"], json={"title": "Updated"}).raise_for_status()
        due = refresh(client, dueOnly=True)
        assert manual.result() == due
    assert due["results"][0]["title"] == "Updated"
    assert due["newUnread"] == len(http.calls) == 1
    assert scheduled[0] is scheduled[1]
    assert all(key[1] != sub["id"] for key in feeds._inflight_polls)


def test_initial_cap_stable_cursor_filter_counts_and_query_budget(client):
    transport(client).responses[FEED] = response(rss(*(
        article(str(i), url=f"{PAPER}/{i}", title=f"Group {i % 2} paper {i}")
        for i in range(60)
    )))
    base = library(client, "Readers")
    sub = subscribe(client, {**request(), "knowledgeBaseId": base})
    assert sub["unreadCount"] == 50 and sub["libraryTitle"] == "Readers"
    assert refresh(client)["added"] == 0
    assert page(client)["counts"] == {
        "unread": 50, "all": 60, "saved": 0, "byCategory": category_counts(articles=50),
    }
    first = page(client, knowledgeBaseId=base, q="Group 1", limit=10)
    after = page(client, knowledgeBaseId=base, q="Group 1", limit=20, cursor=first["nextCursor"])
    together = first["items"] + after["items"]
    assert len({i["id"] for i in together}) == 25
    assert first["counts"] == after["counts"] == {
        "all": 30, "saved": 0, "unread": 25, "byCategory": category_counts(articles=50),
    }
    assert after["nextCursor"] is None and page(client, q="%")["items"] == []
    service = feed_service(client)
    engine = sessions(client).kw["bind"]
    statements = []

    def record(conn, cursor, statement, params, context, many):
        statements.append(statement)

    event.listen(engine, "before_cursor_execute", record)
    try:
        assert len(service.list_items(limit=50).items) == 50
    finally:
        event.remove(engine, "before_cursor_execute", record)
    assert len(statements) <= 5
    summary = client.get("/api/home/summary").raise_for_status().json()
    assert (summary["feedsUnread"], summary["feedsSubscribed"]) == (50, 1)
    patch = client.patch("/api/feeds/" + sub["id"], json={
        "title": "New title", "clearKnowledgeBase": True, "enabled": False,
        "refreshIntervalMinutes": 0,
    }).raise_for_status().json()
    assert patch["title"] == "New title" and patch["libraryTitle"] is None
    assert page(client, knowledgeBaseId=base)["counts"]["all"] == 0
    assert refresh(client)["refreshed"] == 0


def test_home_feed_failure_is_isolated(client, monkeypatch):
    def unavailable(session):
        raise ValueError("Unreadable feeds")

    monkeypatch.setattr(home_service, "feeds_home_counts", unavailable)
    summary = client.get("/api/home/summary").raise_for_status().json()
    assert summary["feedsUnread"] == summary["feedsSubscribed"] == 0
    assert "inbox" in summary


def test_absence_starts_on_full_poll_and_expires_per_stream_on_304(client, monkeypatch):
    http = transport(client)
    http.responses[FEED] = response(rss(*(
        article(str(i), url=f"{PAPER}/{i}") for i in range(5)
    )), ETag='"first"')
    first = subscribe(client)
    items = page(client)["items"]
    edit(client, [item["id"] for item in items[:4]], state="read")
    edit(client, [items[2]["id"]], bookmarked=True)
    other = FEED + "-second"
    http.responses[other] = response(rss(article("elsewhere", url=items[1]["url"])))
    second = subscribe(client, request(other))
    with sessions(client).begin() as db:
        for item in db.scalars(select(FeedItem)):
            item.extra_json = json.dumps({**json.loads(item.extra_json), "_reader": {"title": "x"}})
    now = utc_now() + timedelta(days=15)
    monkeypatch.setattr(feeds, "utc_now", lambda: now)
    http.responses[FEED] = WebFetchResponse(304, {}, b"")
    assert refresh(client, subscriptionId=first["id"])["unchanged"] == 1
    with sessions(client)() as db:
        assert db.get(FeedEntry, (first["id"], "1")).absent_since is None

    # A long interval of unchanged responses cannot count as absence.
    http.responses[FEED] = response(rss(
        article("0", url=items[0]["url"]), article("pinned", url=items[0]["url"]),
    ))
    assert refresh(client, subscriptionId=first["id"])["failed"] == 0
    missing_since = now
    assert page(client, tab="all", subscriptionId=first["id"])["counts"]["all"] == 5
    now += timedelta(days=1)
    http.responses[FEED] = response("<rss><channel/></rss>")
    assert refresh(client, subscriptionId=first["id"])["failed"] == 0
    now += timedelta(days=1)
    http.responses[FEED] = response(rss(article("pinned", url=items[0]["url"])), ETag='"next"')
    assert refresh(client, subscriptionId=first["id"])["added"] == 0
    with sessions(client)() as db:
        for guid in ("0", "pinned"):
            assert db.get(FeedEntry, (first["id"], guid)).absent_since is None
        assert db.get(FeedEntry, (first["id"], "1")).absent_since == missing_since

    now = missing_since + timedelta(days=14) - timedelta(microseconds=1)
    assert refresh(client, subscriptionId=second["id"])["failed"] == 0
    http.responses[FEED] = WebFetchResponse(304, {}, b"")
    assert refresh(client, subscriptionId=first["id"])["unchanged"] == 1
    assert page(client, tab="all", subscriptionId=first["id"])["counts"]["all"] == 5
    now += timedelta(microseconds=1)
    assert refresh(client, subscriptionId=first["id"])["unchanged"] == 1
    assert page(client, tab="all", subscriptionId=first["id"])["counts"] == {
        "unread": 1, "saved": 1, "all": 3, "byCategory": category_counts(articles=1),
    }
    assert page(client, tab="all")["counts"]["all"] == 4
    with sessions(client)() as db:
        assert db.get(FeedItem, items[0]["id"]).state == "read"
        assert "_reader" not in json.loads(db.get(FeedItem, items[1]["id"]).extra_json)
        assert "_reader" in json.loads(db.get(FeedItem, items[2]["id"]).extra_json)
        assert db.get(FeedItem, items[3]["id"]) is None


def test_capped_poll_clears_unconfirmed_absences_before_later_304(client, monkeypatch):
    http = transport(client)
    tail = article("tail", url=PAPER + "/tail")
    head = article("head", url=PAPER + "/head")
    missing = article("missing", url=PAPER + "/missing")
    http.responses[FEED] = response(rss(head, tail, missing))
    sub = subscribe(client)
    original = {item["url"]: item["id"] for item in page(client)["items"]}
    edit(client, list(original.values()), state="read")
    now = utc_now()
    monkeypatch.setattr(feeds, "utc_now", lambda: now)
    http.responses[FEED] = response(rss(tail))
    assert refresh(client)["failed"] == 0
    with sessions(client)() as db:
        assert db.get(FeedEntry, (sub["id"], "missing")).absent_since == now

    # The tail item is still in the document, just beyond the rich-entry cap.
    middle = [article(str(i), url=f"{PAPER}/{i}") for i in range(499)]
    http.responses[FEED] = response(rss(head, *middle, tail), ETag='"capped"')
    assert refresh(client)["added"] == len(middle)
    with sessions(client)() as db:
        for guid in ("head", "tail", "missing"):
            assert db.get(FeedEntry, (sub["id"], guid)).absent_since is None
    now += timedelta(days=14)
    http.responses[FEED] = WebFetchResponse(304, {}, b"")
    assert refresh(client)["unchanged"] == 1
    assert http.calls[-1][2] == {"If-None-Match": '"capped"'}
    with sessions(client)() as db:
        for key in original.values():
            assert db.get(FeedItem, key).state == "read"
    http.responses[FEED] = response(rss(tail))
    assert refresh(client)["newUnread"] == 0


@pytest.mark.parametrize("empty_summary", [False, True])
def test_old_dismissals_keep_their_guid_until_absent_for_two_weeks(
    client, empty_summary, monkeypatch,
):
    transport(client).responses[FEED] = response(rss(
        article(), article("second", url=PAPER + "/second"),
    ))
    sub = subscribe(client)
    dismissed, saved = page(client)["items"]
    edit(client, [dismissed["id"], saved["id"]], state="dismissed")
    edit(client, [saved["id"]], bookmarked=True)
    with sessions(client).begin() as db:
        for item in db.scalars(select(FeedItem)):
            item.first_seen_at = utc_now() - timedelta(days=8)
            item.extra_json = json.dumps({**json.loads(item.extra_json), "_reader": {"title": "x"}})
        if empty_summary:
            db.get(FeedItem, dismissed["id"]).summary = ""
    assert refresh(client)["added"] == 0
    transport(client).responses[FEED] = response(rss(article(title="Back again")))
    assert refresh(client)["added"] == 0
    assert page(client)["counts"] == {
        "unread": 0, "saved": 1, "all": 0, "byCategory": category_counts(),
    }
    with sessions(client)() as db:
        hidden = db.get(FeedItem, dismissed["id"])
        assert hidden.summary == "" and hidden.state == "dismissed"
        assert "_reader" not in json.loads(hidden.extra_json)
        assert "_reader" in json.loads(db.get(FeedItem, saved["id"]).extra_json)
        assert db.get(FeedEntry, (sub["id"], "g")).item_id == hidden.id
        assert db.get(FeedItem, saved["id"]).summary == "Summary second"
    now = utc_now()
    monkeypatch.setattr(feeds, "utc_now", lambda: now)
    transport(client).responses[FEED] = response("<rss><channel/></rss>")
    assert refresh(client)["failed"] == 0
    with sessions(client)() as db:
        assert db.get(FeedEntry, (sub["id"], "g")).absent_since == now
    now += timedelta(days=14)
    assert refresh(client)["failed"] == 0
    with sessions(client)() as db:
        assert db.get(FeedItem, dismissed["id"]) is None
        assert db.get(FeedItem, saved["id"]).bookmarked


@pytest.mark.parametrize("unchanged", [False, True])
def test_dismissal_compacts_each_rich_field_even_without_a_summary(client, unchanged):
    rich = {
        "_blocks": [{"kind": "paragraph", "text": "Old article"}],
        "_images": [{"kind": "image", "url": PAPER + "/photo"}],
        "_media": [{"kind": "audio", "url": PAPER + "/recording"}],
        "_reader": {"title": "Old article"},
    }
    payloads = [{key: value} for key, value in rich.items()] + [rich]
    http = transport(client)
    http.responses[FEED] = response(rss(*(
        article(str(i), url=f"{PAPER}/{i}") for i in range(len(payloads))
    )), ETag='"initial"')
    subscribe(client)
    retained = {"_captures": {"source": PAPER}, "categories": ["history"]}
    with sessions(client).begin() as db:
        for item, payload in zip(db.scalars(select(FeedItem)), payloads, strict=True):
            item.state = "dismissed"
            item.first_seen_at = utc_now() - timedelta(days=8)
            item.summary = ""
            item.extra_json = json.dumps({**retained, **payload})
    if unchanged:
        http.responses[FEED] = WebFetchResponse(304, {}, b"")
    result = refresh(client)
    assert result["failed"] == 0 and result["unchanged"] == int(unchanged)
    with sessions(client)() as db:
        items = db.scalars(select(FeedItem)).all()
        assert len(items) == len(payloads)
        for item in items:
            assert item.summary == ""
            assert json.loads(item.extra_json) == {**retained, "_compacted": True, "_cache_gen": 1}


def test_restoring_dismissed_item_rehydrates_unchanged_publisher_content(client):
    http = transport(client)
    date = "Mon, 10 Feb 2025 09:00:00 GMT"
    validators = {"If-None-Match": '"initial"', "If-Modified-Since": date}
    full = response(rss(f"""
      <item><guid>article</guid><title>Reading</title><link>{PAPER}</link>
        <description><![CDATA[<p>Original summary</p><img src="/cover">]]></description>
      </item>"""), ETag='"initial"', **{"Last-Modified": date})
    http.responses[FEED] = full
    subscribe(client)
    original, = page(client)["items"]
    assert original["summary"] and original["blocks"] and original["images"]
    key = original["id"]
    edit(client, [key], state="dismissed")
    with sessions(client).begin() as db:
        item = db.get(FeedItem, key)
        item.first_seen_at = utc_now() - timedelta(days=8)
        item.extra_json = json.dumps({**json.loads(item.extra_json), "_captures": {"src": PAPER}})
    http.responses[FEED] = WebFetchResponse(304, {}, b"")
    assert refresh(client)["unchanged"] == 1
    assert http.calls[-1][2] == validators
    with sessions(client)() as db:
        item = db.get(FeedItem, key)
        assert item.summary == "" and json.loads(item.extra_json)["_compacted"] is True
    edit(client, [key], state="unread")
    http.responses[FEED] = full
    assert refresh(client)["failed"] == 0
    assert http.calls[-1][2] == {}
    restored, = page(client)["items"]
    for field in ("id", "versionDigest", "summary", "blocks", "images"):
        assert restored[field] == original[field]
    with sessions(client)() as db:
        extra = json.loads(db.get(FeedItem, key).extra_json)
        assert "_compacted" not in extra and extra["_captures"] == {"src": PAPER}
    http.responses[FEED] = WebFetchResponse(304, {}, b"")
    assert refresh(client)["unchanged"] == 1
    assert http.calls[-1][2] == validators


def test_images_require_an_item_reference_and_do_not_create_library_rows(client):
    http = transport(client)
    cover = PAPER + "/cover"
    figure = PAPER + "/figure"
    http.responses[FEED] = response(rss(f"""
        <item><guid>illustrated</guid><title>Illustrated</title><link>{PAPER}</link>
        <description><![CDATA[<p>Summary</p><img src="{cover}">]]></description></item>
    """, article("other", url=PAPER + "/other")))
    subscribe(client)
    item, other = page(client)["items"]
    assert item["images"][0]["url"] == cover
    path = f"/api/feeds/items/{item['id']}"
    image_path = path + "/image"
    http.calls.clear()
    assert client.post("/api/feeds/items/missing/image", json={"url": cover}).status_code == 404
    other_path = f"/api/feeds/items/{other['id']}/image"
    assert client.post(other_path, json={"url": cover}).status_code == 404
    for url in (PAPER, figure, cover + "?other", "https://other.example.com/cover"):
        assert client.post(image_path, json={"url": url}).status_code == 404
    assert not http.calls
    http.responses[PAPER] = html_response(
        f'<html><main><p>Full text.</p><img src="{figure}"></main></html>'.encode()
    )
    reader = client.post(path + "/reader", json={}).raise_for_status().json()
    assert reader["images"][0]["url"] == figure
    assert [call[0] for call in http.calls] == [PAPER]
    data = png_bytes()
    for url in (cover, figure):
        http.responses[url] = WebFetchResponse(200, {"Content-Type": "image/jpeg"}, data)
        loaded = client.post(image_path, json={"url": url}).raise_for_status()
        assert loaded.content == data and loaded.headers["content-type"] == "image/png"
        assert loaded.headers["cache-control"] == "no-store"
        assert loaded.headers["x-content-type-options"] == "nosniff"
    for body in ("<html>not an image</html>", "<svg><script>bad()</script></svg>"):
        http.responses[cover] = response(body, "image/png")
        assert client.post(image_path, json={"url": cover}).status_code == 422
    http.responses[cover] = WebFetchResponse(302, {"Location": "https://private.example.com/"}, b"")
    assert client.post(image_path, json={"url": cover}).status_code == 422
    assert http.calls[-1][0] == cover
    with sessions(client)() as db:
        for model in (Source, Asset, NotebookNote, WebSnapshot):
            assert db.scalar(select(func.count()).select_from(model)) == 0


def test_reader_and_existing_import_keep_feed_sql_off_the_event_loop(client):
    http = transport(client)
    http.responses[FEED] = response(rss())
    http.responses[PAPER] = html_response(
        b"<html><main><p>Enough text for the article reader and capture.</p></main></html>"
    )
    subscribe(client)
    item, = page(client)["items"]
    key = item["id"]
    client.post(f"/api/feeds/items/{key}/import", json={}).raise_for_status()
    service = feed_service(client)
    engine = sessions(client).kw["bind"]
    sql_threads = set()

    def record_thread(*args):
        sql_threads.add(get_ident())

    async def read_and_import():
        assert not (await service.load_reader(key)).cached
        assert (await service.load_reader(key)).cached
        result = await service.import_item(key, FeedItemImportInput())
        assert result.status == "existing"

    event.listen(engine, "before_cursor_execute", record_thread)
    try:
        asyncio.run(read_and_import())
    finally:
        event.remove(engine, "before_cursor_execute", record_thread)
    assert sql_threads and get_ident() not in sql_threads


def test_reader_is_ephemeral_cached_and_version_checked(client):
    http = transport(client)
    http.responses[FEED] = response(rss())
    subscribe(client)
    item, = page(client)["items"]
    assert not item["hasReaderCache"]
    path = f"/api/feeds/items/{item['id']}/reader"
    body = {"expectedVersion": item["versionDigest"]}
    assert client.post("/api/feeds/items/missing/reader", json={}).status_code == 404
    assert client.post(path, json={"expectedVersion": "stale"}).status_code == 409
    assert len(http.calls) == 1
    final = PAPER + "/complete"
    http.responses[PAPER] = WebFetchResponse(302, {"Location": final}, b"")
    http.responses[final] = html_response(b"""<html><head>
        <title>The full story</title><meta name="author" content="A. Writer"></head>
        <body><main><h1>The story</h1><p>Here is the story.</p>
        <blockquote>An excerpt</blockquote><img src="/photo" alt="Illustration">
        <script>tracking()</script></main></body></html>""")
    first = client.post(path, json=body).raise_for_status()
    data = first.json()
    assert first.headers["cache-control"] == "no-store"
    assert data["itemId"] == item["id"] and not data["cached"]
    assert data["url"] == PAPER and data["finalUrl"] == final
    assert data["title"] == "The full story" and data["byline"] == "A. Writer"
    assert [b["kind"] for b in data["blocks"]] == ["heading", "paragraph", "quote", "image"]
    assert data["wordCount"] == 8 and data["readingMinutes"] == 1
    assert data["blocks"][-1] == data["images"][0]
    assert data["images"][0]["url"] == "https://journal.example.com/photo"
    assert "tracking" not in first.text
    assert [call[0] for call in http.calls] == [FEED, PAPER, final]
    assert refresh(client)["updated"] == 0
    listed, = page(client)["items"]
    assert listed == {**item, "hasReaderCache": True}
    assert client.post(path, json={"expectedVersion": "stale"}).status_code == 409
    cached = client.post(path, json=body).raise_for_status()
    assert cached.headers["cache-control"] == "no-store"
    assert cached.json() == {**data, "cached": True}
    assert len(http.calls) == 4
    with sessions(client)() as db:
        assert "_reader" in json.loads(db.get(FeedItem, item["id"]).extra_json)
        for model in (Source, Asset, NotebookNote, WebSnapshot):
            assert db.scalar(select(func.count()).select_from(model)) == 0
    http.responses[FEED] = response(rss(article(title="Revised")))
    assert refresh(client)["updated"] == 1
    assert not page(client)["items"][0]["hasReaderCache"]
    assert client.post(path, json=body).status_code == 409


def test_reader_reports_truncation_when_block_budget_is_reached(client):
    http = transport(client)
    http.responses[FEED] = response(rss())
    subscribe(client)
    item, = page(client)["items"]
    paragraphs = b"<p>Short paragraph</p>" * (feed_adapters.MAX_READER_BLOCKS + 1)
    http.responses[PAPER] = html_response(b"<html><main>" + paragraphs + b"</main></html>")
    result = client.post(f"/api/feeds/items/{item['id']}/reader", json={}).raise_for_status()
    assert result.json()["truncated"]
    assert len(result.json()["blocks"]) == feed_adapters.MAX_READER_BLOCKS


def test_reader_rejects_binary_and_private_redirects_without_caching(client):
    http = transport(client)
    http.responses[FEED] = response(rss())
    subscribe(client)
    item, = page(client)["items"]
    path = f"/api/feeds/items/{item['id']}/reader"
    http.responses[PAPER] = response("%PDF-1.7", "application/pdf")
    failed = client.post(path, json={})
    assert failed.status_code == 422 and "not a readable web page" in failed.json()["detail"]
    http.responses[PAPER] = WebFetchResponse(302, {"Location": "https://private.example.com/"}, b"")
    assert client.post(path, json={}).status_code == 422
    assert [call[0] for call in http.calls] == [FEED, PAPER, PAPER]
    assert not page(client)["items"][0]["hasReaderCache"]


@pytest.mark.parametrize("deleted", [True, False])
def test_reader_rechecks_item_after_network(client, monkeypatch, deleted):
    http = transport(client)
    http.responses[FEED] = response(rss())
    subscribe(client)
    item, = page(client)["items"]

    def fetch(*args, **kwargs):
        with sessions(client).begin() as db:
            record = db.get(FeedItem, item["id"])
            if deleted:
                db.delete(record)
            else:
                record.version_digest = "new-version"
        return html_response(b"<html><main><p>Available when requested.</p></main></html>")

    monkeypatch.setattr(http, "fetch", fetch)
    result = client.post(f"/api/feeds/items/{item['id']}/reader", json={})
    if deleted:
        assert result.status_code == 200 and page(client)["items"] == []
    else:
        assert result.status_code == 409 and not page(client)["items"][0]["hasReaderCache"]


def test_import_captures_once_files_inbox_and_tracks_trash_visibility(client, monkeypatch):
    http = transport(client)
    http.responses[FEED] = response(rss())
    http.responses[PAPER] = html_response(
        b"<html><title>Landing page</title><body><p>Original publication with "
        b"a useful body of evidence to read at leisure.</p></body></html>"
    )
    subscribe(client)
    item, = page(client)["items"]
    path = f"/api/feeds/items/{item['id']}/import"
    calls = []
    real_capture = WebCaptureService.capture

    async def capture(self, payload, *, internal_capture_id=None):
        calls.append((payload, internal_capture_id))
        return await real_capture(self, payload, internal_capture_id=internal_capture_id)

    monkeypatch.setattr(WebCaptureService, "capture", capture)
    assert client.post(path, json={"expectedVersion": "stale"}).status_code == 409
    assert not calls
    body = {"expectedVersion": item["versionDigest"]}
    result = client.post(path, json=body).raise_for_status().json()
    assert result["status"] == "imported"
    source_id = result["sourceId"]
    digest = sha256(f"{item['id']}:None".encode()).hexdigest()[:48]
    payload, receipt = calls[0]
    assert payload.client_capture_id is None and receipt == "feed:" + digest
    assert payload.url == PAPER and payload.knowledge_base_id is None
    assert payload.title == item["title"]
    assert client.post("/api/captures/web", json={
        "url": PAPER, "clientCaptureId": receipt,
    }).status_code == 422
    assert client.post(path, json=body).json()["status"] == "existing"
    assert page(client)["counts"]["unread"] == 0
    assert page(client, tab="all")["items"][0]["libraryMatches"][0]["inInbox"]
    base = library(client, "Research")
    body["knowledgeBaseId"] = base
    filed = client.post(path, json=body).raise_for_status().json()
    assert filed["sourceId"] == source_id and filed["status"] == "filed"
    assert client.post(path, json=body).json()["status"] == "existing"
    assert len(calls) == 1
    matches = page(client, tab="all")["items"][0]["libraryMatches"]
    assert matches == [{
        "sourceId": source_id, "knowledgeBaseId": base, "libraryTitle": "Research",
        "inInbox": False,
    }]
    with sessions(client)() as db:
        assert db.get(Source, source_id).origin_json is None
        assert db.scalar(select(func.count()).select_from(WebSnapshot)) == 1
    handoff = client.post("/api/feeds/items/ask", json={
        "itemIds": [item["id"]], "knowledgeBaseId": base,
    }).raise_for_status().json()
    assert handoff["sourceIds"] == [source_id] and handoff["urls"] == [PAPER]
    assert handoff["prompt"] == "Summarize this article and highlight its key findings."
    assert item["title"] not in handoff["prompt"] and PAPER not in handoff["prompt"]
    assert item["title"] in handoff["feedContext"]
    assert PAPER.replace("://", "∶//") in handoff["feedContext"]
    client.post(f"/api/sources/{source_id}/trash").raise_for_status()
    assert page(client, tab="all")["items"][0]["libraryMatches"] == []
    assert client.post(path, json={}).status_code == 409


def test_opml_is_local_deduplicated_and_safe(client):
    xml = f"""<opml version="2.0"><body><outline text="Group">
      <outline xmlUrl="{FEED}" text="Arts &amp; Sciences"/>
      <outline xmlUrl="{FEED}#again"/><outline xmlUrl="file:///no"/>
    </outline></body></opml>"""
    result = client.post("/api/feeds/opml/import", json={"xml": xml}).raise_for_status().json()
    assert (result["added"], result["existing"], result["skipped"]) == (1, 1, 1)
    assert not transport(client).calls
    assert not refresh(client, dueOnly=True)["results"]
    sub, = client.get("/api/feeds").json()
    assert sub["refreshIntervalMinutes"] == 0 and sub["category"] == "articles"
    exported = client.get("/api/feeds/opml/export")
    assert exported.headers["content-type"].startswith("application/xml")
    assert parse_opml(exported.text) == [
        {"url": FEED, "title": "Arts & Sciences", "group_name": "Group"},
    ]
    repeated = client.post("/api/feeds/opml/import", json={"xml": exported.text}).json()
    assert repeated["added"] == 0 and repeated["existing"] == 1
    assert client.post("/api/feeds/opml/import", json={
        "xml": "<!DOCTYPE opml><opml><body/></opml>",
    }).status_code == 422
    transport(client).responses[FEED] = response(rss())
    assert refresh(client)["added"] == 1


def test_scheduled_opml_import_counts_only_unread_initial_items(client):
    xml = f'<opml><body><outline text="Scheduled" xmlUrl="{FEED}"/></body></opml>'
    client.post("/api/feeds/opml/import", json={
        "xml": xml, "refreshIntervalMinutes": 60,
    }).raise_for_status()
    assert not transport(client).calls
    transport(client).responses[FEED] = response(rss(*(
        article(str(i), url=f"{PAPER}/{i}") for i in range(55)
    )))
    result = refresh(client, dueOnly=True)
    assert result["added"] == 55
    assert result["newUnread"] == result["results"][0]["newUnread"] == 50
    assert refresh(client)["newUnread"] == 0


def test_initial_polls_publish_in_subscription_order_despite_reversed_fetches(client, monkeypatch):
    other = "https://other.example.com/feed"
    xml = (
        f'<opml><body><outline xmlUrl="{FEED}" text="First"/>'
        f'<outline xmlUrl="{other}" text="Second"/></body></opml>'
    )
    client.post("/api/feeds/opml/import", json={
        "xml": xml, "refreshIntervalMinutes": 60,
    }).raise_for_status()
    # Tie creation times to exercise the subscription ID tie-breaker.
    with sessions(client).begin() as db:
        first, second = db.scalars(select(FeedSubscription).order_by(FeedSubscription.id))
        first.created_at = second.created_at = utc_now()
        first_url = json.loads(first.config_json)["url"]
        second_url = json.loads(second.config_json)["url"]
    http = transport(client)
    shared = article("shared")
    recent = [article(str(i), url=f"{PAPER}/{i}") for i in range(50)]
    http.responses[first_url] = response(rss(*recent, shared))
    http.responses[second_url] = response(rss(shared))
    adapter = feed_adapters.ADAPTERS["rss_atom"]
    fetch = adapter.fetch
    second_fetched = Event()

    def reversed_fetch(config, http, *, discover):
        result = fetch(config, http, discover=discover)
        if config["url"] == first_url:
            assert second_fetched.wait(timeout=5)
        else:
            second_fetched.set()
        return result

    monkeypatch.setattr(adapter, "fetch", reversed_fetch)
    batch = refresh(client, dueOnly=True)
    assert [row["subscriptionId"] for row in batch["results"]] == [first.id, second.id]
    assert batch["added"] == 51 and batch["newUnread"] == 50
    item, = page(client, tab="all", subscriptionId=second.id)["items"]
    assert item["url"] == PAPER and item["state"] == "read"


def test_paired_readers_never_receive_polling_urls_in_new_or_stored_items(client):
    http = transport(client)
    requested = FEED + "?token=original"
    previous = FEED + "/previous?token=prior"
    effective = FEED + "/current?token=redirected"
    public = FEED + "?article=1"
    older = article("old", url=PAPER + "/old")
    http.responses[FEED] = WebFetchResponse(302, {"Location": previous}, b"")
    http.responses[FEED + "/previous"] = response(rss(older))
    subscription = subscribe(client, request(requested))
    assert subscription["finalUrl"] == previous
    http.responses[FEED + "/previous"] = WebFetchResponse(302, {"Location": effective}, b"")
    http.responses[FEED + "/current"] = response(rss(f"""
      <item><guid>new</guid><title>Notes</title><link>{PAPER}</link>
        <description><![CDATA[<p><a href="#note">Note</a> <a href="{public}">More</a></p>
          <img src="{requested}#cover"><img src="{previous}"><img src="{PAPER}/cover">
        ]]></description>
        <enclosure url="{effective}#audio" type="audio/mpeg"/>
        <enclosure url="{PAPER}/recording" type="audio/mpeg"/>
      </item>""", older))
    assert refresh(client)["added"] == 1
    assert client.get("/api/feeds").json()[0]["finalUrl"] == effective
    with sessions(client).begin() as db:
        fresh = db.scalar(select(FeedItem).where(FeedItem.url == PAPER))
        assert "token=" not in fresh.extra_json
        old = db.scalar(select(FeedItem).where(FeedItem.url == PAPER + "/old"))
        old_id = old.id
        # Simulate a row saved before resource filtering was introduced.
        old.extra_json = json.dumps({
            "_blocks": [{"kind": "paragraph", "text": "Note More", "links": [
                {"text": "Note", "url": effective},
                {"text": "Note", "url": requested + "#note"},
                {"text": "More", "url": public},
            ]}],
            "_images": [
                {"kind": "image", "url": effective + "#cover"},
                {"kind": "image", "url": PAPER + "/cover"},
            ],
            "_media": [
                {"kind": "audio", "url": requested},
                {"kind": "audio", "url": PAPER + "/recording"},
            ],
        })
    pair_reader(client)
    items = page(client, subscriptionId=subscription["id"])["items"]
    assert len(items) == 2
    assert "token=" not in json.dumps(items)
    for item in items:
        paragraph, *inline_images = item["blocks"]
        assert paragraph["kind"] == "paragraph" and paragraph["text"] == "Note More"
        assert paragraph["links"] == [{"text": "More", "url": public}]
        # Legacy rows stored images separately. New rows also retain their inline position.
        assert inline_images == ([] if item["id"] == old_id else item["images"])
        assert [image["url"] for image in item["images"]] == [PAPER + "/cover"]
        assert [media["url"] for media in item["media"]] == [PAPER + "/recording"]
    with sessions(client)() as db:
        assert effective in db.get(FeedItem, old_id).extra_json


def test_paired_readers_cannot_trigger_feed_actions(client):
    private = FEED + "/secret-path?token=private-token"
    transport(client).responses[private.partition("?")[0]] = response(rss())
    subscribe(client, request(private))
    desktop, = client.get("/api/feeds").json()
    assert desktop["config"]["url"] == desktop["finalUrl"] == private
    transport(client).calls.clear()
    client.headers.pop("X-Gunther-Workspace-Id")
    assert client.post("/api/feeds/preview", json=request()).status_code == 400
    pair_reader(client)
    for path in ("/api/feeds", "/api/feeds/items"):
        assert client.get(path).status_code == 200
    public, = client.get("/api/feeds").json()
    assert public["config"] == {} and public["finalUrl"] is None
    assert "secret-path" not in json.dumps(public) and "private-token" not in json.dumps(public)
    assert client.get("/api/feeds/opml/export").status_code == 403
    assert client.get("/api/feeds/bridge").status_code == 403
    assert client.put("/api/feeds/bridge", json={"url": ""}).status_code == 403
    for path, body in [
        ("", request()), ("/preview", request()), ("/refresh", None),
        ("/bridge/test", {}), ("/items/item/reader", {}),
        ("/items/item/image", {"url": PAPER + "/cover"}),
        ("/items/state", {"itemIds": ["item"], "state": "read"}),
        ("/items/item/import", {}), ("/items/ask", {"itemIds": ["item"]}),
        ("/opml/import", {"xml": "<opml><body/></opml>"}),
    ]:
        assert client.post("/api/feeds" + path, json=body).status_code == 403
    assert client.patch("/api/feeds/any", json={"enabled": False}).status_code == 403
    assert client.delete("/api/feeds/any").status_code == 403
    assert not transport(client).calls


def test_bookmark_survives_unsubscribing_last_stream(client):
    transport(client).responses[FEED] = response(rss(article(), article("b", url=PAPER + "/b")))
    sub = subscribe(client)
    saved, other = page(client)["items"]
    edit(client, [saved["id"]], state="dismissed", bookmarked=True)
    client.delete("/api/feeds/" + sub["id"]).raise_for_status()
    retained, = page(client, tab="saved")["items"]
    assert retained["id"] == saved["id"] and not retained["sources"]
    with sessions(client)() as db:
        assert db.get(FeedItem, other["id"]) is None
    assert edit(client, [saved["id"]], bookmarked=False) == {"updated": 1}
    with sessions(client)() as db:
        assert db.get(FeedItem, saved["id"]) is None
        assert db.scalar(select(FeedItemKey).where(FeedItemKey.item_id == saved["id"])) is None


@pytest.mark.parametrize("action", ["pause", "remove"])
def test_queued_refresh_rechecks_subscription_before_network(client, action):
    http = transport(client)
    http.responses[FEED] = response(rss())
    sub = subscribe(client)
    with sessions(client)() as db:
        queued = db.get(FeedSubscription, sub["id"])
    path = "/api/feeds/" + sub["id"]
    if action == "pause":
        client.patch(path, json={"enabled": False}).raise_for_status()
    else:
        client.delete(path).raise_for_status()
    service = feed_service(client)
    http.calls.clear()
    result, _, _ = service._refresh(queued)
    assert result.status == "unchanged" and not http.calls


def test_published_order_cursor_and_partial_date_revisions(client):
    http = transport(client)

    def issue(date):
        return response(rss(
            article("first", url=PAPER + "/first", extra=f"<pubDate>{date}</pubDate>"),
            article("second", url=PAPER + "/second", extra="<pubDate>2024-01-02</pubDate>"),
            article("third", url=PAPER + "/third", extra="<pubDate>2024-01-02</pubDate>"),
            article("undated", url=PAPER + "/undated"),
        ))

    http.responses[FEED] = issue("2024-01-01")
    subscribe(client)
    http.responses[FEED] = issue("2024 Jan")
    assert refresh(client)["failed"] == 0
    first = page(client, limit=2)
    second = page(client, limit=2, cursor=first["nextCursor"])
    items = first["items"] + second["items"]
    assert [item["url"].rsplit("/", 1)[1] for item in items] == [
        "undated", "second", "third", "first",
    ]
    assert items[-1]["publishedAt"].startswith("2024-01-01")
    assert second["nextCursor"] is None


def test_conflicting_identifiers_never_rewrite_another_publishers_article(client):
    http = transport(client)
    other = FEED + "-other"
    http.responses[FEED] = response(rss(article(
        title="Original", extra="<dc:identifier>10.1111/original</dc:identifier>",
    )))
    subscribe(client)
    original, = page(client)["items"]
    edit(client, [original["id"]], state="read", bookmarked=True)
    http.responses[other] = response(rss(article(
        title="Different", extra="<dc:identifier>10.1111/other</dc:identifier>",
    )))
    sub = subscribe(client, request(other))
    assert refresh(client, subscriptionId=sub["id"])["added"] == 0
    different, = page(client)["items"]
    assert different["id"] != original["id"] and different["title"] == "Different"
    assert not different["bookmarked"]
    preserved, = page(client, tab="saved")["items"]
    assert preserved["title"] == "Original" and preserved["identifiers"] == ["doi:10.1111/original"]


def test_candidate_lookup_fits_sqlite_999_variable_limit_for_500_entries(client):
    transport(client).responses[FEED] = response(rss(article("0", url=PAPER + "/0")))
    sub = subscribe(client)
    observations = []
    for index in range(500):
        entry = feed_adapters.FeedEntry(guid=str(index), url=f"{PAPER}/{index}", title="Article")
        observations.append((entry, feeds._identity(entry)))
    with sessions(client)() as db:
        connection = db.connection().connection.driver_connection
        previous = connection.setlimit(sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER, 999)
        try:
            items, owners, _, keys, links = feeds._load_candidates(db, sub["id"], observations)
        finally:
            connection.setlimit(sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER, previous)
        item_id, = items
        assert owners[item_id] == sub["id"]
        assert links["0"] == keys["url:" + PAPER + "/0"] == item_id


def test_bounded_aliases_survive_repeated_identifier_heavy_poll(client):
    identifiers = "".join(
        f"<dc:identifier>10.1234/{number}</dc:identifier>" for number in range(500)
    )
    transport(client).responses[FEED] = response(rss(article(extra=identifiers)))
    subscribe(client)
    assert refresh(client)["added"] == 0
    item, = page(client)["items"]
    assert len(item["identifiers"]) < feeds.MAX_ALIASES
    with sessions(client)() as db:
        assert db.scalar(select(func.count()).select_from(FeedItemKey)) <= feeds.MAX_ALIASES


def atom_with_pdf(landing, pdf, title):
    return response(f"""<feed xmlns="http://www.w3.org/2005/Atom">
      <title>Research</title><entry><id>{landing}</id><title>{title}</title>
      <link href="{landing}"/><link title="pdf" type="application/pdf" href="{pdf}"/>
      </entry></feed>""")


def test_shared_pdf_link_does_not_merge_different_articles(client):
    http = transport(client)
    pdf = "https://arxiv.org/pdf/2401.01234.pdf"
    http.responses[FEED] = atom_with_pdf(PAPER, pdf, "One")
    http.responses[FEED + "-b"] = atom_with_pdf(PAPER + "/two", pdf, "Two")
    subscribe(client)
    subscribe(client, request(FEED + "-b"))
    assert {item["title"] for item in page(client)["items"]} == {"One", "Two"}


def test_reopen_uses_saved_identity_for_old_versions_and_only_current_capture_receipts(client):
    base, sources = library_with_notes(client, notes={
        "Replacement": "New report", "PDF": "Captured attachment", "Old": "Original paper",
    })
    other = library(client, "Other")
    replacement, attachment, old = sources["Replacement"], sources["PDF"], sources["Old"]
    new_url, pdf = PAPER + "/new", PAPER + "/file.pdf"
    with sessions(client).begin() as db:
        saved_web_snapshot(db, replacement, new_url, new_url)
        saved_web_snapshot(db, attachment, pdf, pdf)
        db.add(SourcePaper(
            source_id=old, revision_id=db.get(SourceIndexHead, old).revision_id,
            title="Original", doi="10.1234/original",
        ))
        db.add(FeedItem(
            id="reused", url=new_url, canonical_url=new_url, title="Replacement",
            version_digest="new",
        ))
        db.add(FeedItem(
            id="receipt", url=PAPER, canonical_url=PAPER, title="Article", version_digest="new",
            extra_json=json.dumps({"_captures": {attachment: pdf, replacement: pdf}}),
        ))
    citation = web_hit("Original", PAPER).citation.model_copy(update={
        "kind": "feed", "feed_item_id": "reused", "source_metadata": {"feedVersion": "old"},
    })
    saved_paper = citation.model_copy(update={"work_identifier": "doi:10.1234/original"})
    hit = SearchedHitOut(
        kind="feed", title="Report", url=None, source_id=None, locator="", snippet="Report",
        query="report", kept=True, feed_item_id="reused", feed_version="old",
    )
    live = hit.model_copy(update={"feed_version": "new"})
    prior = hit.model_copy(update={"feed_item_id": "receipt"})
    receipt = prior.model_copy(update={"feed_version": "new"})
    legacy = prior.model_copy(update={"feed_version": None})
    items = [citation, saved_paper, hit, live, prior, receipt, legacy]
    with sessions(client)() as db:
        annotate_library_sources(db, base, iter(items))
        assert [item.library_source_id for item in items] == [
            None, old, None, replacement, None, attachment, attachment,
        ]
        assert receipt.url is None and pdf not in receipt.model_dump_json()
        annotate_library_sources(db, other, items)
        assert all(item.library_source_id is None for item in items)


def test_ask_and_feeds_veto_a_landing_url_with_conflicting_paper_metadata(client):
    base, sources = library_with_notes(client, notes={"Captured": "A different paper"})
    source = sources["Captured"]
    with sessions(client).begin() as db:
        saved_web_snapshot(db, source, PAPER, PAPER)
        db.add(SourcePaper(
            source_id=source, revision_id=db.get(SourceIndexHead, source).revision_id,
            title="Captured", doi="10.1234/other",
        ))
        item = FeedItem(
            id="original", title="Report", url=PAPER, canonical_url=PAPER, version_digest="v1",
        )
        db.add(item)
        db.flush()
        db.add(FeedItemKey(item_id=item.id, key="doi:10.1234/original"))
    citation = web_hit("Report", PAPER).citation.model_copy(update={
        "kind": "feed", "feed_item_id": "original", "source_metadata": {"feedVersion": "v1"},
    })
    with sessions(client)() as db:
        assert feeds._matches(db, [db.get(FeedItem, "original")]) == {"original": []}
        annotate_library_sources(db, base, [citation])
        assert citation.library_source_id is None


def test_title_refresh_during_pdf_import_keeps_receipt_and_leaves_revision_unread(
    client, monkeypatch,
):
    http = transport(client)
    pdf = "https://files.example.com/document.pdf"
    http.responses[FEED] = atom_with_pdf(PAPER, pdf, "Initial title")
    http.responses[pdf] = WebFetchResponse(
        200, {"Content-Type": "application/pdf"}, pdf_bytes("Published work."),
    )
    subscribe(client)
    original, = page(client)["items"]
    path = f"/api/feeds/items/{original['id']}/import"
    fetch = http.fetch

    def refresh_during_download(target, **options):
        if target.url == pdf:
            http.responses[FEED] = atom_with_pdf(PAPER, pdf, "Revised title")
            assert feed_service(client).refresh_subscriptions().updated == 1
        return fetch(target, **options)

    monkeypatch.setattr(http, "fetch", refresh_during_download)
    saved = client.post(path, json={
        "expectedVersion": original["versionDigest"],
    }).raise_for_status().json()
    assert saved["status"] == "imported"
    current, = page(client)["items"]
    assert current["id"] == original["id"] and current["title"] == "Revised title"
    assert current["versionDigest"] != original["versionDigest"] and current["state"] == "unread"
    assert current["libraryMatches"][0]["sourceId"] == saved["sourceId"]
    with sessions(client)() as db:
        extra = json.loads(db.get(FeedItem, current["id"]).extra_json)
        assert extra["_captures"] == {saved["sourceId"]: pdf}
    again = client.post(path, json={
        "expectedVersion": current["versionDigest"],
    }).raise_for_status().json()
    assert again["status"] == "existing" and again["sourceId"] == saved["sourceId"]
    assert [url for url, _, _ in http.calls].count(pdf) == 1


@pytest.mark.parametrize("blocked", [False, True])
def test_import_prefers_pdf_preserves_feed_title_and_falls_back_cleanly(client, blocked):
    http = transport(client)
    title = "A descriptive paper title " * 9
    pdf = PAPER + "/document.pdf"
    http.responses[FEED] = atom_with_pdf(PAPER, pdf, title)
    http.responses[pdf] = (
        WebFetchResponse(403, {}, b"") if blocked else
        WebFetchResponse(200, {"Content-Type": "application/pdf"}, pdf_bytes("Published work."))
    )
    http.responses[PAPER] = html_response(
        b"<html><title>Landing</title><body><p>The paper and its publication.</p></body></html>"
    )
    subscribe(client)
    item, = page(client)["items"]
    path = f"/api/feeds/items/{item['id']}/import"
    saved = client.post(path, json={}).raise_for_status().json()
    assert saved["status"] == "imported"
    assert [url for url, _, _ in http.calls] == [FEED, pdf] + ([PAPER] if blocked else [])
    if blocked:
        assert saved["note"] == PDF_FALLBACK_NOTE
    with sessions(client)() as db:
        source = db.get(Source, saved["sourceId"])
        assert source.title == item["title"][:160].strip()
        assert source.origin_json is None
        assert source.web_snapshot.original_url == (PAPER if blocked else pdf)
    assert refresh(client)["failed"] == 0
    listed, = page(client, tab="all")["items"]
    assert listed["libraryMatches"][0]["sourceId"] == saved["sourceId"]
    assert "_captures" not in listed["extra"]
    assert client.post(path, json={}).json()["status"] == "existing"


def test_redirect_reuse_is_existing_and_stays_linked_after_reload(client):
    target = library(client, "Library")
    http = transport(client)
    landing = PAPER + "/landing"
    http.responses[landing] = html_response(
        b"<html><title>Publication</title><body><p>A full article on the topic.</p></body></html>"
    )
    existing = client.post("/api/captures/web", json={
        "url": landing, "knowledgeBaseId": target,
    }).raise_for_status().json()["importResult"]["source"]["id"]
    http.responses[FEED] = response(rss())
    http.responses[PAPER] = WebFetchResponse(302, {"Location": landing}, b"")
    subscribe(client)
    item, = page(client)["items"]
    path = f"/api/feeds/items/{item['id']}/import"
    for _ in range(2):
        result = client.post(path, json={"knowledgeBaseId": target}).raise_for_status().json()
        assert result["sourceId"] == existing and result["status"] == "existing"
    assert page(client, tab="all")["items"][0]["libraryMatches"][0]["sourceId"] == existing
    assert [call[0] for call in http.calls].count(PAPER) == 1


def test_ask_preserves_question_quotes_publisher_data_and_selects_one_source(client, monkeypatch):
    http = transport(client)
    http.responses[FEED] = response(rss(
        article(title='Quoted "title" https://unselected.example.com/action'),
        article("b", url=PAPER + "/b", title="Other"),
    ))
    subscribe(client)
    items = page(client)["items"]

    def matches(session, rows):
        return {
            item.id: [
                {"source_id": sid, "knowledge_base_id": "library"} for sid in ("first", "second")
            ] for item in rows
        }

    monkeypatch.setattr(feeds, "_matches", matches)
    ids = [item["id"] for item in items]
    result = client.post("/api/feeds/items/ask", json={"itemIds": ids}).raise_for_status().json()
    assert result["sourceIds"] == ["first"]
    assert result["prompt"] == "Summarize these articles and compare their main findings."
    assert "https://unselected" not in result["prompt"]
    assert "https://unselected" not in result["feedContext"]
    assert json.loads(result["feedContext"])[0]["title"].startswith('Quoted "title"')
    question = "Compare their methods."
    custom = client.post("/api/feeds/items/ask", json={"itemIds": ids, "prompt": question}).json()
    assert custom["prompt"] == question
    assert json.loads(custom["feedContext"])[0]["title"].startswith('Quoted "title"')
