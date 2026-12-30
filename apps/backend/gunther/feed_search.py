"""Synchronous card search and local, original-language evidence for Ask."""

from __future__ import annotations

import json
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from itertools import batched, islice
from typing import Literal

from sqlalchemy import Connection, String, column, func, or_, select, table, text
from sqlalchemy.orm import Session

from gunther.content import feed_excerpt, feed_search_tokens
from gunther.feed_language import block_text
from gunther.feed_translate import article_source_digest, card_source_digest, strip_bounded_urls
from gunther.library_lookup import normalize_feed_identifiers
from gunther.models import FeedEntry, FeedItem, FeedItemTranslation, FeedSubscription, utc_now

CONTEXT_CHARS = 6000
SNIPPET_CHARS = 900
_VERSION = "2"
_BATCH = 200
_EFFECTIVE = func.coalesce(FeedItem.published_at, FeedItem.first_seen_at)
_MAP = table("feed_search_map", column("row_id"), column("item_id"))
_FTS = table("feed_search_fts", column("rowid"), column("title", String), column("body", String))


@dataclass(frozen=True)
class FeedHit:
    item_id: str
    title: str
    publisher: str
    published_at: datetime | None
    published_text: str | None
    first_seen_at: datetime
    url: str | None
    snippet: str
    locator: str
    version_digest: str
    matched_via_translation: bool = False


@dataclass(frozen=True)
class FeedSearchResult:
    hits: list[FeedHit]
    as_of_utc: str
    window_start_utc: str
    last_successful_poll_at: str | None
    truncated: bool = False


@dataclass(frozen=True)
class FeedReadResult:
    text: str
    locator: str
    content_depth: Literal["cached_article", "summary_only"]
    truncated: bool = False
    translation_note: str | None = None


def install_feed_search_schema(connection: Connection) -> None:
    names = connection.exec_driver_sql(
        "SELECT name FROM sqlite_schema WHERE name GLOB 'feed_search_*'"
    ).scalars()
    required = {"feed_search_map", "feed_search_fts", "feed_search_state", "feed_search_time"}
    if required <= set(names):
        return
    # SQLite's legacy driver can commit a standalone SAVEPOINT on release.
    if not connection.connection.driver_connection.in_transaction:
        connection.exec_driver_sql("BEGIN IMMEDIATE")
    with connection.begin_nested():
        for sql in (
            "CREATE VIRTUAL TABLE IF NOT EXISTS feed_search_fts USING fts5("
            "title, body, tokenize='unicode61')",
            "CREATE TABLE IF NOT EXISTS feed_search_map("
            "row_id INTEGER PRIMARY KEY, item_id TEXT NOT NULL UNIQUE)",
            "CREATE TABLE IF NOT EXISTS feed_search_state("
            "key TEXT PRIMARY KEY, value TEXT NOT NULL)",
            "CREATE INDEX IF NOT EXISTS feed_search_time ON feed_items("
            "coalesce(published_at, first_seen_at), first_seen_at, id)",
            "DELETE FROM feed_search_state WHERE key='schema_version'",
        ):
            connection.exec_driver_sql(sql)


def _current_schema_version(connection: Connection) -> str | None:
    return connection.exec_driver_sql(
        "SELECT value FROM feed_search_state WHERE key='schema_version'"
    ).scalar()


def ensure_schema(session: Session) -> None:
    connection = session.connection()
    install_feed_search_schema(connection)
    if _current_schema_version(connection) == _VERSION:
        return
    # Acquire an immediate write lock on SQLite before rechecking/backfilling so
    # concurrent upgrades serialize cleanly instead of raising SQLITE_BUSY_SNAPSHOT.
    driver = connection.connection.driver_connection
    if connection.dialect.name == "sqlite" and not driver.in_transaction:
        connection.exec_driver_sql("BEGIN IMMEDIATE")
    if _current_schema_version(connection) != _VERSION:
        backfill_feed_search(session)


def _privacy(db):
    from gunther.feeds import _workspace_endpoint_urls

    return _workspace_endpoint_urls(db)


