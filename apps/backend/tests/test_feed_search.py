"""Feed cards, live eligibility and strictly local evidence reads."""

import asyncio
import json
import socket
from dataclasses import replace
from datetime import UTC, datetime, timedelta, timezone
from types import SimpleNamespace
from urllib.parse import quote

import pytest
from sqlalchemy import delete, event, inspect, select, text, update

from gunther import feed_adapters, feed_search, feeds
from gunther.database import Base, create_database_engine, create_session_factory
from gunther.feed_adapters import FeedEntry as Observation
from gunther.feed_adapters import FeedHttp, FetchResult
from gunther.feed_search import (
    backfill_feed_search,
    delete_cards,
    ensure_schema,
    install_feed_search_schema,
    read_feed_item,
    replace_cards,
    search_feeds,
)
from gunther.feed_translate import card_source_digest
from gunther.migrations import MIGRATIONS, run_migrations
from gunther.models import FeedEntry, FeedGroup, FeedItem, FeedItemTranslation, FeedSubscription
from gunther.schemas import FeedReaderOut

NOW = datetime(2025, 8, 14, 14, 5)
PUBLIC = "https://paper.example.org/article/"


@pytest.fixture
def engine():
    engine = create_database_engine("sqlite+pysqlite:///:memory:")
    try:
        yield engine
    finally:
        engine.dispose()


@pytest.fixture
def db(engine):
    Base.metadata.create_all(engine)
    with create_session_factory(engine)() as session:
        yield session


@pytest.fixture
def service(db):
    return feeds.FeedService(
        SimpleNamespace(sessions=create_session_factory(db.get_bind())), None, FeedHttp(None, None),
    )


def stream(db, key="a", *, group=None, config=None, **fields):
    if group and not db.get(FeedGroup, group):
        db.add(FeedGroup(id=group, name=f"Private folder {group}", name_key=group))
        db.flush()
    subscription = FeedSubscription(
        id=key, title=f"Personal subscription {key}", config_json=json.dumps(config or {}),
        adapter=fields.pop("adapter", "rss_atom"), config_fingerprint=key, group_id=group,
        **fields,
    )
    db.add(subscription)
    db.flush()
    return subscription


def post(db, key, *subscriptions, extra=None, seen=NOW, **fields):
    if not subscriptions:
        subscriptions = [db.get(FeedSubscription, "a") or stream(db)]
    url = fields.pop("url", PUBLIC + key)
    item = FeedItem(
        id=key, url=url, canonical_url=fields.pop("canonical_url", url),
        title=fields.pop("title", f"Report {key}"), summary=fields.pop("summary", "The original."),
        extra_json=json.dumps(extra or {}), first_seen_at=seen, version_digest=f"version-{key}",
        **fields,
    )
    db.add(item)
    db.flush()
    for subscription in subscriptions:
        db.add(FeedEntry(subscription_id=subscription.id, item_id=item.id, guid=key))
    db.flush()
    return item


def find(db, query="", **kwargs):
    return [hit.item_id for hit in search_feeds(db, query, now=NOW, **kwargs).hits]


def translate(db, item, *, digest=None, language="zh", **body):
    db.add(FeedItemTranslation(
        item_id=item.id, scope="card", target_language=language,
        source_digest=digest or card_source_digest(item.title, item.summary),
        body_json=json.dumps(body), model="local",
    ))


def postings(db):
    return db.execute(text(
        "SELECT item_id, title, body FROM feed_search_map JOIN feed_search_fts "
        "ON feed_search_map.row_id = feed_search_fts.rowid ORDER BY item_id"
    )).all()


def test_migration_backfills_existing_cards_and_survives_vacuum(engine):
    run_migrations(engine, Base.metadata, MIGRATIONS[:46])
    factory = create_session_factory(engine)
    with factory.begin() as db:
        for i in range(5):
            post(db, str(i), extra={"_compacted": i == 2})
        translate(db, db.get(FeedItem, "3"), title="翻译")
    history = run_migrations(engine, Base.metadata)
    assert (history[46].version, history[46].name) == (47, "feed_search_index")
    with engine.begin() as con:
        install_feed_search_schema(con)
        assert backfill_feed_search(con, batch_size=2) == 4
    with engine.connect() as con:
        con.exec_driver_sql("VACUUM")
    with factory() as db:
        assert find(db, "翻译") == ["3"]
        delete_cards(db, ["3", "3"])
        assert find(db, "翻译") == []
        assert find(db, "report") == ["4", "1", "0"]


