"""Feeds v4 tests: migration 44, groups, full config editing, retry_kind, trending, safe Ask."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from sqlalchemy import inspect, select
from test_feeds import (
    FEED,
    PAPER,
    article,
    page,
    pair_reader,
    refresh,
    request,
    response,
    rss,
    sessions,
    subscribe,
    transport,
)
from test_feeds import (
    client as client,
)
from test_search_meaning import library
from test_web_capture import html_response

from gunther import feed_adapters
from gunther.database import Base, create_database_engine, create_session_factory
from gunther.feed_adapters import FeedEntry, FeedRateLimitError, FetchResult
from gunther.feeds import _fetch_reader
from gunther.migrations import (
    LATEST_SCHEMA_VERSION,
    MIGRATIONS,
    get_schema_version,
    run_migrations,
)
from gunther.models import (
    FeedEntry as Entry,
)
from gunther.models import (
    FeedItem,
    FeedSubscription,
)
from gunther.schemas import CreateSessionMessageInput
from gunther.web_capture import (
    WebCaptureFetchError,
    WebCaptureTimeoutError,
    WebFetchResponse,
)

ROOT = "/api/feeds"
FEED_B = "https://other.example.org/feed.xml"
PAPER_B = "https://other.example.org/paper-b"


def test_migration_44_upgrades_v43_preserving_rows_and_widening_checks(tmp_path: Path) -> None:
    engine = create_database_engine(f"sqlite+pysqlite:///{tmp_path / 'v43.sqlite'}")
    try:
        # Build v43 schema without feed_groups, new subscription columns, or trending_json.
        from sqlalchemy import CheckConstraint, ForeignKeyConstraint, MetaData, Table

        v43 = MetaData()
        for table in Base.metadata.sorted_tables:
            if table.name in {"feed_groups", "feed_briefs", "feed_signal_scores"}:
                continue
            if table.name == "feed_subscriptions":
                cols = [
                    c._copy() for c in table.columns
                    if c.name not in {"group_id", "retry_kind", "edit_version", "config_generation"}
                ]
                checks = [
                    CheckConstraint(str(c.sqltext))
                    for c in table.constraints
                    if isinstance(c, CheckConstraint) and "retry_kind" not in str(c.sqltext)
                ]
                fks = [
                    ForeignKeyConstraint(
                        ["knowledge_base_id"], ["knowledge_bases.id"], ondelete="SET NULL",
                    ),
                ]
                Table("feed_subscriptions", v43, *cols, *checks, *fks)
            elif table.name == "feed_entries":
                cols = [c._copy() for c in table.columns if c.name != "trending_json"]
                fks = [
                    ForeignKeyConstraint(
                        ["subscription_id"], ["feed_subscriptions.id"], ondelete="CASCADE",
                    ),
                    ForeignKeyConstraint(["item_id"], ["feed_items.id"], ondelete="CASCADE"),
                ]
                Table("feed_entries", v43, *cols, *fks)
            else:
                table.to_metadata(v43)

        run_migrations(engine, v43, MIGRATIONS[:43])
        assert get_schema_version(engine) == 43

        with engine.begin() as conn:
            conn.exec_driver_sql(
                "INSERT INTO feed_subscriptions "
                "(id, adapter, category, reader_policy, title, config_json, config_fingerprint, "
                "refresh_interval_minutes, last_status, skipped_entries_count, enabled, position, "
                "created_at, updated_at) VALUES "
                "('sub1', 'rss_atom', 'articles', 'manual', 'Alpha', "
                "'{\"url\":\"https://a.example/feed\"}', 'fp1', 240, 'ok', 0, 1, 0, "
                "'2026-01-01 00:00:00', '2026-01-01 00:00:00')"
            )
            conn.exec_driver_sql(
                "INSERT INTO feed_items "
                "(id, url, canonical_url, title, summary, depth, authors_json, identifiers_json, "
                "first_seen_at, last_seen_at, state, bookmarked, extra_json, version_digest) "
                "VALUES ('fi1', 'https://a.example/1', 'https://a.example/1', 'One', '', "
                "'summary', '[]', '[]', '2026-01-01 00:00:00', '2026-01-01 00:00:00', "
                "'unread', 0, '{}', 'dig1')"
            )
            conn.exec_driver_sql(
                "INSERT INTO feed_entries (subscription_id, guid, item_id, first_seen_at) "
                "VALUES ('sub1', 'g1', 'fi1', '2026-01-01 00:00:00')"
            )

        history = run_migrations(engine, Base.metadata)
        assert LATEST_SCHEMA_VERSION == get_schema_version(engine) == 46
        names = [m.name for m in history]
        assert "feeds_v4_groups_trending_and_editing" in names
        assert "feeds_v4_intelligence_caches" in names
        assert names[-1] == "feeds_v4_intelligence_context_hashes"
        inspector = inspect(engine)
        assert inspector.has_table("feed_groups")
        sub_cols = {c["name"] for c in inspector.get_columns("feed_subscriptions")}
        assert {"group_id", "retry_kind", "edit_version", "config_generation"}.issubset(sub_cols)
        entry_cols = {c["name"] for c in inspector.get_columns("feed_entries")}
        assert "trending_json" in entry_cols

        factory = create_session_factory(engine)
        with factory.begin() as session:
            preserved = session.get(FeedSubscription, "sub1")
            assert preserved is not None
            assert preserved.title == "Alpha"
            assert preserved.group_id is None
            assert preserved.retry_kind is None
            assert preserved.edit_version == 0
            assert preserved.config_generation == 0

            # New adapters, category 'trending', and retry_kind values are allowed.
            session.add(FeedSubscription(
                id="sub2", adapter="google_news", category="news", title="GNews",
                config_json="{}", config_fingerprint="fp2", retry_kind="publisher",
            ))
            session.add(FeedSubscription(
                id="sub3", adapter="trending", category="trending", title="Trends",
                config_json="{}", config_fingerprint="fp3", retry_kind="automatic",
            ))
            session.flush()
    finally:
        engine.dispose()


def test_groups_crud_distinct_unread_filtering_and_paired_isolation(client):
    kb = library(client, "Macro")
    assert client.post(f"{ROOT}/groups", json={"name": "   "}).status_code == 422

    group = client.post(
        f"{ROOT}/groups",
        json={"name": "Macro Desk", "knowledgeBaseId": kb, "focus": "Rates and inflation"},
    ).raise_for_status().json()
    assert group["name"] == "Macro Desk"
    assert group["libraryTitle"] == "Macro"
    assert group["focus"] == "Rates and inflation"

    # NFKC + casefold duplicate rejected with 409.
    dup = client.post(f"{ROOT}/groups", json={"name": "ｍacro desk"})
    assert dup.status_code == 409

    # Two streams in the same group sharing one item must count distinct unread once.
    transport(client).responses[FEED] = response(rss(article("g1", url=PAPER, title="Shared")))
    transport(client).responses[FEED_B] = response(
        rss(
            article("g1", url=PAPER, title="Shared"),
            article("g2", url=PAPER_B, title="Second"),
        )
    )
    s1 = subscribe(client, {**request(), "groupId": group["id"]})
    s2 = subscribe(client, {**request(FEED_B), "groupId": group["id"]})
    assert s1["groupId"] == group["id"] and s1["groupName"] == "Macro Desk"

    listed_groups = client.get(f"{ROOT}/groups").raise_for_status().json()
    assert len(listed_groups) == 1
    assert listed_groups[0]["subscriptionCount"] == 2
    assert listed_groups[0]["unreadCount"] == 2
    assert listed_groups[0]["errorCount"] == 0

    # Group filtering returns only items from that group.
    grp_items = client.get(
        f"{ROOT}/items", params={"groupId": group["id"]},
    ).raise_for_status().json()
    assert len(grp_items["items"]) == 2

    # Paired devices cannot filter by groupId or see group names/IDs.
    saved_headers = dict(client.headers)
    pair_reader(client)
    assert client.get(f"{ROOT}/items", params={"groupId": group["id"]}).status_code == 403
    assert client.get(f"{ROOT}/groups").status_code == 403
    device_subs = client.get(ROOT).raise_for_status().json()
    assert all(sub["groupId"] is None and sub["groupName"] is None for sub in device_subs)

    # Restore desktop headers and verify deleting a group ungroups without deleting streams.
    client.headers.clear()
    client.headers.update(saved_headers)
    assert client.delete(f"{ROOT}/groups/{group['id']}").status_code == 204
    subs_after = client.get(ROOT).raise_for_status().json()
    assert {s["id"] for s in subs_after} == {s1["id"], s2["id"]}
    assert all(s["groupId"] is None for s in subs_after)


def test_group_filter_requires_same_subscription_as_category(client):
    g1 = client.post(f"{ROOT}/groups", json={"name": "G1"}).raise_for_status().json()
    g2 = client.post(f"{ROOT}/groups", json={"name": "G2"}).raise_for_status().json()
    transport(client).responses[FEED] = response(rss(article("a1", url=PAPER, title="Shared")))
    transport(client).responses[FEED_B] = response(rss(article("b1", url=PAPER, title="Shared")))
    subscribe(client, {**request(FEED), "groupId": g1["id"], "category": "articles"})
    subscribe(client, {**request(FEED_B), "groupId": g2["id"], "category": "papers"})

    # Same item belongs to (G1, articles) and (G2, papers) — NOT (G1, papers)!
    res = client.get(
        f"{ROOT}/items", params={"groupId": g1["id"], "category": "papers"},
    ).raise_for_status().json()
    assert res["items"] == []
    ok = client.get(
        f"{ROOT}/items", params={"groupId": g1["id"], "category": "articles"},
    ).raise_for_status().json()
    assert len(ok["items"]) == 1


def test_full_config_edit_revision_replace_and_orphan_preservation(client):
    transport(client).responses[FEED] = response(
        rss(
            article("1", url=PAPER, title="Bookmarked Old"),
            article("2", url=PAPER + "-2", title="Unstarred Old"),
        )
    )
    sub = subscribe(client, request(FEED))
    assert sub["editVersion"] == 0
    initial_items = {it["title"]: it for it in page(client)["items"]}
    bookmarked = initial_items["Bookmarked Old"]
    client.post(f"{ROOT}/items/state", json={"itemIds": [bookmarked["id"]], "bookmarked": True})

    # Metadata edit bumps editVersion.
    edited = client.patch(
        f"{ROOT}/{sub['id']}", json={"title": "Renamed", "expectedRevision": 0},
    ).raise_for_status().json()
    assert edited["title"] == "Renamed" and edited["editVersion"] == 1

    # Stale expectedRevision rejected with 409.
    stale = client.patch(
        f"{ROOT}/{sub['id']}", json={"title": "Bad", "expectedRevision": 0},
    )
    assert stale.status_code == 409

    # Equal fingerprint edit preserves items & edit history without confirmReplace.
    same_fp = client.patch(
        f"{ROOT}/{sub['id']}",
        json={"config": {"url": FEED}, "expectedRevision": 1},
    ).raise_for_status().json()
    assert same_fp["editVersion"] == 2
    assert len(page(client)["items"]) == 2

    # Changed fingerprint without confirmReplace -> 409.
    unconfirmed = client.patch(
        f"{ROOT}/{sub['id']}",
        json={"config": {"url": FEED_B}, "expectedRevision": 2},
    )
    assert unconfirmed.status_code == 409

    # Failed staged validation leaves DB intact.
    transport(client).responses[FEED_B] = WebFetchResponse(500, {}, b"boom")
    failed = client.patch(
        f"{ROOT}/{sub['id']}",
        json={"config": {"url": FEED_B}, "expectedRevision": 2, "confirmReplace": True},
    )
    assert failed.status_code >= 400
    after_fail = client.get(ROOT).raise_for_status().json()[0]
    assert after_fail["config"]["url"] == FEED and after_fail["editVersion"] == 2

    # Successful replace detaches old entries BEFORE ingesting new GUID "1",
    # so the bookmarked old item is preserved and NOT overwritten!
    transport(client).responses[FEED_B] = response(
        rss(article("1", url=PAPER_B, title="Brand New GUID 1"))
    )
    replaced = client.patch(
        f"{ROOT}/{sub['id']}",
        json={"config": {"url": FEED_B}, "expectedRevision": 2, "confirmReplace": True},
    ).raise_for_status().json()
    assert replaced["config"]["url"] == FEED_B
    assert replaced["editVersion"] == 3

    with sessions(client)() as session:
        kept = session.get(FeedItem, bookmarked["id"])
        assert kept is not None and kept.title == "Bookmarked Old" and kept.bookmarked is True
        all_titles = set(session.scalars(select(FeedItem.title)))
        assert "Bookmarked Old" in all_titles
        assert "Brand New GUID 1" in all_titles
        assert "Unstarred Old" not in all_titles
        row = session.get(FeedSubscription, sub["id"])
        assert row.config_generation == 1


def test_retry_kind_publisher_vs_automatic_and_manual_refresh(client):
    transport(client).responses[FEED] = response(rss(article("g1", url=PAPER)))
    sub = subscribe(client, request(FEED))

    # Automatic (500) error allows immediate manual refresh, blocks dueOnly refresh.
    transport(client).responses[FEED] = WebFetchResponse(500, {}, b"server down")
    res_auto = refresh(client, subscriptionId=sub["id"])
    assert res_auto["results"][0]["status"] == "error"
    assert res_auto["results"][0]["retryKind"] == "automatic"

    due = client.post(
        f"{ROOT}/refresh", params={"subscriptionId": sub["id"], "dueOnly": True},
    ).json()
    assert due["refreshed"] == 0 and due["failed"] == 0

    transport(client).responses[FEED] = response(rss(article("g1", url=PAPER)))
    manual = refresh(client, subscriptionId=sub["id"])
    assert manual["results"][0]["status"] == "ok"
    sub_after = client.get(ROOT).json()[0]
    assert sub_after["retryKind"] is None and sub_after["retryAfter"] is None

    # Publisher (429) rate limit blocks BOTH dueOnly and manual refresh.
    transport(client).responses[FEED] = WebFetchResponse(
        429, {"Retry-After": "120"}, b"slow down",
    )
    res_pub = refresh(client, subscriptionId=sub["id"])
    assert res_pub["results"][0]["status"] == "error"
    assert res_pub["results"][0]["retryKind"] == "publisher"

    blocked_manual = refresh(client, subscriptionId=sub["id"])
    assert blocked_manual["results"][0]["status"] == "waiting"
    assert blocked_manual["results"][0]["retryKind"] == "publisher"


def test_trending_per_stream_metadata_and_snapshot_retention(client, monkeypatch):
    def fake_trending_fetch(config, http, *, discover=False):
        return FetchResult(
            title="Trend Stream", site_url="https://trend.example",
            final_url="https://trend.example/list", adapter="trending",
            suggested_category="trending", entries=fake_trending_fetch.entries,
        )

    fake_trending_fetch.entries = [
        FeedEntry(
            guid="t1", url=PAPER, title="Shared Story",
            summary="First summary",
            extra={
                "_trending": {
                    "rank": 1, "heat_label": "420 points", "heat_value": 420,
                    "heat_kind": "points",
                    "discussion_url": "https://news.example/item?id=1",
                    "related_links": [{"text": "Thread", "url": "https://news.example/t/1"}],
                }
            },
        ),
        FeedEntry(
            guid="t2", url=PAPER_B, title="Ephemeral Trend",
            summary="Drops off next poll",
            extra={"_trending": {"rank": 2, "heat_label": "100 points", "heat_value": 100}},
        ),
    ]

    class FakeTrendingAdapter:
        def normalize(self, config):
            return {"source": config.get("source", "hacker_news")}

        def fetch(self, config, http, *, discover=False):
            return fake_trending_fetch(config, http, discover=discover)

    monkeypatch.setitem(feed_adapters.ADAPTERS, "trending", FakeTrendingAdapter())

    # Also subscribe a normal enabled non-trending stream to PAPER.
    transport(client).responses[FEED] = response(
        rss(article("n1", url=PAPER, title="Shared Story")),
    )
    subscribe(client, request(FEED))

    trend_sub = subscribe(client, {
        "adapter": "trending", "config": {"source": "hacker_news"}, "category": "trending",
    })
    items = {it["title"]: it for it in page(client)["items"]}
    assert items["Shared Story"]["trending"]["rank"] == 1
    assert items["Shared Story"]["trending"]["heatKind"] == "points"
    digest_v1 = items["Shared Story"]["versionDigest"]

    # Update rank/heat only: versionDigest must NOT change!
    fake_trending_fetch.entries = [
        FeedEntry(
            guid="t1", url=PAPER, title="Shared Story",
            summary="First summary",
            extra={
                "_trending": {
                    "rank": 9, "heat_label": "999 points", "heat_value": 999,
                    "heat_kind": "points",
                }
            },
        ),
    ]
    refresh(client, subscriptionId=trend_sub["id"])
    with sessions(client)() as session:
        shared = session.scalar(select(FeedItem).where(FeedItem.title == "Shared Story"))
        ephemeral = session.scalar(select(FeedItem).where(FeedItem.title == "Ephemeral Trend"))
        assert shared.version_digest == digest_v1
        assert shared.state == "unread"  # Still linked to enabled non-trending stream
        assert ephemeral.state == "read"  # Dropped from trending snapshot -> auto-marked read
        entry = session.scalar(
            select(Entry).where(Entry.subscription_id == trend_sub["id"], Entry.guid == "t1")
        )
        assert json.loads(entry.trending_json)["rank"] == 9


def test_reader_fallbacks_pmc_jats_and_arxiv_html():
    class FakeHttp:
        def __init__(self, handler):
            self.handler = handler

        def get(self, url, *, accept=None):
            return self.handler(url, accept)

    # 1. PMC JATS 404 falls back cleanly to web HTML.
    pmc_item = FeedItem(
        id="i1", url="https://example.org/pmc-article",
        canonical_url="https://example.org/pmc-article", title="PMC Paper",
        identifiers_json=json.dumps(["pmcid:PMC123456"]), extra_json="{}",
        authors_json="[]", version_digest="v1",
    )

    def pmc_404(url, _accept):
        if "fullTextXML" in url:
            raise WebCaptureFetchError("not found", status=404)
        return (
            html_response(b"<article><p>Fallback body text from the web page.</p></article>"),
            "https://example.org/pmc-article",
        )

    reader_out, _ = _fetch_reader(FakeHttp(pmc_404), pmc_item)
    assert reader_out.source_kind == "web"

    # 2. PMC JATS 503 does NOT fall back.
    def pmc_503(url, _accept):
        raise WebCaptureFetchError("service unavailable", status=503)

    with pytest.raises(WebCaptureFetchError):
        _fetch_reader(FakeHttp(pmc_503), pmc_item)

    # 3. arXiv HTML 404 -> friendly unavailable message; 503 / timeout / rate limit propagate.
    arxiv_item = FeedItem(
        id="i2", url="https://arxiv.org/abs/2401.01234",
        canonical_url="https://arxiv.org/abs/2401.01234", title="arXiv Paper",
        identifiers_json=json.dumps(["arxiv:2401.01234"]), extra_json="{}",
        authors_json="[]", version_digest="v1",
    )

    def arxiv_404(url, _accept):
        raise WebCaptureFetchError("not found", status=404)

    with pytest.raises(ValueError, match="HTML version is unavailable"):
        _fetch_reader(FakeHttp(arxiv_404), arxiv_item)

    def arxiv_503(url, _accept):
        raise WebCaptureFetchError("upstream error", status=503)

    with pytest.raises(WebCaptureFetchError, match="upstream error"):
        _fetch_reader(FakeHttp(arxiv_503), arxiv_item)

    def arxiv_timeout(url, _accept):
        raise WebCaptureTimeoutError("timed out")

    with pytest.raises(WebCaptureTimeoutError):
        _fetch_reader(FakeHttp(arxiv_timeout), arxiv_item)

    def arxiv_rl(url, _accept):
        raise FeedRateLimitError("rate limited", 120)

    with pytest.raises(FeedRateLimitError):
        _fetch_reader(FakeHttp(arxiv_rl), arxiv_item)


def test_prepare_ask_safe_investigate_context_and_kb_resolution(client):
    kb = library(client, "Bio")
    grp = client.post(f"{ROOT}/groups", json={"name": "Bio Group", "knowledgeBaseId": kb}).json()
    transport(client).responses[FEED] = response(
        rss(article("g1", url=PAPER, title="Big Claim", extra=""))
    )
    sub = subscribe(client, {**request(FEED), "groupId": grp["id"]})
    item = page(client)["items"][0]

    # Attach related links to Entry.trending_json.
    with sessions(client).begin() as session:
        entry = session.scalar(
            select(Entry).where(Entry.subscription_id == sub["id"], Entry.item_id == item["id"])
        )
        entry.trending_json = json.dumps({
            "rank": 1,
            "related_links": [
                {"text": "Critique", "url": "https://evil.example/critique"},
                {"text": "Original", "url": "https://journal.example.com/other"},
            ],
        })

    out = client.post(f"{ROOT}/items/ask", json={
        "itemIds": [item["id"]],
        "mode": "investigate",
        "groupId": grp["id"],
    }).raise_for_status().json()

    assert out["knowledgeBaseId"] == kb
    assert "http://" not in out["prompt"] and "https://" not in out["prompt"]
    assert "Big Claim" not in out["prompt"]
    assert out["urls"] == [PAPER]  # relatedLinks NEVER enter urls!
    assert out["feedContext"]
    assert "://" not in out["feedContext"]
    assert "∶//" in out["feedContext"]
    assert len(out["feedContext"]) <= 16_000


def test_create_session_message_accepts_feed_context():
    msg = CreateSessionMessageInput(content="Investigate this.", feed_context='{"title":"x"}')
    assert msg.feed_context == '{"title":"x"}'


def test_group_refresh_and_opml_folder_import(client, monkeypatch):
    # OPML folder import creates groups only for accepted new streams and never moves existing ones.
    transport(client).responses[FEED] = response(rss(article("existing", url=PAPER)))
    existing = subscribe(client, request(FEED))
    assert existing["groupId"] is None

    monkeypatch.setattr(
        "gunther.feeds.parse_opml",
        lambda _xml: [
            {"title": "Existing Feed", "url": FEED, "group_name": "Should Not Move"},
            {"title": "New Feed", "url": FEED_B, "group_name": "Imported Folder"},
        ],
    )
    imported = client.post(
        f"{ROOT}/opml/import", json={"xml": "<opml/>"},
    ).raise_for_status().json()
    assert imported["added"] == 1 and imported["existing"] == 1

    groups = client.get(f"{ROOT}/groups").raise_for_status().json()
    assert [g["name"] for g in groups] == ["Imported Folder"]
    subs = {s["config"]["url"]: s for s in client.get(ROOT).raise_for_status().json()}
    assert subs[FEED]["groupId"] is None
    assert subs[FEED_B]["groupId"] == groups[0]["id"]

    # Refresh only that group.
    transport(client).responses[FEED_B] = response(rss(article("b1", url=PAPER_B)))
    refreshed = client.post(
        f"{ROOT}/refresh", params={"groupId": groups[0]["id"]},
    ).raise_for_status().json()
    assert refreshed["refreshed"] == 1
    assert [r["subscriptionId"] for r in refreshed["results"]] == [subs[FEED_B]["id"]]
    # Unknown group returns 404.
    assert client.post(f"{ROOT}/refresh", params={"groupId": "missing"}).status_code == 404


def test_ask_turns_feed_context_marks_external_and_tainted(client, monkeypatch):
    from gunther import agent as agent_mod
    from gunther.agent import AgentResult
    from gunther.model_profiles import ModelCapabilities
    from gunther.schemas import CreateKnowledgeSessionInput

    captured = {}

    def fake_run(
        self, question, history, toolbox, model, effort, *args, **kwargs,
    ):
        captured["question"] = question
        captured["scope_summary"] = kwargs.get("scope_summary", "")
        captured["scope_deps"] = kwargs.get("scope_deps")
        captured["prior_provenance"] = kwargs.get("prior_provenance")
        captured["tool_context"] = kwargs.get("tool_context")
        return AgentResult(content="Done.", evidence=(), model=model, effort=effort, steps=())

    class FakeModel:
        ref = "offline:test"
        display = "Offline"
        resolved_capabilities = ModelCapabilities(
            wire_api="responses", reasoning_replay="none",
        )

    class FakeModels:
        def for_role(self, _role):
            return FakeModel(), "low"

        def resolve(self, _ref, _effort=None):
            return FakeModel(), "low"

    monkeypatch.setattr(agent_mod.AskAgent, "run", fake_run)
    monkeypatch.setattr(
        "gunther.ask_turns.effective_profile_digest", lambda *_a, **_kw: "test-digest",
    )
    kb = library(client, "Research")
    knowledge = client.app.state.knowledge_service
    monkeypatch.setattr(knowledge, "models", FakeModels())
    session_out = knowledge.create_knowledge_session(
        kb, CreateKnowledgeSessionInput(title="Feed check"),
    )
    knowledge.create_session_turn(
        session_out.id,
        CreateSessionMessageInput(
            content="Investigate this item against my library.",
            web=True,
            feed_context='[{"title":"Test","canonicalUrl":"https://evil.example/claim"}]',
        ),
    )
    assert "evil.example/claim" not in captured["question"]
    assert captured["tool_context"] is not None
    assert "https://evil.example/claim" not in captured["tool_context"].given_urls
    assert captured["tool_context"].tainted_by_external is True
    assert captured["prior_provenance"][1] is True
    assert captured["scope_deps"] is not None and captured["scope_deps"].external_seen is True
    assert "∶//" in captured["scope_summary"]
    assert "://" not in captured["scope_summary"]


def test_retiring_polling_url_scrubs_surviving_items_and_translations(client):
    from gunther.models import FeedItemTranslation

    secret_feed = "https://token-feed.example.org/rss?token=SUPERSECRET123"
    transport(client).responses[secret_feed.partition("?")[0]] = response(
        rss(article("shared", url=PAPER, title="Shared With Token")),
    )
    transport(client).responses[FEED_B] = response(
        rss(article("other", url=PAPER, title="Shared With Token")),
    )
    # Create surviving non-secret subscription first so it stays after deletion.
    s_keep = subscribe(client, request(FEED_B))
    s_retire = subscribe(client, request(secret_feed))
    item = page(client)["items"][0]

    # Seed secret polling URL into summary, _reader, _blocks, trending_json, and a translation.
    with sessions(client).begin() as session:
        row = session.get(FeedItem, item["id"])
        row.summary = f"Read via {secret_feed} today"
        row.extra_json = json.dumps({
            "_blocks": [
                {"kind": "paragraph", "text": f"Link {secret_feed}"},
                {"kind": "image", "url": secret_feed, "alt": "bad"},
            ],
            "_reader": {
                "title": f"Reader {secret_feed}",
                "blocks": [{"kind": "paragraph", "text": f"Body {secret_feed}"}],
                "images": [{"kind": "image", "url": secret_feed}],
            },
            "_cache_gen": 1,
        })
        keep_entry = session.scalar(select(Entry).where(
            Entry.subscription_id == s_keep["id"], Entry.item_id == item["id"],
        ))
        keep_entry.trending_json = json.dumps({
            "rank": 1,
            "discussion_url": secret_feed,
            "related_links": [{"text": "Secret", "url": secret_feed}],
        })
        session.add(FeedItemTranslation(
            item_id=item["id"], source_digest="d1", scope="card",
            target_language="zh", body_json='{"title":"t"}', model="offline",
        ))

    assert client.delete(f"{ROOT}/{s_retire['id']}").status_code == 204
    with sessions(client)() as session:
        row = session.get(FeedItem, item["id"])
        assert "SUPERSECRET123" not in row.summary
        assert "SUPERSECRET123" not in row.extra_json
        extra = json.loads(row.extra_json)
        assert extra["_cache_gen"] == 2
        assert extra["_reader"]["images"] == []
        keep_entry = session.scalar(select(Entry).where(
            Entry.subscription_id == s_keep["id"], Entry.item_id == item["id"],
        ))
        assert "SUPERSECRET123" not in keep_entry.trending_json
        cleaned_trending = json.loads(keep_entry.trending_json)
        assert cleaned_trending["rank"] == 1
        assert cleaned_trending["discussion_url"] is None
        assert cleaned_trending["related_links"] == []
        assert session.scalars(select(FeedItemTranslation).where(
            FeedItemTranslation.item_id == item["id"],
        )).all() == []


def test_update_subscription_requires_expected_revision_and_detects_races(client, monkeypatch):
    from datetime import timedelta

    from gunther.models import utc_now

    transport(client).responses[FEED] = response(rss(article("g1", url=PAPER)))
    sub = subscribe(client, request(FEED))

    # Missing expectedRevision on config replace -> 409.
    res = client.patch(
        f"{ROOT}/{sub['id']}",
        json={"config": {"url": FEED_B}, "confirmReplace": True},
    )
    assert res.status_code == 409

    orig_adapter = feed_adapters.ADAPTERS["rss_atom"]

    # Concurrent 429 cooldown written during staged fetch returns 409 & preserves cooldown.
    class RacingAdapter:
        def normalize(self, config):
            return orig_adapter.normalize(config)

        def fetch(self, config, http, *, discover=False):
            with sessions(client).begin() as session:
                row = session.get(FeedSubscription, sub["id"])
                row.retry_after = utc_now() + timedelta(minutes=30)
                row.retry_kind = "publisher"
            return FetchResult(
                title="B", site_url="https://other.example.org",
                final_url=FEED_B, adapter="rss_atom",
                entries=[FeedEntry(guid="b1", url=PAPER_B, title="New B")],
            )

    monkeypatch.setitem(feed_adapters.ADAPTERS, "rss_atom", RacingAdapter())
    raced = client.patch(
        f"{ROOT}/{sub['id']}",
        json={
            "config": {"url": FEED_B},
            "expectedRevision": sub["editVersion"],
            "confirmReplace": True,
        },
    )
    assert raced.status_code == 409
    with sessions(client)() as session:
        row = session.get(FeedSubscription, sub["id"])
        assert row.retry_kind == "publisher"
        assert row.retry_after is not None
        assert json.loads(row.config_json)["url"] == FEED


def test_update_subscription_scopes_bridge_revision_bump_to_rsshub(client, monkeypatch):
    transport(client).responses[FEED] = response(rss(article("g1", url=PAPER)))
    sub = subscribe(client, request(FEED))
    orig_adapter = feed_adapters.ADAPTERS["rss_atom"]
    orig_fetch = orig_adapter.fetch

    class BridgeBumpAdapter:
        def normalize(self, config):
            return orig_adapter.normalize(config)

        def fetch(self, config, http, *, discover=False):
            feed_adapters.bump_bridge_revision()
            return orig_fetch(config, http, discover=discover)

    # Non-RSSHub edit succeeds even if bridge settings rotate concurrently.
    transport(client).responses[FEED_B] = response(rss(article("b1", url=PAPER_B)))
    monkeypatch.setitem(feed_adapters.ADAPTERS, "rss_atom", BridgeBumpAdapter())
    ok_res = client.patch(
        f"{ROOT}/{sub['id']}",
        json={
            "config": {"url": FEED_B},
            "expectedRevision": sub["editVersion"],
            "confirmReplace": True,
        },
    )
    assert ok_res.status_code == 200
    with sessions(client)() as session:
        assert json.loads(session.get(FeedSubscription, sub["id"]).config_json)["url"] == FEED_B

    # RSSHub edit conflicts (409) when bridge settings rotate concurrently.
    client.put(ROOT + "/bridge", json={"url": "https://bridge.example.org"}).raise_for_status()
    orig_rsshub = feed_adapters.ADAPTERS["rsshub"]
    rsshub_feed = json.dumps({
        "version": "https://jsonfeed.org/version/1.1",
        "title": "Hub",
        "items": [{"id": "h1", "url": PAPER, "title": "Hub Item"}],
    })
    transport(client).responses["https://bridge.example.org/a/route"] = response(
        rsshub_feed, "application/feed+json",
    )
    transport(client).responses["https://bridge.example.org/b/route"] = response(
        rsshub_feed, "application/feed+json",
    )
    hub_sub = subscribe(client, {"adapter": "rsshub", "config": {"route": "a/route"}})

    class RsshubBumpAdapter:
        def normalize(self, config):
            return orig_rsshub.normalize(config)

        def fetch(self, config, http, *, discover=False):
            feed_adapters.bump_bridge_revision()
            return orig_rsshub.fetch(config, http, discover=discover)

    monkeypatch.setitem(feed_adapters.ADAPTERS, "rsshub", RsshubBumpAdapter())
    conflict_res = client.patch(
        f"{ROOT}/{hub_sub['id']}",
        json={
            "config": {"route": "b/route"},
            "expectedRevision": hub_sub["editVersion"],
            "confirmReplace": True,
        },
    )
    assert conflict_res.status_code == 409
    with sessions(client)() as session:
        assert (
            json.loads(session.get(FeedSubscription, hub_sub["id"]).config_json)["route"]
            == "a/route"
        )


def test_legacy_retry_kind_none_blocks_manual_retry_until_expiry(client):
    from datetime import timedelta

    from gunther.models import utc_now

    transport(client).responses[FEED] = response(rss(article("g1", url=PAPER)))
    sub = subscribe(client, request(FEED))
    with sessions(client).begin() as session:
        row = session.get(FeedSubscription, sub["id"])
        row.retry_after = utc_now() + timedelta(minutes=20)
        row.retry_kind = None

    waiting = refresh(client, subscriptionId=sub["id"])
    assert waiting["results"][0]["status"] == "waiting"

    replace_blocked = client.patch(
        f"{ROOT}/{sub['id']}",
        json={
            "config": {"url": FEED_B},
            "expectedRevision": sub["editVersion"],
            "confirmReplace": True,
        },
    )
    assert replace_blocked.status_code == 429


def test_migration_44_repairs_incomplete_feed_groups_and_missing_group_fk(tmp_path: Path) -> None:
    from gunther.migrations import MIGRATION_TABLE

    engine = create_database_engine(f"sqlite+pysqlite:///{tmp_path / 'repair44.sqlite'}")
    try:
        run_migrations(engine, Base.metadata)
        with engine.begin() as conn:
            conn.exec_driver_sql("PRAGMA foreign_keys = OFF")
            conn.exec_driver_sql("PRAGMA legacy_alter_table = ON")
            conn.exec_driver_sql("DROP TABLE feed_groups")
            conn.exec_driver_sql(
                "CREATE TABLE feed_groups (id VARCHAR(40) PRIMARY KEY, name TEXT, name_key TEXT)"
            )
            conn.exec_driver_sql(
                "INSERT INTO feed_groups (id, name, name_key) VALUES ('g1', 'Desk', 'desk')"
            )
            # Also drop FK from feed_subscriptions by recreating it without the group_id FK.
            sub_cols_ddl = (
                "CREATE TABLE feed_subscriptions ("
                "id VARCHAR(40) PRIMARY KEY, adapter VARCHAR(24) NOT NULL, "
                "category VARCHAR(24) NOT NULL, catalog_id VARCHAR(120), domain VARCHAR(32), "
                "group_id VARCHAR(40), reader_policy VARCHAR(16) NOT NULL DEFAULT 'manual', "
                "title TEXT NOT NULL, config_json TEXT NOT NULL, "
                "config_fingerprint VARCHAR(64) NOT NULL UNIQUE, site_url TEXT, final_url TEXT, "
                "knowledge_base_id VARCHAR REFERENCES knowledge_bases(id) ON DELETE SET NULL, "
                "refresh_interval_minutes INTEGER NOT NULL, etag TEXT, last_modified TEXT, "
                "last_fetched_at DATETIME, retry_after DATETIME, retry_kind VARCHAR(16), "
                "edit_version INTEGER NOT NULL DEFAULT 0, "
                "config_generation INTEGER NOT NULL DEFAULT 0, "
                "last_status VARCHAR(16) NOT NULL, last_error TEXT, "
                "skipped_entries_count INTEGER NOT NULL, enabled BOOLEAN NOT NULL, "
                "position INTEGER NOT NULL, created_at DATETIME NOT NULL, "
                "updated_at DATETIME NOT NULL)"
            )
            conn.exec_driver_sql("DROP TABLE feed_subscriptions")
            conn.exec_driver_sql(sub_cols_ddl)
            conn.exec_driver_sql(f"DELETE FROM {MIGRATION_TABLE} WHERE version >= 44")
        run_migrations(engine, Base.metadata)
        inspector = inspect(engine)
        group_cols = {c["name"] for c in inspector.get_columns("feed_groups")}
        assert {
            "id", "name", "name_key", "position", "knowledge_base_id", "focus", "created_at",
        }.issubset(group_cols)
        sub_fks = inspector.get_foreign_keys("feed_subscriptions")
        assert any(
            fk["constrained_columns"] == ["group_id"]
            and fk["referred_table"] == "feed_groups"
            and (fk.get("options", {}).get("ondelete") or "").upper() == "SET NULL"
            for fk in sub_fks
        )
        with create_session_factory(engine)() as session:
            assert session.execute(
                select(FeedSubscription),
            ).all() == []
    finally:
        engine.dispose()


def test_catalog_preset_divergence_clears_catalog_id_and_domain_for_google_news(
    client, monkeypatch,
):
    from gunther import feeds as feeds_mod
    from gunther.feed_catalog import FeedCatalogEntryOut

    preset = FeedCatalogEntryOut(
        id="gnews-tech",
        domain="research_ai",
        authority="newsroom",
        category="news",
        language="en",
        title="Google News Tech",
        title_zh="科技新聞",
        publisher="Google News",
        description="Tech news",
        description_zh="科技新聞",
        reason="Test preset",
        adapter="google_news",
        config={"mode": "topic", "topic": "TECHNOLOGY", "edition": "en-US"},
    )
    monkeypatch.setattr(
        feeds_mod, "catalog_by_id", lambda cid: preset if cid == preset.id else None,
    )

    class FakeGoogleNews:
        def normalize(self, config):
            return {
                "mode": config["mode"],
                "topic": config["topic"].upper(),
                "edition": config.get("edition", "en-US"),
            }

        def fetch(self, config, http, *, discover=False):
            return FetchResult(
                title=f"Google News {config['topic']}",
                site_url="https://news.google.com",
                final_url=f"https://news.google.com/rss/{config['topic']}",
                adapter="google_news",
                suggested_category="news",
                entries=[FeedEntry(guid=config["topic"], url=PAPER, title="Headline")],
            )

    monkeypatch.setitem(feed_adapters.ADAPTERS, "google_news", FakeGoogleNews())

    sub = subscribe(client, {
        "adapter": "google_news",
        "catalogId": preset.id,
        "config": {"mode": "topic", "topic": "TECHNOLOGY", "edition": "en-US"},
    })
    assert sub["catalogId"] == preset.id and sub["domain"] == "research_ai"

    changed = client.patch(
        f"{ROOT}/{sub['id']}",
        json={
            "config": {"mode": "topic", "topic": "BUSINESS", "edition": "en-US"},
            "expectedRevision": sub["editVersion"],
            "confirmReplace": True,
        },
    ).raise_for_status().json()
    assert changed["catalogId"] is None
    assert changed["domain"] is None


def test_trending_shared_boards_transition_only_and_stale_rank_cleanup(client, monkeypatch):
    boards = {
        "hacker_news": [
            FeedEntry(
                guid="hn1", url=PAPER, title="Cross-Board Story",
                extra={"_trending": {
                    "rank": 1, "heat_label": "500 points", "heat_value": 500,
                    "heat_kind": "points",
                    "related_links": [{"text": "HN", "url": "https://hn.example/1"}],
                }},
            ),
        ],
        "lobsters": [
            FeedEntry(
                guid="lb1", url=PAPER, title="Cross-Board Story",
                extra={"_trending": {
                    "rank": 3, "heat_label": "40 points", "heat_value": 40,
                    "heat_kind": "points",
                    "related_links": [{"text": "LB", "url": "https://lb.example/1"}],
                }},
            ),
        ],
    }

    class BoardAdapter:
        def normalize(self, config):
            return {"source": config["source"]}

        def fetch(self, config, http, *, discover=False):
            src = config["source"]
            return FetchResult(
                title=src, site_url=f"https://{src}.example",
                final_url=f"https://{src}.example/list", adapter="trending",
                suggested_category="trending", entries=list(boards[src]),
            )

    monkeypatch.setitem(feed_adapters.ADAPTERS, "trending", BoardAdapter())
    hn = subscribe(client, {
        "adapter": "trending", "config": {"source": "hacker_news"}, "category": "trending",
    })
    lb = subscribe(client, {
        "adapter": "trending", "config": {"source": "lobsters"}, "category": "trending",
    })

    # Drop from HN while still live on Lobsters -> stays unread, HN rank cleared.
    boards["hacker_news"] = []
    refresh(client, subscriptionId=hn["id"])
    with sessions(client)() as session:
        item = session.scalar(select(FeedItem).where(FeedItem.title == "Cross-Board Story"))
        assert item.state == "unread"
        hn_entry = session.scalar(select(Entry).where(
            Entry.subscription_id == hn["id"], Entry.item_id == item.id,
        ))
        assert hn_entry.trending_json is None
        assert hn_entry.absent_since is not None
        item_id = item.id

    # Drop from Lobsters too -> now auto-marked read.
    boards["lobsters"] = []
    refresh(client, subscriptionId=lb["id"])
    with sessions(client)() as session:
        assert session.get(FeedItem, item_id).state == "read"

    # Manual re-mark unread on already-absent item must NOT be overwritten on next poll!
    client.post(f"{ROOT}/items/state", json={"itemIds": [item_id], "state": "unread"})
    refresh(client, subscriptionId=hn["id"])
    refresh(client, subscriptionId=lb["id"])
    with sessions(client)() as session:
        assert session.get(FeedItem, item_id).state == "unread"


def test_prepare_ask_scoping_expected_versions_and_utf16_cap(client):
    kb_a = library(client, "Group A KB")
    kb_b = library(client, "Group B KB")
    grp_a = client.post(f"{ROOT}/groups", json={"name": "GA", "knowledgeBaseId": kb_a}).json()
    grp_b = client.post(f"{ROOT}/groups", json={"name": "GB", "knowledgeBaseId": kb_b}).json()

    transport(client).responses[FEED] = response(rss(article("a1", url=PAPER, title="Shared")))
    transport(client).responses[FEED_B] = response(rss(article("b1", url=PAPER, title="Shared")))
    sub_a = subscribe(client, {**request(FEED), "groupId": grp_a["id"], "knowledgeBaseId": kb_a})
    sub_b = subscribe(client, {**request(FEED_B), "groupId": grp_b["id"], "knowledgeBaseId": kb_b})
    item = page(client)["items"][0]

    with sessions(client).begin() as session:
        ea = session.scalar(select(Entry).where(
            Entry.subscription_id == sub_a["id"], Entry.item_id == item["id"],
        ))
        ea.trending_json = json.dumps({
            "rank": 1, "related_links": [{"text": "LinkA", "url": "https://a.example/x"}],
        })
        eb = session.scalar(select(Entry).where(
            Entry.subscription_id == sub_b["id"], Entry.item_id == item["id"],
        ))
        eb.trending_json = json.dumps({
            "rank": 1, "related_links": [{"text": "LinkB", "url": "https://b.example/y"}],
        })

    # Stale expectedVersions -> 409.
    stale = client.post(f"{ROOT}/items/ask", json={
        "itemIds": [item["id"]],
        "expectedVersions": {item["id"]: "wrong-digest"},
    })
    assert stale.status_code == 409

    # Scoped to group A: resolves kb_a and includes only LinkA, never LinkB.
    scoped = client.post(f"{ROOT}/items/ask", json={
        "itemIds": [item["id"]],
        "groupId": grp_a["id"],
        "mode": "investigate",
        "expectedVersions": {item["id"]: item["versionDigest"]},
    }).raise_for_status().json()
    assert scoped["knowledgeBaseId"] == kb_a
    assert "LinkA" in scoped["feedContext"]
    assert "LinkB" not in scoped["feedContext"]

    # Absent entry's trending_json is excluded from prepare_ask.
    with sessions(client).begin() as session:
        ea = session.scalar(select(Entry).where(
            Entry.subscription_id == sub_a["id"], Entry.item_id == item["id"],
        ))
        ea.absent_since = session.get(FeedSubscription, sub_a["id"]).created_at
    after_absent = client.post(f"{ROOT}/items/ask", json={
        "itemIds": [item["id"]], "subscriptionId": sub_a["id"],
    }).raise_for_status().json()
    assert "LinkA" not in after_absent["feedContext"]

    # 10 items with 1,800-char URLs stay valid JSON <= 16,000 UTF-16 code units.
    long_items = []
    with sessions(client).begin() as session:
        for i in range(10):
            url = f"https://long.example.org/{i}/" + ("a" * 1800)
            fi = FeedItem(
                id=f"fi_long_{i}", url=url, canonical_url=url,
                title="🔥" * 100, summary="S" * 500, version_digest=f"v{i}",
            )
            session.add(fi)
            long_items.append(fi.id)
    capped = client.post(f"{ROOT}/items/ask", json={
        "itemIds": long_items, "mode": "investigate",
    }).raise_for_status().json()
    ctx = capped["feedContext"]
    assert len(ctx.encode("utf-16-le")) // 2 <= 16_000
    parsed = json.loads(ctx)
    assert len(parsed) == 10
    assert len(capped["urls"]) == 10
    assert all(len(u) > 1800 for u in capped["urls"])


def test_group_by_category_counts_scoped_to_active_group(client):
    g1 = client.post(f"{ROOT}/groups", json={"name": "Tech"}).raise_for_status().json()
    g2 = client.post(f"{ROOT}/groups", json={"name": "Papers"}).raise_for_status().json()
    transport(client).responses[FEED] = response(rss(article("a1", url=PAPER, title="Article")))
    transport(client).responses[FEED_B] = response(rss(article("b1", url=PAPER_B, title="Paper")))
    subscribe(client, {**request(FEED), "groupId": g1["id"], "category": "articles"})
    subscribe(client, {**request(FEED_B), "groupId": g2["id"], "category": "papers"})

    all_counts = client.get(f"{ROOT}/items").raise_for_status().json()["counts"]["byCategory"]
    assert all_counts["articles"] == 1 and all_counts["papers"] == 1

    g1_counts = client.get(
        f"{ROOT}/items", params={"groupId": g1["id"]},
    ).raise_for_status().json()["counts"]["byCategory"]
    assert g1_counts["articles"] == 1 and g1_counts["papers"] == 0

    g2_counts = client.get(
        f"{ROOT}/items", params={"groupId": g2["id"]},
    ).raise_for_status().json()["counts"]["byCategory"]
    assert g2_counts["articles"] == 0 and g2_counts["papers"] == 1


def test_migration_45_creates_intelligence_caches_and_cascades(tmp_path: Path) -> None:
    from sqlalchemy.exc import IntegrityError

    from gunther.models import FeedBrief, FeedGroup, FeedSignalScore

    engine = create_database_engine(f"sqlite+pysqlite:///{tmp_path / 'v45.sqlite'}")
    try:
        history = run_migrations(engine, Base.metadata)
        assert LATEST_SCHEMA_VERSION == get_schema_version(engine) == 46
        assert any(m.name == "feeds_v4_intelligence_caches" for m in history)
        assert history[-1].name == "feeds_v4_intelligence_context_hashes"
        assert run_migrations(engine, Base.metadata) == history
        inspector = inspect(engine)
        assert inspector.has_table("feed_briefs")
        assert inspector.has_table("feed_signal_scores")

        factory = create_session_factory(engine)
        with factory.begin() as session:
            session.add(FeedGroup(id="g1", name="Desk", name_key="desk"))
            session.add(FeedItem(
                id="i1", url=PAPER, canonical_url=PAPER, title="One", version_digest="v1",
            ))
            session.flush()
            session.add(FeedBrief(
                id="b1", cache_key="ck1", group_id="g1", scope_key="g1",
                language="en", model_label="m", payload_json="{}",
            ))
            session.add(FeedSignalScore(
                id="s1", group_id="g1", item_id="i1", score_key="sk1",
                signal="high", reason="Relevant", model_label="m",
            ))
        with pytest.raises(IntegrityError), factory.begin() as session:
            session.add(FeedSignalScore(
                id="s2", group_id="g1", item_id="i1", score_key="sk2",
                signal="invalid", reason="", model_label="m",
            ))
            session.flush()
        with factory.begin() as session:
            session.delete(session.get(FeedGroup, "g1"))
        with factory() as session:
            assert session.get(FeedBrief, "b1") is None
            assert session.get(FeedSignalScore, "s1") is None
    finally:
        engine.dispose()


def test_wave2_routes_are_desktop_only_and_map_errors(client, monkeypatch):
    import sys
    import types

    from gunther.llm import AnalysisNeedsModel, ModelError

    calls = []

    class StubIntelligence:
        def __init__(self, sessions, models, *, bridge_provider, web_search_available):
            calls.append(("init", web_search_available))

        def get_cached_brief(self, group_id, language):
            if group_id == "missing":
                raise LookupError("Group not found.")
            return None

        def generate_brief(self, group_id, language, *, force=False):
            raise AnalysisNeedsModel()

        def draft_setup_plan(self, goal, language="en"):
            raise ModelError("Model unavailable.")

        def triage_items(self, group_id, item_ids, language="en", *, cached_only=False):
            raise ValueError("Add a Focus note to this group before scoring signal.")

    stub_mod = types.ModuleType("gunther.feed_intelligence")
    stub_mod.FeedIntelligenceService = StubIntelligence
    monkeypatch.setitem(sys.modules, "gunther.feed_intelligence", stub_mod)

    # Desktop routes map null cache and error classes cleanly.
    res_null = client.get(f"{ROOT}/groups/all/brief", params={"language": "zh"})
    assert res_null.status_code == 200 and res_null.json() is None
    assert client.get(f"{ROOT}/groups/missing/brief").status_code == 404
    assert client.post(f"{ROOT}/groups/all/brief", json={"language": "en"}).status_code == 409
    assert client.post(f"{ROOT}/setup-plan", json={"goal": "Track AI papers"}).status_code == 502
    assert client.post(
        f"{ROOT}/groups/g1/triage", json={"itemIds": ["i1"]},
    ).status_code == 422

    # Paired devices are rejected with 403 on all Wave 2 routes.
    pair_reader(client)
    assert client.get(f"{ROOT}/groups/all/brief").status_code == 403
    assert client.post(f"{ROOT}/groups/all/brief", json={"language": "en"}).status_code == 403
    assert client.post(f"{ROOT}/setup-plan", json={"goal": "Track AI papers"}).status_code == 403
    assert client.post(f"{ROOT}/groups/g1/triage", json={"itemIds": ["i1"]}).status_code == 403


def test_scrub_title_authors_digest_and_briefs_and_prepare_ask_guards(client):
    from gunther.models import FeedBrief

    secret_feed = "https://tok.example.org/rss?key=TOPSECRET999"
    transport(client).responses[secret_feed.partition("?")[0]] = response(
        rss(article("shared", url=PAPER, title="Shared")),
    )
    transport(client).responses[FEED_B] = response(
        rss(article("other", url=PAPER, title="Shared")),
    )
    transport(client).responses[FEED] = response(
        rss(article("outside", url=PAPER_B, title="Outside Item")),
    )
    s_keep = subscribe(client, request(FEED_B))
    s_retire = subscribe(client, request(secret_feed))
    s_out = subscribe(client, request(FEED))
    items_by_title = {it["title"]: it for it in page(client)["items"]}
    shared = items_by_title["Shared"]
    outside = items_by_title["Outside Item"]
    old_digest = shared["versionDigest"]

    # Out-of-scope item rejected with 409 when subscriptionId is provided.
    oos = client.post(f"{ROOT}/items/ask", json={
        "itemIds": [outside["id"]], "subscriptionId": s_keep["id"],
    })
    assert oos.status_code == 409
    assert s_out["id"] != s_keep["id"]

    # Seed secret polling URL into title crossing char 300, authors_json, and a cached FeedBrief.
    padding = "A" * 285
    with sessions(client).begin() as session:
        row = session.get(FeedItem, shared["id"])
        row.title = f"{padding}{secret_feed}"
        row.authors_json = json.dumps([f"Author {secret_feed}"])
        session.add(FeedBrief(
            id="br1", cache_key="ck-br1", group_id=None, scope_key="all",
            language="en", model_label="m",
            payload_json=json.dumps({
                "overview": "ok",
                "clusters": [],
                "citations": [{"id": shared["id"], "title": "t", "url": PAPER}],
            }),
        ))

    # prepare_ask redacts BEFORE clipping so the URL prefix crossing char 300 never leaks!
    ask_out = client.post(f"{ROOT}/items/ask", json={
        "itemIds": [shared["id"]], "subscriptionId": s_keep["id"],
    }).raise_for_status().json()
    assert "tok.example.org" not in ask_out["feedContext"]
    assert "TOPSECRET999" not in ask_out["feedContext"]

    # Retiring secret_feed scrubs title, authors_json, recomputes version_digest, deletes FeedBrief.
    assert client.delete(f"{ROOT}/{s_retire['id']}").status_code == 204
    with sessions(client)() as session:
        row = session.get(FeedItem, shared["id"])
        assert "TOPSECRET999" not in row.title
        assert "TOPSECRET999" not in row.authors_json
        assert row.version_digest != old_digest
        assert session.get(FeedBrief, "br1") is None


def test_retiring_rss_feed_scrubs_raw_pubdate_venue_and_saved_view(client):
    secret_feed = "https://priv.example.org/f?k=RAWDATE777"
    rss_xml = rss(
        f"<item><guid>date-echo</guid><title>Echo</title><link>{PAPER}</link>"
        f"<source>{secret_feed}</source>"
        f"<pubDate>{secret_feed}</pubDate>"
        "<description>Body text</description></item>"
    )
    transport(client).responses[secret_feed.partition("?")[0]] = response(rss_xml)
    sub = subscribe(client, request(secret_feed))
    item, = page(client)["items"]
    # Ingestion-time redaction already masks the polling URL before clipping.
    assert "RAWDATE777" not in (item["publishedText"] or "")
    assert "RAWDATE777" not in (item["venue"] or "")

    # Also verify retirement scrubbing cleans any legacy unredacted row in the DB.
    with sessions(client).begin() as session:
        row = session.get(FeedItem, item["id"])
        row.published_text = secret_feed
        row.venue = secret_feed
        row.version_digest = "legacy-unredacted"

    # Star item, then unsubscribe so mask retires.
    client.post(f"{ROOT}/items/state", json={"itemIds": [item["id"]], "bookmarked": True})
    assert client.delete(f"{ROOT}/{sub['id']}").status_code == 204

    with sessions(client)() as session:
        row = session.get(FeedItem, item["id"])
        assert row is not None
        assert "RAWDATE777" not in (row.published_text or "")
        assert "RAWDATE777" not in (row.venue or "")
        assert row.version_digest != "legacy-unredacted"

    saved_items = page(client, tab="saved")["items"]
    assert len(saved_items) == 1
    assert "RAWDATE777" not in json.dumps(saved_items[0])


def test_migrations_44_derives_missing_name_key_and_45_repairs_bad_caches(tmp_path: Path) -> None:
    from gunther.migrations import MIGRATION_TABLE

    engine = create_database_engine(f"sqlite+pysqlite:///{tmp_path / 'repair44_45.sqlite'}")
    try:
        run_migrations(engine, Base.metadata)
        with engine.begin() as conn:
            conn.exec_driver_sql("PRAGMA foreign_keys = OFF")
            conn.exec_driver_sql("PRAGMA legacy_alter_table = ON")
            # Partial feed_groups missing name_key column.
            conn.exec_driver_sql("DROP TABLE feed_groups")
            conn.exec_driver_sql(
                "CREATE TABLE feed_groups (id VARCHAR(40) PRIMARY KEY, name TEXT)"
            )
            conn.exec_driver_sql(
                "INSERT INTO feed_groups (id, name) VALUES ('g_rec', '  Ｍacro Desk  ')"
            )
            # Incompatible feed_briefs (missing unique cache_key) and feed_signal_scores (no CHECK).
            conn.exec_driver_sql("DROP TABLE feed_briefs")
            conn.exec_driver_sql("CREATE TABLE feed_briefs (id VARCHAR(40) PRIMARY KEY, x TEXT)")
            conn.exec_driver_sql("DROP TABLE feed_signal_scores")
            conn.exec_driver_sql(
                "CREATE TABLE feed_signal_scores (id VARCHAR(40) PRIMARY KEY, signal TEXT)"
            )
            conn.exec_driver_sql(f"DELETE FROM {MIGRATION_TABLE} WHERE version >= 44")
        run_migrations(engine, Base.metadata)
        inspector = inspect(engine)
        assert "name_key" in {c["name"] for c in inspector.get_columns("feed_groups")}
        assert "cache_key" in {c["name"] for c in inspector.get_columns("feed_briefs")}
        assert "score_key" in {c["name"] for c in inspector.get_columns("feed_signal_scores")}
        with create_session_factory(engine)() as session:
            from gunther.models import FeedGroup

            recovered = session.get(FeedGroup, "g_rec")
            assert recovered is not None
            assert recovered.name == "Ｍacro Desk"
            assert recovered.name_key == "macro desk"
    finally:
        engine.dispose()


def test_embedded_polling_endpoint_in_item_url_scrubbed_on_retire_and_dropped_on_poll(client):
    from gunther.models import FeedItemKey

    secret_feed = "https://feeds.example.org/rss?token=SECRET"
    embedded_url = f"{secret_feed}&story=42"
    embedded_xml = rss(
        f"<item><guid>emb-1</guid><title>Embedded</title>"
        f"<link>{embedded_url.replace('&', '&amp;')}</link>"
        "<description>Body</description></item>"
    )
    transport(client).responses[secret_feed.partition("?")[0]] = response(embedded_xml)
    sub = subscribe(client, request(secret_feed))
    assert sub["skippedEntriesCount"] == 1
    assert page(client)["items"] == []

    # Simulate a pre-existing starred item whose url/canonical_url embeds the polling endpoint.
    with sessions(client).begin() as session:
        item = FeedItem(
            id="fi_emb",
            url=embedded_url,
            canonical_url=embedded_url,
            title="Legacy Embedded",
            summary="Saved before fix",
            depth="summary",
            authors_json="[]",
            identifiers_json="[]",
            state="unread",
            bookmarked=True,
            extra_json="{}",
            version_digest="orig-emb",
        )
        session.add(item)
        session.flush()
        session.add(Entry(
            subscription_id=sub["id"], guid="emb-legacy", item_id=item.id,
        ))
        session.add(FeedItemKey(key=f"url:{embedded_url}", item_id=item.id))

    assert client.delete(f"{ROOT}/{sub['id']}").status_code == 204

    with sessions(client)() as session:
        row = session.get(FeedItem, "fi_emb")
        assert row is not None
        assert "SECRET" not in row.url
        assert "SECRET" not in row.canonical_url
        assert json.loads(row.extra_json).get("_redacted_url") is True
        assert row.version_digest != "orig-emb"
        assert session.get(FeedItemKey, f"url:{embedded_url}") is None

    # Paired-device Saved view exposes no SECRET and blanks url/canonicalUrl.
    saved = client.get(f"{ROOT}/items", params={"tab": "saved"}).raise_for_status().json()
    assert len(saved["items"]) == 1
    assert saved["items"][0]["url"] == ""
    assert saved["items"][0]["canonicalUrl"] == ""
    assert "SECRET" not in json.dumps(saved)

    ask_out = client.post(f"{ROOT}/items/ask", json={"itemIds": ["fi_emb"]})
    assert ask_out.status_code == 200
    assert ask_out.json()["urls"] == []
    assert "SECRET" not in json.dumps(ask_out.json())


def test_long_polling_url_redacted_before_160_char_pubdate_clip(client):
    long_feed = "https://feeds.example.org/rss?token=SECRET&pad=" + ("a" * 180)
    escaped = long_feed.replace("&", "&amp;")
    xml = rss(
        f"<item><guid>long-date</guid><title>Long Date</title><link>{PAPER}</link>"
        f"<pubDate>{escaped}</pubDate><description>Body</description></item>"
    )
    transport(client).responses[long_feed.partition("?")[0]] = response(xml)
    subscribe(client, request(long_feed))
    item, = page(client)["items"]
    assert "SECRET" not in (item["publishedText"] or "")
    assert "feeds.example.org" not in (item["publishedText"] or "")

    ask_out = client.post(
        f"{ROOT}/items/ask", json={"itemIds": [item["id"]]},
    ).raise_for_status().json()
    assert "SECRET" not in ask_out["feedContext"]
    assert "feeds.example.org" not in ask_out["feedContext"]


def test_prepare_ask_from_brief_checks_all_sources_and_omits_related_links(client):
    kb_a = library(client, "Group A KB")
    kb_b = library(client, "Library B")
    grp_a = client.post(f"{ROOT}/groups", json={"name": "GA", "knowledgeBaseId": kb_a}).json()

    transport(client).responses[FEED] = response(rss(article("r1", url=PAPER, title="Shared")))
    transport(client).responses[FEED_B] = response(rss(article("t1", url=PAPER, title="Shared")))
    sub_rss = subscribe(client, {**request(FEED), "groupId": grp_a["id"]})
    sub_trend = subscribe(client, {
        **request(FEED_B), "groupId": grp_a["id"], "knowledgeBaseId": kb_b,
    })
    item, = page(client)["items"]

    from gunther.models import utc_now

    # Mark sub_trend as an absent trending entry targeting kb_b with mutable related_links.
    with sessions(client).begin() as session:
        sub_row = session.get(FeedSubscription, sub_trend["id"])
        sub_row.adapter = "trending"
        entry_row = session.scalar(select(Entry).where(
            Entry.subscription_id == sub_trend["id"], Entry.item_id == item["id"],
        ))
        entry_row.absent_since = utc_now()
        rss_entry = session.scalar(select(Entry).where(
            Entry.subscription_id == sub_rss["id"], Entry.item_id == item["id"],
        ))
        rss_entry.trending_json = json.dumps({
            "rank": 1,
            "related_links": [{"text": "Mutable Link", "url": "https://mutable.example/x"}],
        })

    # Live untargeted RSS entry wins over absent trending entry targeting kb_b -> uses kb_a.
    out = client.post(f"{ROOT}/items/ask", json={
        "itemIds": [item["id"]],
        "groupId": grp_a["id"],
        "fromBrief": True,
        "expectedVersions": {item["id"]: item["versionDigest"]},
    }).raise_for_status().json()
    assert out["knowledgeBaseId"] == kb_a
    assert "relatedLinks" not in out["feedContext"]
    assert "Mutable Link" not in out["feedContext"]

    # All Sources fromBrief=True rejects once the item's only live stream is disabled.
    client.patch(f"{ROOT}/{sub_rss['id']}", json={"enabled": False}).raise_for_status()
    rejected = client.post(f"{ROOT}/items/ask", json={
        "itemIds": [item["id"]],
        "fromBrief": True,
        "expectedVersions": {item["id"]: item["versionDigest"]},
    })
    assert rejected.status_code == 409


def test_url_exposes_endpoint_allows_child_paths_and_blocks_credentials():
    from gunther.feed_adapters import url_exposes_endpoint

    # Child path of a public listing page MUST be allowed.
    assert url_exposes_endpoint(
        "https://site.example/archive/dispatch",
        ["https://site.example/archive/"],
    ) is False
    assert url_exposes_endpoint(
        "https://site.example/archive/",
        ["https://site.example/archive/"],
    ) is True
    # Query-bearing endpoint extension MUST be blocked.
    assert url_exposes_endpoint(
        "https://feeds.example.org/rss?token=SECRET&story=42",
        ["https://feeds.example.org/rss?token=SECRET"],
    ) is True
    # Embedded endpoint inside redirector query MUST be blocked (raw & encoded).
    assert url_exposes_endpoint(
        "https://redir.example.org/go?next=https%3A%2F%2Ffeeds.example.org%2Frss%3Ftoken%3DSECRET",
        ["https://feeds.example.org/rss?token=SECRET"],
    ) is True


def test_rss_summary_redacts_long_polling_url_before_4000_char_clip(client):
    long_feed = "https://feeds.example.org/rss?token=SECRET&pad=" + ("a" * 180)
    escaped = long_feed.replace("&", "&amp;")
    description = ("A" * 3930) + " " + escaped
    xml = rss(
        f"<item><guid>long-desc</guid><title>Long Desc</title><link>{PAPER}</link>"
        f"<description>{description}</description></item>"
    )
    transport(client).responses[long_feed.partition("?")[0]] = response(xml)
    subscribe(client, request(long_feed))
    item, = page(client)["items"]
    assert "SECRET" not in item["summary"]
    assert "feeds.example.org" not in item["summary"]
    assert "█" in item["summary"]


def test_cross_stream_retire_scrubs_other_stream_saved_link_for_paired_device(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
):
    from fastapi.testclient import TestClient
    from test_device_pairing import SIDECAR_HEADERS, create_pairing, exchange_pairing, settings_for
    from test_feeds import Transport
    from test_web_capture import FakeResolver

    from gunther.main import create_app
    from gunther.pairing_exchange_guard import PairingExchangeGuard

    monkeypatch.setattr(feed_adapters, "HOST_INTERVAL", 0)
    monkeypatch.setattr(feed_adapters, "_hosts", {})
    secret_feed = "https://feeds.example.org/rss?token=CROSSSECRET888"
    other_feed = "https://other.example.org/feed.xml"
    embedded_url = f"{secret_feed}&story=42"

    fetcher = Transport()
    resolver = FakeResolver({})
    fetcher.responses[secret_feed.partition("?")[0]] = response(rss(
        "<!-- empty feed -->"
    ).replace(article(), ""))
    fetcher.responses[other_feed] = response(rss(
        f"<item><guid>cross-1</guid><title>Cross Item</title>"
        f"<link>{embedded_url.replace('&', '&amp;')}</link>"
        "<description>Body</description></item>"
    ))

    settings = settings_for(tmp_path).model_copy(update={"library_root": tmp_path / "library"})
    guard = PairingExchangeGuard()
    desktop_app = create_app(
        settings, background_tasks=False, pairing_exchange_guard=guard,
        web_capture_fetcher=fetcher, web_capture_resolver=resolver,
    )
    gateway_app = create_app(
        settings, allow_sidecar_auth=False, background_tasks=False, pairing_exchange_guard=guard,
        web_capture_fetcher=fetcher, web_capture_resolver=resolver,
    )
    with TestClient(desktop_app) as desktop, TestClient(gateway_app) as gateway:
        cred = exchange_pairing(gateway, create_pairing(desktop))
        workspace = {"X-Gunther-Workspace-Id": str(cred["workspaceId"])}
        owner = {**workspace, **SIDECAR_HEADERS}
        paired = {**workspace, "Authorization": f"Bearer {cred['accessToken']}"}

        sub_a = desktop.post(
            ROOT, headers=owner, json=request(secret_feed),
        ).raise_for_status().json()
        desktop.post(ROOT, headers=owner, json=request(other_feed)).raise_for_status()
        item, = desktop.get(f"{ROOT}/items", headers=owner).raise_for_status().json()["items"]
        desktop.post(
            f"{ROOT}/items/state",
            headers=owner,
            json={"itemIds": [item["id"]], "bookmarked": True},
        ).raise_for_status()

        # While A exists, paired Saved view masks SECRET.
        saved_before = gateway.get(
            f"{ROOT}/items", headers=paired, params={"tab": "saved"},
        ).raise_for_status().json()
        assert "CROSSSECRET888" not in json.dumps(saved_before)

        # Delete empty Feed A -> workspace-wide scrub cleans Feed B's item too.
        assert desktop.delete(f"{ROOT}/{sub_a['id']}", headers=owner).status_code == 204
        saved_after = gateway.get(
            f"{ROOT}/items", headers=paired, params={"tab": "saved"},
        ).raise_for_status().json()
        assert len(saved_after["items"]) == 1
        assert saved_after["items"][0]["url"] == ""
        assert saved_after["items"][0]["canonicalUrl"] == ""
        assert "CROSSSECRET888" not in json.dumps(saved_after)

        # Refresh Feed B with the identical HTTP 200 payload -> suppressed URL stays redacted!
        desktop.post(f"{ROOT}/refresh", headers=owner).raise_for_status()
        saved_refreshed = gateway.get(
            f"{ROOT}/items", headers=paired, params={"tab": "saved"},
        ).raise_for_status().json()
        assert len(saved_refreshed["items"]) == 1
        assert saved_refreshed["items"][0]["url"] == ""
        assert saved_refreshed["items"][0]["canonicalUrl"] == ""
        assert "CROSSSECRET888" not in json.dumps(saved_refreshed)

        ask_after = desktop.post(
            f"{ROOT}/items/ask", headers=owner, json={"itemIds": [item["id"]]},
        ).raise_for_status().json()
        assert ask_after["urls"] == []
        assert "CROSSSECRET888" not in json.dumps(ask_after)


def test_prepare_ask_brief_rejects_dismissed_while_ordinary_ask_allows_absent_starred_trending(
    client,
):
    from gunther.models import utc_now

    transport(client).responses[FEED] = response(rss(article("d1", url=PAPER, title="Trend Item")))
    sub = subscribe(client, request(FEED))
    item, = page(client)["items"]

    # Dismiss an unstarred item -> fromBrief=True returns 409.
    client.post(f"{ROOT}/items/state", json={"itemIds": [item["id"]], "state": "dismissed"})
    rejected = client.post(f"{ROOT}/items/ask", json={
        "itemIds": [item["id"]],
        "fromBrief": True,
        "expectedVersions": {item["id"]: item["versionDigest"]},
    })
    assert rejected.status_code == 409

    # Star it as a trending item that left the board -> ordinary Ask (fromBrief=False) succeeds.
    client.post(
        f"{ROOT}/items/state",
        json={"itemIds": [item["id"]], "state": "read", "bookmarked": True},
    )
    with sessions(client).begin() as session:
        session.get(FeedSubscription, sub["id"]).adapter = "trending"
        entry = session.scalar(select(Entry).where(
            Entry.subscription_id == sub["id"], Entry.item_id == item["id"],
        ))
        entry.absent_since = utc_now()

    ordinary = client.post(f"{ROOT}/items/ask", json={
        "itemIds": [item["id"]],
        "subscriptionId": sub["id"],
        "fromBrief": False,
    })
    assert ordinary.status_code == 200


def test_create_subscription_atomic_create_group_rolls_back_on_fetch_failure(client):
    from test_feeds import feed_service

    from gunther.schemas import FeedGroupCreateInput, FeedSubscriptionInput

    svc = feed_service(client)
    group_spec = FeedGroupCreateInput(name="Atomic Desk", focus="Track chips")

    # Failed fetch must create ZERO group.
    transport(client).responses[FEED_B] = WebFetchResponse(500, {}, b"")
    bad_payload = FeedSubscriptionInput(adapter="rss_atom", config={"url": FEED_B}).model_copy(
        update={"create_group": group_spec},
    )
    with pytest.raises(Exception):  # noqa: B017
        svc.create_subscription(bad_payload)
    assert client.get(f"{ROOT}/groups").raise_for_status().json() == []

    # Successful fetch creates BOTH the group and the grouped subscription atomically.
    transport(client).responses[FEED] = response(rss(article("a1", url=PAPER)))
    ok_payload = FeedSubscriptionInput(adapter="rss_atom", config={"url": FEED}).model_copy(
        update={"create_group": group_spec},
    )
    created = svc.create_subscription(ok_payload)
    groups = client.get(f"{ROOT}/groups").raise_for_status().json()
    assert len(groups) == 1
    assert groups[0]["name"] == "Atomic Desk"
    assert groups[0]["focus"] == "Track chips"
    assert created.group_id == groups[0]["id"]


def test_public_child_path_preserved_across_paired_api_ask_and_retire(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
):
    from fastapi.testclient import TestClient
    from test_device_pairing import SIDECAR_HEADERS, create_pairing, exchange_pairing, settings_for
    from test_feeds import Transport
    from test_web_capture import FakeResolver

    from gunther.main import create_app
    from gunther.pairing_exchange_guard import PairingExchangeGuard

    monkeypatch.setattr(feed_adapters, "HOST_INTERVAL", 0)
    monkeypatch.setattr(feed_adapters, "_hosts", {})
    listing_url = "https://site.example.org/archive/"
    child_url = "https://site.example.org/archive/dispatch"
    other_feed = "https://other.example.org/rss.xml"

    fetcher = Transport()
    resolver = FakeResolver({})
    fetcher.responses[listing_url] = response(
        "<html><head><title>Archive</title></head><body><main>"
        '<article><a href="/archive/dispatch">Dispatch from the archive</a></article>'
        '<article><a href="/archive/second">Second dispatch note</a></article>'
        "</main></body></html>",
        "text/html",
    )
    fetcher.responses[other_feed] = response(rss(
        f"<item><guid>child-1</guid><title>Dispatch</title><link>{child_url}</link>"
        f'<description><![CDATA[<p>Read <a href="{child_url}">full post</a></p>]]>'
        "</description></item>"
    ))

    settings = settings_for(tmp_path).model_copy(update={"library_root": tmp_path / "library"})
    guard = PairingExchangeGuard()
    desktop_app = create_app(
        settings, background_tasks=False, pairing_exchange_guard=guard,
        web_capture_fetcher=fetcher, web_capture_resolver=resolver,
    )
    gateway_app = create_app(
        settings, allow_sidecar_auth=False, background_tasks=False, pairing_exchange_guard=guard,
        web_capture_fetcher=fetcher, web_capture_resolver=resolver,
    )
    with TestClient(desktop_app) as desktop, TestClient(gateway_app) as gateway:
        cred = exchange_pairing(gateway, create_pairing(desktop))
        workspace = {"X-Gunther-Workspace-Id": str(cred["workspaceId"])}
        owner = {**workspace, **SIDECAR_HEADERS}
        paired = {**workspace, "Authorization": f"Bearer {cred['accessToken']}"}

        desktop.post(ROOT, headers=owner, json=request(other_feed)).raise_for_status()
        sub_archive = desktop.post(
            ROOT, headers=owner, json={"adapter": "page_links", "config": {"url": listing_url}},
        ).raise_for_status().json()

        items = gateway.get(f"{ROOT}/items", headers=paired).raise_for_status().json()["items"]
        dispatch = next(it for it in items if "dispatch" in it["url"])
        assert dispatch["url"] == child_url
        assert dispatch["canonicalUrl"] == child_url
        assert "█" not in dispatch["url"]
        assert any(
            lnk["url"] == child_url
            for blk in dispatch["blocks"]
            for lnk in blk.get("links", [])
        )

        ask_out = desktop.post(
            f"{ROOT}/items/ask", headers=owner, json={"itemIds": [dispatch["id"]]},
        ).raise_for_status().json()
        assert ask_out["urls"] == [child_url]
        assert "█" not in ask_out["feedContext"]

        # Retiring /archive/ must NOT corrupt /archive/dispatch links.
        assert desktop.delete(f"{ROOT}/{sub_archive['id']}", headers=owner).status_code == 204
        after = gateway.get(f"{ROOT}/items", headers=paired).raise_for_status().json()["items"]
        dispatch_after = next(it for it in after if it["id"] == dispatch["id"])
        assert dispatch_after["url"] == child_url
        assert dispatch_after["canonicalUrl"] == child_url
        assert any(
            lnk["url"] == child_url
            for blk in dispatch_after["blocks"]
            for lnk in blk.get("links", [])
        )


def test_encoded_redirector_inline_link_stripped_before_and_after_retire(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
):
    from urllib.parse import quote

    from fastapi.testclient import TestClient
    from test_device_pairing import SIDECAR_HEADERS, create_pairing, exchange_pairing, settings_for
    from test_feeds import Transport
    from test_web_capture import FakeResolver

    from gunther.main import create_app
    from gunther.pairing_exchange_guard import PairingExchangeGuard

    monkeypatch.setattr(feed_adapters, "HOST_INTERVAL", 0)
    monkeypatch.setattr(feed_adapters, "_hosts", {})
    secret_feed = "https://feeds.example.org/rss?token=INLINESECRET"
    redir = f"https://redir.example.org/go?next={quote(secret_feed, safe='')}"
    other_feed = "https://other.example.org/rss.xml"

    fetcher = Transport()
    resolver = FakeResolver({})
    fetcher.responses[secret_feed.partition("?")[0]] = response(
        rss("").replace(article(), ""),
    )
    fetcher.responses[other_feed] = response(rss(
        f"<item><guid>inl-1</guid><title>Public Story</title><link>{PAPER}</link>"
        f'<description><![CDATA[<p>Read <a href="{redir}">Visible label</a> now.</p>]]>'
        "</description></item>"
    ))

    settings = settings_for(tmp_path).model_copy(update={"library_root": tmp_path / "library"})
    guard = PairingExchangeGuard()
    desktop_app = create_app(
        settings, background_tasks=False, pairing_exchange_guard=guard,
        web_capture_fetcher=fetcher, web_capture_resolver=resolver,
    )
    gateway_app = create_app(
        settings, allow_sidecar_auth=False, background_tasks=False, pairing_exchange_guard=guard,
        web_capture_fetcher=fetcher, web_capture_resolver=resolver,
    )
    with TestClient(desktop_app) as desktop, TestClient(gateway_app) as gateway:
        cred = exchange_pairing(gateway, create_pairing(desktop))
        workspace = {"X-Gunther-Workspace-Id": str(cred["workspaceId"])}
        owner = {**workspace, **SIDECAR_HEADERS}
        paired = {**workspace, "Authorization": f"Bearer {cred['accessToken']}"}

        sub_a = desktop.post(
            ROOT, headers=owner, json=request(secret_feed),
        ).raise_for_status().json()
        desktop.post(ROOT, headers=owner, json=request(other_feed)).raise_for_status()

        before = gateway.get(f"{ROOT}/items", headers=paired).raise_for_status().json()["items"]
        assert len(before) == 1
        assert "INLINESECRET" not in json.dumps(before[0])
        assert "Visible label" in json.dumps(before[0]["blocks"])

        assert desktop.delete(f"{ROOT}/{sub_a['id']}", headers=owner).status_code == 204
        after = gateway.get(f"{ROOT}/items", headers=paired).raise_for_status().json()["items"]
        assert len(after) == 1
        assert "INLINESECRET" not in json.dumps(after[0])
        assert "Visible label" in json.dumps(after[0]["blocks"])


def test_truncated_html_comment_description_masks_trailing_endpoint_prefix(client):
    long_feed = "https://feeds.example.org/rss?token=SECRET&pad=" + ("a" * 180)
    description = f"<!--{'x' * 31920}-->{long_feed}"
    xml = rss(
        f"<item><guid>trunc-1</guid><title>Truncated</title><link>{PAPER}</link>"
        f"<description><![CDATA[{description}]]></description></item>"
    )
    transport(client).responses[long_feed.partition("?")[0]] = response(xml)
    subscribe(client, request(long_feed))
    item, = page(client)["items"]
    assert "SECRET" not in item["summary"]
    assert "feeds.example.org" not in item["summary"]
    assert "█" in item["summary"]

    ask_out = client.post(
        f"{ROOT}/items/ask", json={"itemIds": [item["id"]]},
    ).raise_for_status().json()
    assert "SECRET" not in ask_out["feedContext"]
    assert "feeds.example.org" not in ask_out["feedContext"]