def _cards():
    # Project only card fields, never materializing reader bodies or article translations.
    item, tr = FeedItem, FeedItemTranslation
    translations = select(func.json_group_array(func.json_array(
        tr.source_digest, tr.body_json,
    ))).where(tr.item_id == item.id, tr.scope == "card").scalar_subquery()
    return select(
        item.id, item.title, item.summary, item.venue, item.authors_json, item.identifiers_json,
        item.url, item.canonical_url, item.first_seen_at, item.published_at, item.published_text,
        item.version_digest, translations.label("translations"),
        func.json_extract(item.extra_json, "$.doi", "$.arxiv", "$.arxiv_id", "$.pmid",
                          "$.identifiers").label("work"),
    ).where(
        func.json_valid(item.extra_json),
        ~func.coalesce(func.json_extract(item.extra_json, "$._compacted"), 0),
        ~func.coalesce(func.json_extract(item.extra_json, "$._redacted_url"), 0),
    )


def _decode(value, default):
    try:
        result = json.loads(value)
    except (ValueError, TypeError):
        return default
    return result if isinstance(result, type(default)) else default


def _translation(row, privacy):
    if row.translations == "[]":
        return "", ""
    digest = card_source_digest(row.title, row.summary)
    titles, summaries = [], []
    for source, raw in json.loads(row.translations):
        if source == digest:
            body = _decode(raw, {})
            titles.append(privacy.text(body.get("title")))
            summaries.append(privacy.text(body.get("summary")))
    return " ".join(titles).strip(), " ".join(summaries).strip()


def _fields(row, privacy):
    doi, arxiv, number, pmid, more = json.loads(row.work)
    ids = [*_decode(row.identifiers_json, []), doi, arxiv, number]
    if pmid:
        ids.append(f"pmid:{pmid}")
    if isinstance(more, list):
        ids.extend(more)
    identifiers = [
        key.partition(":")[2] for key in normalize_feed_identifiers((), [
            privacy.text(value) for value in ids
        ]) if not key.startswith("url:")
    ]
    authors = [privacy.text(name) for name in _decode(row.authors_json, [])]
    body = [privacy.text(row.summary), privacy.text(row.venue), *authors, *identifiers]
    return privacy.text(row.title), body, _translation(row, privacy)


def _tokens(*values):
    # Publishers may use a URL as a fallback title or embed links in prose.
    prose = strip_bounded_urls(" ".join(values))
    return list(feed_search_tokens(prose, index=True))


def _insert(db, stmt, batch_size):
    privacy = _privacy(db)
    if not privacy.complete:
        # No postings until all endpoints are known. The next search after
        # repair will backfill every card, including any skipped writes.
        db.execute(text("DELETE FROM feed_search_state WHERE key='schema_version'"))
        return None
    rows = db.execute(stmt.execution_options(yield_per=batch_size))
    count = 0
    for batch in batched(rows, batch_size):
        cards = {}
        for row in batch:
            title, body, (translated, summary) = _fields(row, privacy)
            cards[row.id] = (
                " ".join(_tokens(title, translated)), " ".join(_tokens(*body, summary)),
            )
        mapped = db.execute(text(
            "INSERT INTO feed_search_map(item_id) SELECT value FROM json_each(:ids) "
            "RETURNING row_id, item_id"
        ), {"ids": json.dumps(list(cards))})
        db.execute(text(
            "INSERT INTO feed_search_fts(rowid, title, body) VALUES (:id, :title, :body)"
        ), [dict(id=key, title=cards[i][0], body=cards[i][1]) for key, i in mapped])
        count += len(cards)
    return count


def backfill_feed_search(
    connection_or_session: Connection | Session, *, batch_size: int = _BATCH,
) -> int:
    db = connection_or_session
    if batch_size < 1:
        raise ValueError("A batch must hold at least one card.")
    if isinstance(db, Session):
        db.flush()
    install_feed_search_schema(db.connection() if isinstance(db, Session) else db)
    db.execute(_FTS.delete())
    db.execute(_MAP.delete())
    count = _insert(db, _cards().order_by(FeedItem.id), batch_size)
    if count is None:
        return 0
    db.execute(text(
        "INSERT OR REPLACE INTO feed_search_state VALUES ('schema_version', :version)"
    ), {"version": _VERSION})
    return count


def _purge(session, item_ids):
    from gunther.feeds import _json_values

    if not (ids := list(item_ids)):
        return None
    session.flush()
    ensure_schema(session)
    values = _json_values(ids)
    target = _MAP.c.item_id.in_(values)
    row_ids = select(_MAP.c.row_id).where(target)
    session.execute(_FTS.delete().where(_FTS.c.rowid.in_(row_ids)))
    session.execute(_MAP.delete().where(target))
    return values


