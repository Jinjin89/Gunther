"""Exercise the public feed API against a pinned, offline HTTP transport."""

import json
from datetime import timedelta
from hashlib import sha256
from urllib.parse import parse_qs, urlsplit

import pytest
from sqlalchemy import event, func, select
from test_asset_capture import pdf_bytes
from test_device_pairing import create_pairing, exchange_pairing
from test_search_meaning import SIDECAR, library, make_client
from test_web_capture import PUBLIC_IP, FakeResolver, html_response

from gunther import feed_adapters, feeds, home_service
from gunther.feed_adapters import ACCEPT, FeedHttp, parse_opml
from gunther.feeds import FeedService
from gunther.models import (
    FeedEntry,
    FeedItem,
    FeedItemKey,
    FeedSubscription,
    Source,
    WebSnapshot,
    utc_now,
)
from gunther.online_search import DisabledOnlineSearch
from gunther.schemas import WebSearchOut, WebSearchSourceOut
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

    def fetch(self, target, *, timeout_seconds, accept=None, headers=None):
        assert target.address == PUBLIC_IP
        assert timeout_seconds > 0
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
    assert page(client)["counts"] == {"all": 2, "saved": 1, "unread": 1}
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
             "content_html": "<p>Hello</p><img src='https://tracker.example.com'>"},
            {"id": "two", "url": "/two", "content_text": "X" * 6000},
            None, {"id": "bad", "url": "javascript:alert(1)"},
        ],
    }), "application/feed+json")
    result = subscribe(client)
    assert result["skippedEntriesCount"] == 2
    two, one = page(client)["items"]
    assert one["url"] == PAPER and one["authors"] == ["A. Person"]
    assert one["publishedAt"] == "2024-03-13T01:00:00Z"
    assert one["summary"] == "Hello"
    assert len(two["summary"]) == 4000


def test_rss_body_wins_over_misleading_html_media_type(client):
    transport(client).responses[FEED] = response(rss(), "text/html")
    assert subscribe(client)["unreadCount"] == 1
    assert page(client)["items"][0]["url"] == PAPER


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
    assert [call[0] for call in http.calls] == [FEED, site]
    assert client.post("/api/feeds", json=request()).status_code == 422
    assert client.get("/api/feeds").json() == []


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
    assert refresh(client)["failed"] == 1 and len(http.calls) == count
    assert page(client)["counts"]["unread"] == 1


def test_initial_cap_stable_cursor_filter_counts_and_query_budget(client):
    transport(client).responses[FEED] = response(rss(*(
        article(str(i), url=f"{PAPER}/{i}", title=f"Group {i % 2} paper {i}")
        for i in range(60)
    )))
    base = library(client, "Readers")
    sub = subscribe(client, {**request(), "knowledgeBaseId": base})
    assert sub["unreadCount"] == 50 and sub["libraryTitle"] == "Readers"
    assert refresh(client)["added"] == 0
    assert page(client)["counts"] == {"unread": 50, "all": 60, "saved": 0}
    first = page(client, knowledgeBaseId=base, q="Group 1", limit=10)
    after = page(client, knowledgeBaseId=base, q="Group 1", limit=20, cursor=first["nextCursor"])
    together = first["items"] + after["items"]
    assert len({i["id"] for i in together}) == 25
    assert first["counts"] == after["counts"] == {"all": 30, "saved": 0, "unread": 25}
    assert after["nextCursor"] is None and page(client, q="%")["items"] == []
    state = client.app.state
    service = FeedService(
        state.knowledge_service, None,
        FeedHttp(PublicWebUrlPolicy(state.web_capture_resolver), transport(client)),
    )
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


def test_pruning_keeps_recurring_read_unread_bookmarks_and_other_subscriptions(client):
    http = transport(client)
    http.responses[FEED] = response(rss(*(
        article(str(i), url=f"{PAPER}/{i}") for i in range(5)
    )))
    first = subscribe(client)
    items = page(client)["items"]
    edit(client, [item["id"] for item in items[:4]], state="read")
    edit(client, [items[2]["id"]], bookmarked=True)
    other = FEED + "-second"
    http.responses[other] = response(rss(article("elsewhere", url=items[1]["url"])))
    subscribe(client, request(other))
    with sessions(client).begin() as db:
        for item in db.scalars(select(FeedItem)):
            item.last_seen_at = utc_now() - timedelta(days=15)
    http.responses[FEED] = response(rss(
        article("0", url=items[0]["url"]), article("pinned", url=items[0]["url"]),
    ))
    assert refresh(client, subscriptionId=first["id"])["failed"] == 0
    assert refresh(client, subscriptionId=first["id"])["added"] == 0
    assert page(client, tab="all", subscriptionId=first["id"])["counts"] == {
        "unread": 1, "saved": 1, "all": 3,
    }
    assert page(client, tab="all")["counts"]["all"] == 4
    with sessions(client)() as db:
        assert db.get(FeedItem, items[0]["id"]).state == "read"
        assert db.get(FeedItem, items[3]["id"]) is None