@pytest.mark.parametrize("raw", ['{"url":', '{"url":42}', '["legacy"]'])
def test_migration_defers_projection_until_malformed_subscription_is_repaired(engine, raw):
    run_migrations(engine, Base.metadata, MIGRATIONS[:46])
    factory = create_session_factory(engine)
    final = "https://poll.example.org/news?key=privatevalue"
    with factory.begin() as db:
        stream(db, "broken", enabled=False, final_url=final).config_json = raw
        post(db, "public", summary="Searchable text")
        post(db, "unsafe", url=final)
    assert run_migrations(engine, Base.metadata)[46].name == "feed_search_index"
    with factory.begin() as db:
        assert not postings(db)
        assert final in feeds._workspace_endpoint_urls(db).polling
        assert find(db, "searchable") == find(db, paired_device=True) == []
        with pytest.raises(LookupError):
            read_feed_item(db, "public")
        assert {sub.id for sub in feeds._subscriptions(db)} == {"broken", "a"}
        db.get(FeedSubscription, "broken").config_json = json.dumps({"url": PUBLIC + "feed"})
        db.flush()
        assert find(db, "searchable") == find(db, paired_device=True) == ["public"]


def test_bare_schema_install_is_atomic_idempotent_and_repairs_stale_state(db):
    post(db, "first")
    db.commit()
    ensure_schema(db)
    assert len(postings(db)) == 1
    db.rollback()
    assert not inspect(db.connection()).has_table("feed_search_state")
    ensure_schema(db)
    db.commit()
    changes = db.connection().connection.driver_connection.total_changes
    ensure_schema(db)
    assert db.connection().connection.driver_connection.total_changes == changes
    db.execute(text("UPDATE feed_search_state SET value = 'old'"))
    db.execute(text("DELETE FROM feed_search_fts"))
    ensure_schema(db)
    assert find(db, "first") == ["first"]
    db.execute(text("DROP TABLE feed_search_map"))
    ensure_schema(db)
    assert len(postings(db)) == 1
    assert backfill_feed_search(db, batch_size=1) == 1


def test_index_replacement_uses_final_sql_and_rolls_back_with_item(db):
    item = post(db, "one")
    ensure_schema(db)
    db.commit()
    db.execute(update(FeedItem).values(title="Revised").execution_options(synchronize_session=False))
    assert item.title == "Report one"
    replace_cards(db, iter(["one", "one", "removed"]))
    assert find(db, "revised") == ["one"]
    assert find(db, "report") == []
    assert len(postings(db)) == 1
    db.rollback()
    assert find(db, "report") == ["one"]
    db.execute(delete(FeedItem))
    delete_cards(db, ["one"])
    assert not postings(db)
    db.rollback()
    assert find(db, "report") == ["one"]


def test_poll_hooks_cover_refresh_compaction_restore_and_orphan_deletion(db, monkeypatch):
    sub = stream(db)
    monkeypatch.setattr(feeds, "utc_now", lambda: NOW)

    def poll(title, summary="Biochemistry"):
        entry = Observation("guid", PUBLIC + "one", title, summary)
        return feeds._publish(db, sub, FetchResult(entries=(entry,)))

    poll("First")
    item = db.scalar(select(FeedItem))
    assert find(db, "first") == [item.id]
    poll("Revised")
    assert find(db, "first") == []
    assert find(db, "revised") == [item.id]
    version = item.version_digest
    with monkeypatch.context() as m:
        m.setattr(feed_search, "replace_cards", lambda *_: pytest.fail("unchanged card"))
        poll("Revised")
    item.first_seen_at = NOW - timedelta(days=8)
    item.state = "dismissed"
    db.flush()
    feeds._publish(db, sub, FetchResult(not_modified=True))
    assert not postings(db)
    db.expire_all()
    item.state = "read"
    assert find(db, days=9) == []
    poll("Revised")
    assert item.version_digest == version
    assert find(db, "biochemistry", days=9) == [item.id]
    db.execute(delete(FeedEntry))
    feeds._drop_orphans(db, [item.id])
    assert not postings(db)


def test_card_tokenization_identifiers_and_quoted_fts(db):
    post(
        db, "x", title="信号芯片GPT-6新药金属 かな文字 카메라 𠀀𠀁𠀂",
        summary="CAFÉ cell-type q–fin ＡＩ",
        identifiers_json=json.dumps(["arxiv:2501.01234", "pmid:812345"]),
        authors_json=json.dumps(["Zoë"]), venue="Proceedings",
        extra={"doi": "10.1038/ABC-42", "_reader": {"blocks": [{"text": "invisible"}]}},
    )
    post(db, "y", title="芯 与 片", summary="Other")
    for query in (
        "芯片", "药", "金", "かな", "메라", "𠀀𠀁", "𠀁", "GPT6", "ＧＰＴ－６", "AI",
        "cafe", "cell-type", "celltype", "q-fin", "zoe", "proceedings", "2501.01234",
        "arXiv:2501.01234v2", "10.1038/abc-42", "doi:10.1038/ABC-42", "812345",
    ):
        assert find(db, query) == ["x"], query
    assert find(db, "芯片GPT-6")[0] == "x"
    assert find(db, "芯") == ["y", "x"]
    assert find(db, '"() : * + -') == []
    assert find(db, "invisible") == []
    assert find(db, "unrelated") == []
    assert find(db) == ["y", "x"]