def delete_cards(session: Session, item_ids: Iterable[str]) -> None:
    _purge(session, item_ids)


def replace_cards(session: Session, item_ids: Iterable[str]) -> None:
    if (ids := _purge(session, item_ids)) is not None:
        _insert(session, _cards().where(FeedItem.id.in_(ids)), _BATCH)


def _eligible(group_ids, paired_device, as_of):
    if paired_device and group_ids is not None:
        raise PermissionError("Paired devices can only search all feeds.")
    sub, entry = FeedSubscription, FeedEntry
    scope = [sub.enabled.is_(True)]
    if group_ids is not None:
        scope.append(sub.group_id.in_(group_ids))
    live = select(entry.item_id).join(sub).where(
        entry.item_id == FeedItem.id, *scope,
        or_(entry.absent_since.is_(None),
            (sub.adapter != "trending") & (sub.category != "trending")),
    ).exists()
    return _cards().where(
        live, or_(FeedItem.state != "dismissed", FeedItem.bookmarked),
        FeedItem.first_seen_at <= as_of, as_of >= _EFFECTIVE,
    ), scope


def _ranked(stmt, terms, work):
    # Count distinct whole terms in the space-delimited postings, independent of frequency.
    words = func.json_each(json.dumps([f" {t} " for t in terms])).table_valued("value")

    def coverage(tokens):
        return select(func.count()).where(
            func.instr(" " + tokens + " ", words.c.value) > 0,
        ).correlate(_FTS).scalar_subquery().desc()

    if work:
        aliases = [work, work.partition(":")[2]]

        def identifies(field):
            ids = func.json_tree(field).table_valued("atom")
            return select(1).where(func.lower(ids.c.atom).in_(aliases)).exists()

        raw = FeedItem.identifiers_json
        stmt = stmt.order_by(or_(
            identifies(func.iif(func.json_valid(raw), raw, "[]")),
            identifies(stmt.selected_columns.work),
        ).desc())
    return (
        stmt.join(_MAP, _MAP.c.item_id == FeedItem.id).join(_FTS, _FTS.c.rowid == _MAP.c.row_id)
        .where(text("feed_search_fts MATCH :query"))
        .params(query=" OR ".join(f'"{term}"' for term in terms))
        .order_by(coverage(_FTS.c.title + " " + _FTS.c.body), coverage(_FTS.c.title),
                  func.bm25(text("feed_search_fts")))
    )


def _hits(rows, privacy, terms):
    for row in rows:
        source = privacy.source(row)
        if not source:
            continue
        url, publisher, locator = source
        title, body, translation = _fields(row, privacy)
        if not title:
            continue
        original = terms.intersection(_tokens(title, *body)) if terms else set()
        # A translation may have expired or a newly private field lost its match.
        if terms and not original and terms.isdisjoint(_tokens(*translation)):
            continue
        yield FeedHit(
            row.id, title, publisher, row.published_at, privacy.text(row.published_text) or None,
            row.first_seen_at, url, feed_excerpt(body[0] or title, original, SNIPPET_CHARS),
            locator, row.version_digest, bool(terms and not original),
        )


def _preflight_upgrade(session: Session) -> None:
    """Upgrade a stale FTS schema under BEGIN IMMEDIATE before opening a search snapshot."""
    owns_tx = not session.in_transaction()
    if owns_tx:
        connection = session.connection()
        if connection.dialect.name == "sqlite":
            driver = connection.connection.driver_connection
            install_feed_search_schema(connection)
            if _current_schema_version(connection) == _VERSION:
                session.rollback()
                return
            if driver.in_transaction:
                session.rollback()
                connection = session.connection()
            connection.exec_driver_sql("BEGIN IMMEDIATE")
            install_feed_search_schema(connection)
            if _current_schema_version(connection) != _VERSION and _privacy(session).complete:
                backfill_feed_search(session)
                session.commit()
            else:
                session.rollback()
            return
    connection = session.connection()
    install_feed_search_schema(connection)
    if _current_schema_version(connection) != _VERSION:
        backfill_feed_search(session)


def _snapshot(session):
    connection = session.connection()
    if not connection.connection.driver_connection.in_transaction:
        connection.exec_driver_sql("BEGIN")