def test_old_dismissals_keep_their_guid_until_absent_for_two_weeks(client):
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
    assert refresh(client)["added"] == 0
    transport(client).responses[FEED] = response(rss(article(title="Back again")))
    assert refresh(client)["added"] == 0
    assert page(client)["counts"] == {"unread": 0, "saved": 1, "all": 0}
    with sessions(client)() as db:
        hidden = db.get(FeedItem, dismissed["id"])
        assert hidden.summary == "" and hidden.state == "dismissed"
        assert db.get(FeedEntry, (sub["id"], "g")).item_id == hidden.id
        assert db.get(FeedItem, saved["id"]).summary == "Summary second"
    with sessions(client).begin() as db:
        db.get(FeedItem, dismissed["id"]).last_seen_at = utc_now() - timedelta(days=15)
    transport(client).responses[FEED] = response("<rss><channel/></rss>")
    assert refresh(client)["failed"] == 0
    with sessions(client)() as db:
        assert db.get(FeedItem, dismissed["id"]) is None
        assert db.get(FeedItem, saved["id"]).bookmarked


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
    assert handoff["prompt"].startswith("Summarize this article and highlight its key findings.")
    assert item["title"] in handoff["prompt"] and PAPER in handoff["prompt"]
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
    exported = client.get("/api/feeds/opml/export")
    assert exported.headers["content-type"].startswith("application/xml")
    assert parse_opml(exported.text) == [{"url": FEED, "title": "Arts & Sciences"}]
    repeated = client.post("/api/feeds/opml/import", json={"xml": exported.text}).json()
    assert repeated["added"] == 0 and repeated["existing"] == 1
    assert client.post("/api/feeds/opml/import", json={
        "xml": "<!DOCTYPE opml><opml><body/></opml>",
    }).status_code == 422
    transport(client).responses[FEED] = response(rss())
    assert refresh(client)["added"] == 1


def test_paired_readers_cannot_trigger_feed_actions(client):
    private = FEED + "/secret-path?token=private-token"
    transport(client).responses[private.partition("?")[0]] = response(rss())
    subscribe(client, request(private))
    desktop, = client.get("/api/feeds").json()
    assert desktop["config"]["url"] == desktop["finalUrl"] == private
    transport(client).calls.clear()
    client.headers.pop("X-Gunther-Workspace-Id")
    assert client.post("/api/feeds/preview", json=request()).status_code == 400
    client.headers.pop("X-Gunther-Token")
    credentials = exchange_pairing(client, create_pairing(client))
    client.headers.update({
        "Authorization": "Bearer " + credentials["accessToken"],
        "X-Gunther-Workspace-Id": credentials["workspaceId"],
    })
    for path in ("/api/feeds", "/api/feeds/items"):
        assert client.get(path).status_code == 200
    public, = client.get("/api/feeds").json()
    assert public["config"] == {} and public["finalUrl"] is None
    assert "secret-path" not in json.dumps(public) and "private-token" not in json.dumps(public)
    assert client.get("/api/feeds/opml/export").status_code == 403
    for path, body in [
        ("", request()), ("/preview", request()), ("/refresh", None),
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
    edit(client, [saved["id"]], bookmarked=True)
    client.delete("/api/feeds/" + sub["id"]).raise_for_status()
    retained, = page(client, tab="saved")["items"]
    assert retained["id"] == saved["id"] and not retained["sources"]
    with sessions(client)() as db:
        assert db.get(FeedItem, other["id"]) is None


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
    state = client.app.state
    service = FeedService(
        state.knowledge_service, None,
        FeedHttp(PublicWebUrlPolicy(state.web_capture_resolver), http),
    )
    http.calls.clear()
    result, _ = service._refresh(queued)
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
    assert result["prompt"].startswith("Summarize these articles and compare their main findings.")
    assert "https://unselected" not in result["prompt"]
    assert "External article references" in result["prompt"]
    assert json.loads(result["prompt"].splitlines()[-2])["title"].startswith('Quoted "title"')
    question = "Compare their methods."
    custom = client.post("/api/feeds/items/ask", json={"itemIds": ids, "prompt": question}).json()
    assert custom["prompt"].splitlines()[0] == question