@pytest.mark.parametrize("bad", [
    {"query": "  \n"}, {"days": 0}, {"days": 366}, {"days": True}, {"limit": 13},
    {"limit": 0}, {"limit": 1.5},
])
def test_invalid_query_bounds(db, bad):
    with pytest.raises(ValueError):
        search_feeds(db, **{"query": "", **bad})


def test_ranking_and_excerpt_keep_original_spelling(db):
    original = "ß " * 600 + "CAFÉ cell-type" + " suffix" * 300
    post(db, "new", title="Café today")
    post(db, "old", seen=NOW - timedelta(days=4), title="Paper", summary=original)
    post(db, "top", seen=NOW - timedelta(days=5), title="Café celltype")
    result = search_feeds(db, "cafe cell-type", now=NOW, limit=2)
    assert [h.item_id for h in result.hits] == ["top", "old"]
    assert result.truncated
    excerpt = result.hits[1].snippet
    assert "CAFÉ cell-type" in excerpt and excerpt in original and len(excerpt) <= 900
    assert not search_feeds(db, "cafe cell-type", now=NOW, limit=3).truncated


def test_exact_work_identity_beats_a_newer_title_that_mentions_it(db):
    post(db, "mention", title="Comment on 10.1038/new-7 and 2501.01234")
    post(db, "work", seen=NOW - timedelta(days=2), extra={"doi": "10.1038/NEW-7", "pmid": 8135},
         identifiers_json=json.dumps(["arxiv:2501.01234"]))
    assert find(db, "10.1038/new-7") == ["work", "mention"]
    assert find(db, "2501.01234") == ["work", "mention"]
    assert find(db, "pmid:8135") == ["work"]


def test_translation_writes_and_retirement_reindex_in_same_transaction(db, service):
    item = post(db, "work", title="Semiconductors", summary="Original prose")
    translate(db, item, digest="obsolete", title="过时")
    ensure_schema(db)
    assert find(db, "过时") == []
    source = feeds._TranslationSource.card(item)
    db.commit()
    service._store_translations(
        [source], "card", "zh", {item.id: {"title": "半导体", "summary": "芯片"}},
        "local", "feed",
    )
    hit, = search_feeds(db, "芯片", now=NOW).hits
    assert hit.matched_via_translation and hit.snippet == item.summary and hit.title == item.title
    assert not search_feeds(db, "semiconductors", now=NOW).hits[0].matched_via_translation
    read = read_feed_item(db, item.id)
    assert read.text == item.summary and "芯片" in read.translation_note
    # The stored posting is not proof that the current original still matches the translation.
    item.summary = "Original prose revised"
    assert not find(db, "芯片")
    assert read_feed_item(db, item.id).translation_note is None
    item.summary = "Original prose"
    item.venue = "https://feed.example.org/retired"
    feeds._scrub_retired_endpoints(db, [item.id], {item.venue})
    assert not find(db, "芯片") and "芯片" not in str(postings(db))


def test_window_uses_publication_else_discovery_with_inclusive_utc_bounds(db):
    sub = stream(db, last_fetched_at=NOW)
    post(db, "old", sub, published_at=NOW - timedelta(days=30), last_seen_at=NOW)
    post(db, "future", sub, published_at=NOW + timedelta(seconds=1))
    post(db, "notyet", sub, seen=NOW + timedelta(seconds=1), published_at=NOW)
    post(db, "undated", sub, published_text="August", seen=NOW - timedelta(days=1))
    post(db, "edge", sub, published_at=NOW - timedelta(days=7), venue="Journal")
    post(db, "today", sub, published_at=NOW)
    now = NOW.replace(tzinfo=UTC).astimezone(timezone(timedelta(hours=8)))
    result = search_feeds(db, "", now=now)
    assert [h.item_id for h in result.hits] == ["today", "undated", "edge"]
    assert find(db, "report") == ["today", "undated", "edge"]
    assert result.as_of_utc == result.last_successful_poll_at == NOW.replace(tzinfo=UTC).isoformat()
    assert result.window_start_utc == (NOW - timedelta(days=7)).replace(tzinfo=UTC).isoformat()
    _, undated, edge = result.hits
    assert undated.published_at is None and undated.published_text == "August"
    assert undated.locator == "paper.example.org · Seen 2025-08-13"
    assert edge.locator == "Journal · 2025-08-07"
    assert edge.version_digest == "version-edge"