def search_feeds(
    session: Session, query: str, *, group_ids: Sequence[str] | None = None,
    now: datetime | None = None, days: int = 7, limit: int = 6, paired_device: bool = False,
) -> FeedSearchResult:
    if not isinstance(query, str) or (query and not query.strip()):
        raise ValueError("Use an empty query for the timeline.")
    if type(days) is not int or not 1 <= days <= 365:
        raise ValueError("Choose 1–365 days.")
    if type(limit) is not int or not 1 <= limit <= 12:
        raise ValueError("Choose 1–12 results.")
    as_of = now or utc_now()
    if as_of.tzinfo:
        as_of = as_of.astimezone(UTC).replace(tzinfo=None)
    start = as_of - timedelta(days=days)
    stmt, scope = _eligible(group_ids, paired_device, as_of)
    stmt = stmt.where(start <= _EFFECTIVE)
    # A complete work identifier has a canonical spelling, including versioned numbers.
    work = next((key for key in normalize_feed_identifiers((), [query])
                 if not key.startswith("url:")), None)
    value = work.partition(":")[2] if work else query
    terms = list(dict.fromkeys(feed_search_tokens(value)))[:32]
    if terms:
        _preflight_upgrade(session)
    _snapshot(session)
    privacy = _privacy(session)
    if terms and privacy.complete:
        ensure_schema(session)
        stmt = _ranked(stmt, terms, work)
    poll = session.scalar(select(func.max(FeedSubscription.last_fetched_at)).where(*scope))
    hits = []
    if privacy.complete and (terms or not query):
        stmt = stmt.order_by(_EFFECTIVE.desc(), FeedItem.first_seen_at.desc(), FeedItem.id.desc())
        rows = session.execute(stmt.execution_options(yield_per=limit + 1))
        hits = list(islice(_hits(rows, privacy, set(terms)), limit + 1))
    return FeedSearchResult(
        hits[:limit], as_of.replace(tzinfo=UTC).isoformat(), start.replace(tzinfo=UTC).isoformat(),
        poll.replace(tzinfo=UTC).isoformat() if poll else None, len(hits) > limit,
    )


def _prose(row, privacy):
    from gunther.feeds import _cached_article_blocks

    extra = _decode(row.extra_json, {})
    for blocks, full_text, truncated, digest in _cached_article_blocks(row, extra, privacy):
        prose = "\n\n".join(filter(None, map(privacy.text, block_text(blocks))))
        if prose:
            return prose, "cached_article" if full_text else "summary_only", truncated, digest
    digest = article_source_digest([{"kind": "paragraph", "text": row.summary}], title=row.title)
    return privacy.text(row.summary), "summary_only", bool(extra.get("truncated")), digest


def _translation_note(session, row, digest, privacy):
    tr = FeedItemTranslation
    for raw in session.scalars(select(tr.body_json).where(
        tr.item_id == row.id, tr.scope == "article", tr.source_digest == digest,
    ).order_by(tr.target_language)):
        body = _decode(raw, {})
        blocks = body.get("blocks")
        fields = [body.get("title"), *block_text(blocks if isinstance(blocks, list) else [])]
        if translated := " ".join(filter(None, map(privacy.text, fields))):
            return translated
    return " ".join(_translation(row, privacy)).strip()


def read_feed_item(
    session: Session, item_id: str, *, group_ids: Sequence[str] | None = None,
    paired_device: bool = False, max_chars: int = CONTEXT_CHARS,
    expected_version: str | None = None,
) -> FeedReadResult:
    stmt, _ = _eligible(group_ids, paired_device, utc_now())
    with session.no_autoflush:
        _snapshot(session)
        privacy = _privacy(session)
        row = session.execute(
            stmt.add_columns(FeedItem.depth, FeedItem.extra_json).where(FeedItem.id == item_id)
        ).first()
        if not row or not (source := privacy.source(row)) or not privacy.text(row.title):
            raise LookupError("Feed item unavailable.")
        if expected_version is not None and row.version_digest != expected_version:
            raise ValueError(
                "This feed item changed since it was found. Search feeds again to read the "
                "updated version."
            )
        prose, depth, truncated, digest = _prose(row, privacy)
        translation = _translation_note(session, row, digest, privacy)
    note = f"[Cached translation] {translation[:SNIPPET_CHARS]}" if translation else None
    cap = min(CONTEXT_CHARS, max(0, max_chars))
    return FeedReadResult(prose[:cap], source[2], depth, truncated or len(prose) > cap, note)