def test_membership_and_visibility_are_live_before_limit(db):
    early = NOW - timedelta(days=3)
    a = stream(db, "a", group="first", last_fetched_at=early)
    b = stream(db, "b", group="other", last_fetched_at=NOW, category="trending")
    off = stream(db, "off", group="first", enabled=False, last_fetched_at=NOW)
    post(db, "shared", a, b, seen=early)
    post(db, "other", b)
    post(db, "off", off)
    post(db, "dismissed", a, state="dismissed")
    post(db, "pinned", a, state="dismissed", bookmarked=True)
    post(db, "absent", b)
    post(db, "suppressed", a, extra={"_redacted_url": True})
    post(db, "compacted", a, extra={"_compacted": True})
    post(db, "orphan", a, bookmarked=True)
    db.execute(delete(FeedEntry).where(FeedEntry.item_id == "orphan"))
    db.execute(update(FeedEntry).where(FeedEntry.item_id.in_(["absent", "shared"]))
               .values(absent_since=NOW))
    assert find(db, "report") == ["pinned", "other", "shared"]
    assert find(db, group_ids=["other"]) == ["other"]
    assert find(db, group_ids=[]) == find(db, group_ids=["missing"]) == []
    scoped = search_feeds(db, "report", group_ids=["first"], now=NOW, limit=2)
    assert [h.item_id for h in scoped.hits] == ["pinned", "shared"]
    assert scoped.last_successful_poll_at == early.replace(tzinfo=UTC).isoformat()
    assert not scoped.truncated
    with pytest.raises(LookupError):
        read_feed_item(db, "shared", group_ids=["other"])
    with pytest.raises(PermissionError):
        search_feeds(db, "", paired_device=True, group_ids=["other"])
    db.execute(update(FeedEntry).values(absent_since=None))
    assert find(db, group_ids=["first", "other"]).count("shared") == 1
    a.enabled = False
    assert find(db, "report", group_ids=["first"]) == []
    for key in ["pinned", "orphan", "compacted", "suppressed"]:
        with pytest.raises(LookupError):
            read_feed_item(db, key)


def test_privacy_is_shared_rechecked_and_precedes_clipping_and_limit(db, monkeypatch):
    poll = "https://poll.example.org/feed?access=privatevalue"
    final = "https://poll.example.org/today"
    previous = "https://poll.example.org/previous"
    origin = "https://bridge.example.org/mount"
    active = "http://127.0.0.1:1200"
    monkeypatch.setenv("NCBI_API_KEY", "providercredential")
    db.info["feed_settings"] = lambda: SimpleNamespace(
        feed_bridge_url=active, feed_bridge_access_key="bridgecredential",
        tavily_api_key="searchcredential",
    )
    sub = stream(db, group="local")
    item = post(
        db, "visible", sub, seen=NOW - timedelta(days=1),
        title=f"Visible {poll}", summary="original " * 98 + previous, venue=f"{origin}/venue",
        published_text="providercredential", authors_json='["searchcredential"]',
        identifiers_json=json.dumps(["url:https://example.org/hiddentoken"]),
        extra={"config": "hiddenconfig", "_blocks": [
            {"kind": "paragraph", "text": "Readable."},
            {"kind": "paragraph", "text": "bridgecredential"},
            {"kind": "paragraph", "text": f"{active}/private"},
            {"kind": "paragraph", "text": "Endpoint " + final},
        ]},
    )
    translate(db, item, title=f"Translated {quote(origin, safe='')}", summary="searchcredential")
    # New endpoint ownership must hide already indexed cards, even from another group.
    post(db, "unsafe", sub, url=poll)
    post(db, "nested", sub, canonical_url=PUBLIC + "?redirect=" + quote(poll, safe=""))
    post(db, "bridge", sub, url=f"{origin}/entry")
    post(db, "private", sub, url="http://127.0.0.1/private")
    post(db, "credential", sub, url=PUBLIC + "?signature=bridgecredential")
    ensure_schema(db)
    stream(db, "hidden", config={"url": poll, "_previous_final_url": previous}, final_url=final,
           enabled=False)
    stream(db, "history", adapter="rsshub", config={"bridgeOrigin": origin}, enabled=False)
    for paired in [False, True]:
        for query in ["", "visible"]:
            result = search_feeds(db, query, now=NOW, limit=1, paired_device=paired)
            hit, = result.hits
            assert not result.truncated and hit.item_id == "visible"
            assert hit.published_text is None and hit.publisher == "paper.example.org"
            read = read_feed_item(db, hit.item_id, paired_device=paired)
            assert read.text.startswith("Readable.") and read.translation_note is None
            for forbidden in (
                "poll.example.org", "privatevalue", "bridge.example.org", "127.0.0.1",
                "credential", "Private folder", "Personal subscription",
            ):
                assert forbidden not in repr((hit, read))
        for key in ("unsafe", "nested", "bridge", "private", "credential"):
            with pytest.raises(LookupError):
                read_feed_item(db, key, paired_device=paired)
    replace_cards(db, [item.id])
    card = next(row for row in postings(db) if row.item_id == item.id)
    for term in ("privatevalue", "credential", "hiddenconfig", "hiddentoken", "readable",
                 "subscription", "folder", "example", "translated"):
        assert term not in str(card)
    assert find(db, "privatevalue") == []


def test_endpoint_scan_bounds_candidate_spans_and_total_work(monkeypatch):
    poll = "https://poll.example.org/feed?token=privatevalue"
    link = PUBLIC + "article"
    listing = ",".join([link] * (feed_adapters.MAX_CONTENT // (len(link) + 1)))
    identity = feed_adapters._endpoint_identity
    scanned = 0
    compiled = 0

    def measure(value):
        nonlocal scanned, compiled
        if value == poll:
            compiled += 1
        else:
            assert len(value) <= feed_adapters.MAX_WEB_URL_LENGTH
            scanned += len(value)
        return identity(value)

    monkeypatch.setattr(feed_adapters, "_endpoint_identity", measure)
    assert not feed_adapters.url_exposes_endpoint(listing, {poll})
    assert scanned <= len(listing) and compiled == 1
    for delimiter in (",", ";", ")", "]", " ", ">", '"'):
        assert feed_adapters.url_exposes_endpoint(poll + delimiter + link, {poll})
    oversized = PUBLIC + "x" * feed_adapters.MAX_WEB_URL_LENGTH
    nested = "https://" * (feed_adapters.MAX_WEB_URL_LENGTH // len("https://"))
    for unsafe in (oversized, nested, listing * 4):
        assert feed_adapters.url_exposes_endpoint(unsafe, {poll})
        assert feed_adapters.redact_endpoint_text(unsafe, {poll}) == ""


def test_nested_polling_urls_are_checked_in_both_paths_without_hiding_children(db):
    listing = "https://poll.example.org/archive/"
    poll = listing + "?key=privatevalue"
    stream(db, "private", config={"url": poll}, final_url=listing, enabled=False)
    encoded = quote(poll, safe="")
    post(db, "raw", url=PUBLIC + poll)
    post(db, "wrapped", url=PUBLIC + encoded + "?viewer=1")
    post(db, "canonical", canonical_url=PUBLIC + quote(encoded, safe=""))
    post(db, "segment", url=PUBLIC + encoded + "/preview")
    post(db, "direct", url=listing + "dispatch")
    post(db, "child", url=PUBLIC + quote(listing + "dispatch", safe=""))
    assert feed_adapters.url_exposes_endpoint(PUBLIC + encoded, {poll})
    assert feed_adapters.url_exposes_endpoint(PUBLIC + encoded + "/preview", {poll})
    assert not feed_adapters.url_exposes_endpoint(listing + "article/preview", {listing})
    assert not feed_adapters.url_exposes_endpoint(PUBLIC + encoded + "more", {poll})
    for paired in (False, True):
        for query in ("", "report"):
            assert find(db, query, paired_device=paired) == ["direct", "child"]
        for key in ("raw", "wrapped", "canonical", "segment"):
            with pytest.raises(LookupError):
                read_feed_item(db, key, paired_device=paired)


def test_retiring_endpoint_scrubs_encoded_text_caches_and_postings_atomically(
    db, service, monkeypatch,
):
    poll = "https://poll.example.org/feed?key=privatevalue"
    wrapped = PUBLIC + quote(poll, safe="")
    blocks = [{"kind": "paragraph", "text": wrapped}]
    reader = {
        "item_id": "survivor", "title": "Reader", "blocks": blocks,
        "content_digest": feeds._reader_digest("Reader", blocks),
    }
    item = post(db, "survivor", title="Public report", summary=quote(poll, safe=""), extra={
        "_reader": reader, "_blocks": [*blocks, {"kind": "paragraph", "text": "Safe prose"}],
    })
    translate(db, item, title="Obsolete")
    translate(db, post(db, "translated"), title=quote(poll, safe=""))
    post(db, "hidden", canonical_url=wrapped)
    ensure_schema(db)
    assert "privatevalue" in str(postings(db))
    stream(db, "retiring", config={"url": poll})
    db.commit()

    def fail_publish(session, ids):
        assert set(ids) == {"survivor", "translated", "hidden"}
        replace_cards(session, ids)
        raise RuntimeError("Interrupt after indexing")

    with monkeypatch.context() as m:
        m.setattr(feed_search, "replace_cards", fail_publish)
        with pytest.raises(RuntimeError, match="Interrupt"):
            service.delete_subscription("retiring")
    db.expire_all()
    assert db.get(FeedSubscription, "retiring") and "privatevalue" in item.summary
    assert "privatevalue" in str(postings(db))
    db.rollback()
    service.delete_subscription("retiring")
    db.expire_all()
    assert db.get(FeedSubscription, "retiring") is None
    assert db.scalar(select(FeedItemTranslation)) is None
    assert "_reader" not in json.loads(item.extra_json)
    assert not db.get(FeedItem, "hidden").canonical_url
    assert "privatevalue" not in str((item.summary, item.extra_json, postings(db)))
    assert not find(db, "obsolete")
    for paired in (False, True):
        hit, = search_feeds(db, "public", now=NOW, paired_device=paired).hits
        read = read_feed_item(db, hit.item_id, paired_device=paired)
        assert read.text == "Safe prose" and read.translation_note is None
        assert "privatevalue" not in str((hit, read))


def test_repoll_and_reader_cannot_restore_retired_text_or_resources(db, service, monkeypatch):
    monkeypatch.setattr(feeds, "utc_now", lambda: NOW)
    poll = "https://poll.example.org/feed?access=privatevalue"
    encoded = quote(poll, safe="")
    wrapped = PUBLIC + encoded + "/preview"
    stream(db, "private", config={"url": poll})
    public = stream(db, "survivor")
    blocks = (
        {"kind": "paragraph", "text": "Public observations."},
        {"kind": "paragraph", "text": f"Read {encoded}", "runs": [
            {"start": 0, "end": 4, "marks": ["strong"]},
        ]},
        {"kind": "image", "url": wrapped},
    )
    raw = Observation(
        "guid", PUBLIC + "one", "Observations", "Read " + encoded, blocks=blocks,
        authors=(encoded,), venue=wrapped, depth="body",
    )
    response = FetchResult(entries=(raw,))
    feeds._publish(db, public, response)
    item = db.scalar(select(FeedItem))
    assert "privatevalue" in item.summary
    db.commit()
    service.delete_subscription("private")
    db.expire_all()
    version = item.version_digest
    extra = json.loads(item.extra_json)
    assert extra["_suppressed_endpoint_hashes"]
    assert "poll.example.org" not in item.extra_json
    feeds._publish(db, public, response)
    assert item.version_digest == version
    assert "privatevalue" not in str((
        item.summary, item.venue, item.authors_json, item.extra_json, postings(db),
    ))
    assert not find(db, "privatevalue")
    assert read_feed_item(db, item.id).text == "Public observations."
    # A genuine publisher update must still replace the sanitized posting.
    updated = replace(raw, title="Revised report", summary=wrapped, published_text=encoded)
    feeds._publish(db, public, FetchResult(entries=(updated,)))
    assert item.version_digest != version and find(db, "revised") == [item.id]
    assert "privatevalue" not in str((item.summary, item.published_text, postings(db)))
    db.commit()

    def fetch(http, row):
        return FeedReaderOut(
            item_id=row.id, url=row.url, final_url=row.url, host="paper.example.org",
            title=encoded, blocks=list(blocks),
        ), False

    monkeypatch.setattr(feeds, "_fetch_reader", fetch)
    first = asyncio.run(service.load_reader(item.id))
    cached = asyncio.run(service.load_reader(item.id, mode="cache_only"))
    assert not first.cached and cached.cached and cached.content_digest == first.content_digest
    db.expire_all()
    assert "privatevalue" not in str((first, cached, item.extra_json))
    assert read_feed_item(db, item.id).text == "Public observations."


def test_displaced_redirect_is_scrubbed_before_its_identity_is_lost(db, monkeypatch):
    monkeypatch.setattr(feeds, "utc_now", lambda: NOW)
    first, second, third = (f"https://poll.example.org/rss?key=private{i}" for i in range(3))
    stream_a = stream(db, "private", final_url=first)
    feeds._publish(db, stream_a, FetchResult(final_url=second))
    item = post(db, "later", summary="See " + quote(first, safe=""))
    translate(db, item, title="Obsolete")
    ensure_schema(db)
    assert find(db, "obsolete") == [item.id]
    feeds._publish(db, stream_a, FetchResult(final_url=third))
    assert json.loads(stream_a.config_json)["_previous_final_url"] == second
    assert "private0" not in str((item.summary, item.extra_json, postings(db)))
    assert db.scalar(select(FeedItemTranslation)) is None and not find(db, "obsolete")
    assert "private0" not in repr(search_feeds(db, "", now=NOW, paired_device=True))


def test_only_last_subscription_retires_shared_bridge_and_its_descendants(db, service):
    origin = "https://bridge.example.org/mount"
    private = origin + "/source/news?token=retiredvalue"
    for key, mount in (("first", origin), ("last", origin + "/")):
        stream(db, key, adapter="rsshub", config={"bridgeOrigin": mount, "route": key})
    direct = post(db, "direct", url=private)
    mention = post(db, "mention", summary=quote(private, safe=""))
    sibling = post(db, "sibling", url=origin + "-public/story")
    translate(db, mention, title="Obsolete")
    ensure_schema(db)
    db.commit()
    service.delete_subscription("first")
    db.expire_all()
    assert direct.url == private and "retiredvalue" in mention.summary
    assert find(db, paired_device=True) == ["sibling", "mention"]
    db.rollback()
    service.delete_subscription("last")
    db.expire_all()
    assert direct.url == direct.canonical_url == ""
    assert "retiredvalue" not in str((mention.summary, mention.extra_json, postings(db)))
    assert not find(db, "obsolete") and direct.id not in find(db)
    assert sibling.url == origin + "-public/story"
    assert find(db, paired_device=True) == ["sibling", "mention"]


def test_local_read_rejects_revised_guid_and_distinguishes_native_depth(db, monkeypatch):
    monkeypatch.setattr(feeds, "utc_now", lambda: NOW)
    sub = stream(db)

    def publish(**fields):
        entry = feed_adapters._entry(PUBLIC + "paper", guid="same", title="Survey", **fields)
        feeds._publish(db, sub, FetchResult(entries=(entry,)))
        hit, = search_feeds(db, "", now=NOW).hits
        return hit

    first = publish(summary="Description only")
    read = read_feed_item(db, first.item_id, expected_version=first.version_digest)
    assert read.content_depth == "summary_only" and not read.truncated
    second = publish(content="<p>Abstract</p><p>Methods</p>", depth="abstract")
    assert second.item_id == first.item_id and second.version_digest != first.version_digest
    with pytest.raises(ValueError, match="This feed item changed since it was found"):
        read_feed_item(db, first.item_id, expected_version=first.version_digest)
    read = read_feed_item(db, second.item_id, expected_version=second.version_digest, max_chars=8)
    assert read.text == "Abstract" and read.content_depth == "summary_only" and read.truncated
    third = publish(content="<p>Body</p><p>Results</p>", metadata={"truncated": True})
    read = read_feed_item(db, third.item_id)
    assert read.content_depth == "cached_article" and read.truncated


def test_upstream_truncation_and_unverified_reader_fallback(db):
    blocks = [{"kind": "paragraph", "text": "Reader body"}]
    reader = {
        "item_id": "article", "title": "Reader", "blocks": blocks, "truncated": True,
        "content_digest": feeds._reader_digest("Reader", blocks),
    }
    post(db, "article", extra={"_reader": reader})
    post(db, "summary", extra={"truncated": True, "_reader": {"blocks": blocks}})
    article = read_feed_item(db, "article")
    assert article.content_depth == "cached_article" and article.truncated
    summary = read_feed_item(db, "summary")
    assert summary.text == "The original." and summary.content_depth == "summary_only"
    assert summary.truncated


def test_local_read_prefers_valid_reader_then_native_then_summary_without_writes(db, monkeypatch):
    blocks = [{"kind": "paragraph", "text": "Cached prose " * 600}]
    reader = {
        "item_id": "one", "url": PUBLIC + "one", "title": "From cache", "blocks": blocks,
        "content_digest": feeds._reader_digest("From cache", blocks),
    }
    native = [
        {"kind": "list", "items": ["First", "Second"]},
        {"kind": "table", "headers": ["A"], "rows": [["B"]]},
    ]
    post(db, "one", extra={"_reader": reader, "_blocks": native})
    post(db, "two", depth="body", extra={"_reader": reader, "_blocks": native})
    post(db, "three", extra={"_reader": {"blocks": "invalid"}})
    post(db, "four", extra={"_reader": {**reader, "item_id": "four", "content_digest": "stale"}})
    post(db, "five", extra={"_reader": {**reader, "item_id": "five", "final_url": "file:///x"}})
    for key in ("one", "two"):
        db.add(FeedItemTranslation(
            item_id=key, scope="article", target_language="zh", model="local",
            source_digest=reader["content_digest"],
            body_json=json.dumps({"blocks": [{"index": 0, "text": "译文"}]}),
        ))
    db.commit()

    def unexpected(*args, **kwargs):
        pytest.fail("Local evidence reads cannot use the network or call the reader service")

    # Public URL validation uses AI_NUMERICHOST for local parsing of legacy IP literals.
    getaddrinfo = socket.getaddrinfo

    def numeric_only(host, port, *, flags):
        assert flags & socket.AI_NUMERICHOST
        return getaddrinfo(host, port, flags=flags)

    monkeypatch.setattr(socket, "getaddrinfo", numeric_only)
    monkeypatch.setattr(socket, "create_connection", unexpected)
    monkeypatch.setattr(feeds.FeedService, "load_reader", unexpected)
    monkeypatch.setattr(feeds.FeedService, "_translate", unexpected)
    pending = FeedGroup(id="pending", name="Never flushed", name_key="pending")
    db.add(pending)
    statements = []
    event.listen(db.get_bind(), "before_cursor_execute", lambda c, cur, sql, *args:
                 statements.append(sql.split()[0]))
    cached = read_feed_item(db, "one", max_chars=16)
    assert cached.content_depth == "cached_article" and cached.text == blocks[0]["text"][:16]
    assert "译文" in cached.translation_note and "译文" not in cached.text
    assert cached.truncated and len(read_feed_item(db, "one", max_chars=12000).text) == 6000
    assert cached.locator == "paper.example.org · Seen 2025-08-14"
    fallback = read_feed_item(db, "two")
    assert fallback.content_depth == "cached_article" and not fallback.truncated
    assert fallback.translation_note is None
    assert fallback.text == "First\n\nSecond\n\nA\n\nB"
    for key in ["three", "four", "five"]:
        summary = read_feed_item(db, key)
        assert summary.text == "The original." and summary.content_depth == "summary_only"
    with pytest.raises(LookupError):
        read_feed_item(db, "gone")
    assert set(statements) <= {"SELECT", "BEGIN"}
    assert pending in db.new


def test_bounded_url_stripping_preserves_adjacent_chinese_prose(db):
    post(
        db,
        "mixed",
        title="研究速递",
        summary="详见 https://example.com/a，该研究指出量子计算取得新突破。",
    )
    ensure_schema(db)
    assert find(db, "该研究") == ["mixed"]
    assert find(db, "量子") == ["mixed"]
    assert find(db, "example") == []


def test_schema_version_bump_rebuilds_stale_v1_index_once(db, monkeypatch):
    post(
        db,
        "mixed",
        title="研究速递",
        summary="详见 https://example.com/a，该研究指出量子计算取得新突破。",
    )
    ensure_schema(db)
    # Simulate an older version "1" workspace without rebuilding until ensure_schema runs.
    db.execute(text("UPDATE feed_search_state SET value='1' WHERE key='schema_version'"))
    db.execute(text("DELETE FROM feed_search_fts"))
    db.execute(text("DELETE FROM feed_search_map"))
    calls = 0
    real_backfill = feed_search.backfill_feed_search

    def counted(*args, **kwargs):
        nonlocal calls
        calls += 1
        return real_backfill(*args, **kwargs)

    monkeypatch.setattr(feed_search, "backfill_feed_search", counted)
    ensure_schema(db)
    assert calls == 1
    assert find(db, "量子") == ["mixed"]
    ensure_schema(db)
    assert calls == 1


def test_two_connection_concurrent_fts_v2_upgrade(tmp_path, monkeypatch):
    from threading import Barrier, Lock, Thread

    engine = create_database_engine(f"sqlite+pysqlite:///{tmp_path / 'fts.sqlite'}")
    try:
        Base.metadata.create_all(engine)
        factory = create_session_factory(engine)
        with factory.begin() as session:
            post(session, "mixed", title="研究", summary="详见 https://example.com/a，量子突破")
        with factory.begin() as session:
            install_feed_search_schema(session.connection())
            session.execute(text(
                "INSERT OR REPLACE INTO feed_search_state VALUES ('schema_version', '1')"
            ))

        backfills = 0
        lock = Lock()
        real_backfill = feed_search.backfill_feed_search

        def counted(*args, **kwargs):
            nonlocal backfills
            with lock:
                backfills += 1
            return real_backfill(*args, **kwargs)

        monkeypatch.setattr(feed_search, "backfill_feed_search", counted)
        barrier = Barrier(2)
        errors: list[BaseException] = []

        def worker():
            try:
                with factory() as session:
                    barrier.wait(timeout=5)
                    ensure_schema(session)
                    session.commit()
                    assert find(session, "量子") == ["mixed"]
            except BaseException as exc:  # noqa: BLE001
                errors.append(exc)

        t1, t2 = Thread(target=worker), Thread(target=worker)
        t1.start()
        t2.start()
        t1.join(timeout=10)
        t2.join(timeout=10)
        assert not errors
        assert backfills == 1
        with factory() as session:
            assert session.connection().exec_driver_sql(
                "SELECT value FROM feed_search_state WHERE key='schema_version'"
            ).scalar() == "2"
    finally:
        engine.dispose()


def test_two_connection_concurrent_search_feeds_upgrades_v1_to_v2(tmp_path):
    from threading import Barrier, Thread

    engine = create_database_engine(f"sqlite+pysqlite:///{tmp_path / 'search_fts.sqlite'}")
    try:
        Base.metadata.create_all(engine)
        factory = create_session_factory(engine)
        with factory.begin() as session:
            post(session, "mixed", title="研究", summary="详见 https://example.com/a，量子突破")
        with factory.begin() as session:
            install_feed_search_schema(session.connection())
            session.execute(text(
                "INSERT OR REPLACE INTO feed_search_state VALUES ('schema_version', '1')"
            ))

        barrier = Barrier(2)
        results: list[list[str]] = []
        errors: list[BaseException] = []

        def worker():
            try:
                with factory() as session:
                    barrier.wait(timeout=5)
                    hits = search_feeds(session, "量子", now=NOW).hits
                    results.append([h.item_id for h in hits])
            except BaseException as exc:  # noqa: BLE001
                errors.append(exc)

        t1, t2 = Thread(target=worker), Thread(target=worker)
        t1.start()
        t2.start()
        t1.join(timeout=10)
        t2.join(timeout=10)
        assert not errors
        assert results == [["mixed"], ["mixed"]]
    finally:
        engine.dispose()
