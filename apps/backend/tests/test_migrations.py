import hashlib
from datetime import datetime
from pathlib import Path

import pytest
from sqlalchemy import Column, Integer, MetaData, String, Table, event, inspect, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.schema import CreateTable

from gunther.database import create_database_engine, create_session_factory, session_scope
from gunther.knowledge_index import KnowledgeIndex
from gunther.migrations import (
    ARTIFACT_CONVERSATION_TABLES,
    LATEST_SCHEMA_VERSION,
    MIGRATION_TABLE,
    MIGRATIONS,
    PAPER_TABLES,
    Migration,
    MigrationError,
    MigrationExecutionError,
    add_column_if_missing,
    get_migration_history,
    get_schema_version,
    run_migrations,
)
from gunther.models import (
    Artifact,
    Base,
    FeedEntry,
    FeedItem,
    FeedItemKey,
    FeedSubscription,
    KeyResult,
    KeyResultEvidence,
    KnowledgeBaseRecord,
    KnowledgeProposal,
    KnowledgeSession,
    KnowledgeUnit,
    KnowledgeUnitRevision,
    ProcessingAsset,
    ProcessingJob,
    RecordingSession,
    SessionMessage,
    Source,
)
from gunther.source_identity import source_fingerprint


def make_engine(tmp_path: Path, name: str = "gunther.sqlite"):
    return create_database_engine(f"sqlite+pysqlite:///{tmp_path / name}")


def item_metadata() -> MetaData:
    metadata = MetaData()
    Table(
        "items",
        metadata,
        Column("id", Integer, primary_key=True),
        Column("name", String, nullable=False),
    )
    return metadata


def test_empty_database_is_created_and_versioned(tmp_path: Path) -> None:
    engine = make_engine(tmp_path)
    try:
        history = run_migrations(engine, item_metadata())

        assert inspect(engine).has_table("items")
        assert inspect(engine).has_table(MIGRATION_TABLE)
        assert [(record.version, record.name) for record in history] == [
            (1, "baseline_current_schema"),
            (2, "durable_recording_lifecycle"),
            (3, "immutable_source_assets"),
            (4, "recording_recovery_checkpoints"),
            (5, "source_capture_identity"),
            (6, "capture_idempotency"),
            (7, "workspace_device_identity"),
            (8, "web_snapshot_provenance"),
            (9, "web_capture_request_identity"),
            (10, "immutable_artifact_history"),
            (11, "structured_knowledge_and_durable_processing"),
            (12, "repair_legacy_artifact_tables"),
            (13, "reversible_trash"),
            (14, "vectors_in_sqlite_vec"),
            (15, "paper_structure"),
            (16, "source_digests"),
            (17, "speech_clips"),
            (18, "message_traces"),
            (19, "knowledge_saved_without_review"),
            (20, "agent_outputs"),
            (21, "session_briefs"),
            (22, "canonical_documents"),
            (23, "recording_transcript_segments"),
            (24, "transcript_upgrades"),
            (25, "library_contents"),
            (26, "drop_transcript_upgrades"),
            (27, "artifact_conversations"),
            (28, "recording_audio_duration"),
            (29, "model_usage"),
            (30, "library_overviews"),
            (31, "output_trash"),
            (32, "key_results"),
            (33, "key_result_indexes"),
            (34, "artifact_audio"),
            (35, "home_search_index"),
            (36, "actions_v2_tables"),
            (37, "tool_run_save_origin"),
            (38, "knowledge_feeds"),
            (39, "feeds_v2_structured_and_bridge"),
            (40, "feed_entry_absence_tracking"),
            (41, "feeds_pro"),
            (42, "ask_v4_transcript"),
            (43, "source_text_snapshots"),
            (44, "feeds_v4_groups_trending_and_editing"),
            (45, "feeds_v4_intelligence_caches"),
            (46, "feeds_v4_intelligence_context_hashes"),
            (47, "feed_search_index"),
        ]
        assert get_schema_version(engine) == LATEST_SCHEMA_VERSION
    finally:
        engine.dispose()


def test_v42_widens_existing_approval_cards_and_repairs_transcript_indexes(tmp_path: Path) -> None:
    engine = make_engine(tmp_path)
    try:
        approvals = Base.metadata.tables["tool_approvals"]
        with engine.begin() as connection:
            # Install the prior CHECK before the baseline adopts the database.
            ddl = str(CreateTable(approvals).compile(connection))
            connection.exec_driver_sql(ddl.replace("'web_search',", ""))
            connection.execute(approvals.insert().values(
                id="existing", kind="web_url", title="Open", summary="Reviewed URL",
                payload_json="{}", payload_digest="a" * 64,
            ))
        run_migrations(engine, Base.metadata, MIGRATIONS[:41])
        with engine.begin() as connection:
            connection.exec_driver_sql("DROP TABLE ask_transcript_entries")
        run_migrations(engine, Base.metadata)
        with engine.begin() as connection:
            assert connection.scalar(select(approvals.c.payload_digest)) == "a" * 64
            connection.execute(approvals.insert().values(
                id="search", kind="web_search", title="Search", summary="Reviewed queries",
                payload_json="{}", payload_digest="b" * 64,
            ))
            connection.exec_driver_sql("DROP INDEX ix_ask_transcript_session_turn")
            MIGRATIONS[41].upgrade(connection, Base.metadata)
            assert connection.scalar(select(approvals.c.id).where(approvals.c.id == "search"))
        indexes = inspect(engine).get_indexes("ask_transcript_entries")
        assert "ix_ask_transcript_session_turn" in {index["name"] for index in indexes}
    finally:
        engine.dispose()


def test_v43_adds_note_snapshots_to_existing_sources(tmp_path: Path) -> None:
    engine = make_engine(tmp_path)
    try:
        run_migrations(engine, Base.metadata, MIGRATIONS[:42])
        with engine.begin() as connection:
            connection.exec_driver_sql("DROP TABLE source_text_snapshots")
            connection.execute(Source.__table__.insert().values(
                id="note", title="Existing note", kind="note", content="Original", content_hash="a",
            ))

        run_migrations(engine, Base.metadata)
        with engine.begin() as connection:
            MIGRATIONS[42].upgrade(connection, Base.metadata)
            assert connection.scalar(select(Source.content)) == "Original"
        schema = inspect(engine)
        assert any(
            index["column_names"] == ["source_id", "created_at"]
            for index in schema.get_indexes("source_text_snapshots")
        )
        assert any(
            key["constrained_columns"] == ["source_id"] and key["options"]["ondelete"] == "CASCADE"
            for key in schema.get_foreign_keys("source_text_snapshots")
        )
    finally:
        engine.dispose()


def test_v37_upgrade_adds_feed_indexes_and_preserves_independent_items(tmp_path: Path) -> None:
    engine = make_engine(tmp_path)
    tables = {
        "feed_groups", "feed_briefs", "feed_signal_scores",
        "feed_subscriptions", "feed_items", "feed_entries", "feed_item_keys",
        "feed_item_translations",
    }
    url_indexes = {"ix_web_snapshots_original_url", "ix_web_snapshots_final_url"}
    previous = MetaData()
    for table in Base.metadata.sorted_tables:
        if table.name not in tables:
            table.to_metadata(previous)
    snapshots = previous.tables["web_snapshots"]
    snapshots.indexes.difference_update({i for i in snapshots.indexes if i.name in url_indexes})
    try:
        run_migrations(engine, previous, MIGRATIONS[:37])
        assert not tables.intersection(inspect(engine).get_table_names())
        assert url_indexes.isdisjoint(
            i["name"] for i in inspect(engine).get_indexes("web_snapshots")
        )
        run_migrations(engine, Base.metadata)
        with engine.begin() as connection:
            MIGRATIONS[37].upgrade(connection, Base.metadata)
        inspector = inspect(engine)
        assert tables.issubset(inspector.get_table_names())
        assert url_indexes.issubset(i["name"] for i in inspector.get_indexes("web_snapshots"))
        assert {i["name"] for i in inspector.get_indexes("feed_items")} == {
            "ix_feed_items_stream", "ix_feed_items_bookmarked", "ix_feed_items_language_stream",
        }
        for name in ("feed_entries", "feed_item_keys"):
            assert ["item_id"] in [i["column_names"] for i in inspector.get_indexes(name)]

        sessions = create_session_factory(engine)
        with sessions.begin() as session:
            session.add(KnowledgeBaseRecord(id="kb", title="Study", question="", description=""))
            session.flush()
            subscription = FeedSubscription(
                id="sub", title="Updates", adapter="rss_atom", config_json="{}",
                config_fingerprint="fingerprint", knowledge_base_id="kb",
            )
            item = FeedItem(
                id="item", url="https://example.org/", canonical_url="https://example.org/",
                title="New entry", version_digest="version",
            )
            session.add_all([subscription, item])
            session.flush()
            assert subscription.refresh_interval_minutes == 240 and subscription.enabled
            assert item.state == "unread" and not item.bookmarked and item.published_at is None
            session.add(FeedEntry(subscription_id="sub", guid="guid", item_id="item"))
            session.add(FeedItemKey(key="url:https://example.org/", item_id="item"))
        with sessions.begin() as session:
            session.delete(session.get(KnowledgeBaseRecord, "kb"))
            session.flush()
            subscription = session.get(FeedSubscription, "sub")
            assert subscription.knowledge_base_id is None
            session.delete(subscription)
            session.flush()
            assert not session.scalar(select(FeedEntry))
            assert session.scalar(select(FeedItemKey))
            session.delete(session.get(FeedItem, "item"))
            session.flush()
            assert not session.scalar(select(FeedItemKey))
    finally:
        engine.dispose()


@pytest.mark.parametrize(
    ("extra_adapters", "category_check", "nullable"),
    [
        pytest.param("", None, False, id="v38"),
        pytest.param(", 'page_links', 'rsshub'", True, False, id="missing-sitemap"),
        pytest.param(
            ", 'page_links', 'sitemap', 'rsshub'", False, False, id="missing-category-check",
        ),
        pytest.param(", 'page_links', 'sitemap', 'rsshub'", True, True, id="nullable-category"),
    ],
)
def test_v38_upgrade_preserves_feed_entries_and_widens_constraints(
    tmp_path: Path, extra_adapters: str, category_check: bool | None, nullable: bool
) -> None:
    engine = make_engine(tmp_path)
    categories = {
        "arxiv": "papers", "pubmed": "papers", "web_watch": "news", "rss_atom": "articles",
    }
    adapters = "'rss_atom', 'arxiv', 'pubmed', 'web_watch'" + extra_adapters
    try:
        # The baseline uses current metadata, so install the old parent table first.
        with engine.begin() as connection:
            connection.exec_driver_sql(
                f"""
                CREATE TABLE feed_subscriptions (
                    id TEXT PRIMARY KEY, adapter TEXT NOT NULL CHECK (adapter IN ({adapters})),
                    title TEXT NOT NULL, config_json TEXT NOT NULL,
                    config_fingerprint TEXT NOT NULL UNIQUE, site_url TEXT, final_url TEXT,
                    knowledge_base_id TEXT REFERENCES knowledge_bases(id) ON DELETE SET NULL,
                    refresh_interval_minutes INTEGER NOT NULL, etag TEXT, last_modified TEXT,
                    last_fetched_at DATETIME, last_status TEXT NOT NULL
                        CHECK (last_status IN ('idle', 'ok', 'error')),
                    last_error TEXT, skipped_entries_count INTEGER NOT NULL,
                    enabled BOOLEAN NOT NULL, position INTEGER NOT NULL,
                    created_at DATETIME NOT NULL, updated_at DATETIME NOT NULL
                )
                """
            )
        run_migrations(engine, Base.metadata, MIGRATIONS[:38])
        with engine.begin() as connection:
            connection.execute(
                text(
                    """
                    INSERT INTO feed_subscriptions
                        (id, adapter, title, config_json, config_fingerprint,
                         refresh_interval_minutes, last_status, skipped_entries_count,
                         enabled, position, created_at, updated_at)
                    VALUES (:adapter, :adapter, :adapter, '{}', :adapter, 60, 'ok', 2,
                            1, 0, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)
                    """
                ),
                [{"adapter": adapter} for adapter in categories],
            )
            connection.execute(
                FeedItem.__table__.insert().values(
                    id="item", url="https://example.org/", canonical_url="https://example.org/",
                    title="Shared entry", version_digest="version",
                )
            )
            connection.execute(
                FeedEntry.__table__.insert(),
                [
                    {"subscription_id": key, "guid": "shared", "item_id": "item"}
                    for key in categories
                ],
            )
            if category_check is not None:
                definition = "" if nullable else "NOT NULL DEFAULT 'media'"
                if category_check:
                    definition += (
                        " CHECK (category IN ('articles', 'news', 'papers', 'media', "
                        "'discussions', 'releases'))"
                    )
                connection.exec_driver_sql(
                    f"ALTER TABLE feed_subscriptions ADD COLUMN category TEXT {definition}"
                )
                connection.exec_driver_sql(
                    "ALTER TABLE feed_subscriptions ADD COLUMN retry_after DATETIME"
                )
                connection.exec_driver_sql(
                    "UPDATE feed_subscriptions SET retry_after = '2030-01-01 00:00:00'"
                )
                if nullable:
                    # The complete CHECK still permits NULL, which needs backfilling.
                    connection.exec_driver_sql(
                        "UPDATE feed_subscriptions SET category = 'media' "
                        "WHERE adapter = 'rss_atom'"
                    )
                    categories["rss_atom"] = "media"
                else:
                    categories = dict.fromkeys(categories, "media")
                if not category_check:
                    connection.exec_driver_sql(
                        "UPDATE feed_subscriptions SET category = 'obsolete' "
                        "WHERE adapter = 'web_watch'"
                    )
                    categories["web_watch"] = "news"

        run_migrations(engine, Base.metadata, MIGRATIONS[:39])
        assert get_schema_version(engine) == 39
        with engine.begin() as connection:
            MIGRATIONS[38].upgrade(connection, Base.metadata)
            assert connection.exec_driver_sql("PRAGMA foreign_keys").scalar_one() == 1
            assert connection.exec_driver_sql("PRAGMA legacy_alter_table").scalar_one() == 0
            for table in ("feed_subscriptions", "feed_entries"):
                assert connection.exec_driver_sql(f"PRAGMA foreign_key_check({table})").all() == []
            assert not inspect(connection).has_table("_feed_subscriptions_legacy_v38")
            subs = FeedSubscription.__table__
            columns = {col["name"]: col for col in inspect(connection).get_columns(subs.name)}
            assert not columns["category"]["nullable"]
            rows = connection.execute(select(subs)).mappings().all()
            assert {row["id"] for row in rows} == set(categories)
            retry_after = datetime(2030, 1, 1) if category_check is not None else None
            for row in rows:
                assert row["category"] == categories[row["id"]]
                assert row["retry_after"] == retry_after
                assert row["refresh_interval_minutes"] == 60 and row["skipped_entries_count"] == 2
            entries = select(FeedEntry.subscription_id).where(FeedEntry.item_id == "item")
            assert set(connection.scalars(entries)) == set(categories)

            for adapter in ("page_links", "sitemap", "rsshub"):
                connection.execute(
                    subs.insert().values(
                        id=adapter, adapter=adapter, title=adapter,
                        config_json="{}", config_fingerprint=adapter,
                    )
                )
            for field in ("adapter", "category"):
                with pytest.raises(IntegrityError, match="CHECK constraint failed"):
                    connection.execute(subs.update().values({field: "invalid"}))
            connection.execute(subs.delete().where(subs.c.id == "arxiv"))
            assert set(connection.scalars(entries)) == set(categories) - {"arxiv"}
    finally:
        engine.dispose()


@pytest.mark.parametrize(
    ("current", "partial"),
    [
        pytest.param("'pubmed', ", "", id="missing-adapter"),
        pytest.param("'discussions', ", "", id="missing-category"),
        pytest.param("retry_after DATETIME", "retry_after DATETIME NOT NULL", id="required-retry"),
    ],
)
def test_v39_repairs_incomplete_subscription_constraints(
    tmp_path: Path, current: str, partial: str,
) -> None:
    engine = make_engine(tmp_path)
    subs = FeedSubscription.__table__
    try:
        # Change just one constraint in an otherwise current schema.
        ddl = str(CreateTable(subs).compile(dialect=engine.dialect))
        assert current in ddl
        with engine.begin() as connection:
            connection.exec_driver_sql(ddl.replace(current, partial))
        run_migrations(engine, Base.metadata, MIGRATIONS[:38])
        run_migrations(engine, Base.metadata, MIGRATIONS[:39])
        with engine.begin() as connection:
            connection.execute(
                subs.insert().values(
                    id="sub", adapter="pubmed", category="discussions", retry_after=None,
                    title="Updates", config_json="{}", config_fingerprint="fingerprint",
                )
            )
    finally:
        engine.dispose()


@pytest.mark.parametrize(
    ("version", "existing_column"),
    [(38, False), (39, False), (39, True)],
    ids=["v38", "v39-without-absence", "v39-with-absence"],
)
def test_v40_tracks_absence_and_removes_only_unstarred_orphans(
    tmp_path: Path, version: int, existing_column: bool,
) -> None:
    engine = make_engine(tmp_path)
    try:
        run_migrations(engine, Base.metadata, MIGRATIONS[:version])
        with engine.begin() as connection:
            connection.execute(
                FeedSubscription.__table__.insert().values(
                    id="sub", adapter="rss_atom", title="Updates", config_json="{}",
                    config_fingerprint="fingerprint",
                )
            )
            for item_id in ("linked", "starred", "orphan"):
                url = f"https://example.org/{item_id}"
                connection.execute(
                    FeedItem.__table__.insert().values(
                        id=item_id, url=url, canonical_url=url, title=item_id,
                        version_digest="version", bookmarked=item_id == "starred",
                    )
                )
                connection.execute(
                    FeedItemKey.__table__.insert().values(key=url, item_id=item_id)
                )
            absent = datetime(2030, 1, 1)
            connection.execute(
                FeedEntry.__table__.insert().values(
                    subscription_id="sub", guid="guid", item_id="linked", absent_since=absent,
                )
            )
            if not existing_column:
                connection.exec_driver_sql("ALTER TABLE feed_entries DROP COLUMN absent_since")
            if version == 38:
                connection.exec_driver_sql("ALTER TABLE feed_subscriptions DROP COLUMN retry_after")

        assert get_schema_version(engine) == version
        run_migrations(engine, Base.metadata, MIGRATIONS[:40])
        assert get_schema_version(engine) == 40
        with engine.connect() as connection:
            columns = {c["name"]: c for c in inspect(connection).get_columns("feed_entries")}
            assert columns["absent_since"]["nullable"]
            assert connection.execute(select(FeedEntry.absent_since)).scalar_one() == (
                absent if existing_column else None
            )
            assert set(connection.scalars(select(FeedItem.id))) == {"linked", "starred"}
            assert set(connection.scalars(select(FeedItemKey.item_id))) == {"linked", "starred"}
            assert not connection.exec_driver_sql("PRAGMA foreign_key_check(feed_item_keys)").all()
    finally:
        engine.dispose()


def test_v39_failed_commit_restores_sqlite_pragmas_and_allows_retry(tmp_path: Path) -> None:
    engine = make_engine(tmp_path)
    try:
        run_migrations(engine, Base.metadata, MIGRATIONS[:38])
        with engine.begin() as connection:
            connection.exec_driver_sql("ALTER TABLE feed_subscriptions DROP COLUMN retry_after")

        def fail_v39_commit(connection):
            if connection.exec_driver_sql(
                f"SELECT 1 FROM {MIGRATION_TABLE} WHERE version = 39"
            ).first():
                assert connection.connection.driver_connection.in_transaction
                raise RuntimeError("simulated commit failure")

        event.listen(engine, "commit", fail_v39_commit)
        try:
            with pytest.raises(MigrationExecutionError) as error:
                run_migrations(engine, Base.metadata, MIGRATIONS[:39])
        finally:
            event.remove(engine, "commit", fail_v39_commit)

        assert error.value.migration.version == 39
        assert isinstance(error.value.__cause__, RuntimeError)
        with engine.connect() as connection:
            assert not connection.connection.driver_connection.in_transaction
            assert connection.exec_driver_sql("PRAGMA foreign_keys").scalar_one() == 1
            assert connection.exec_driver_sql("PRAGMA legacy_alter_table").scalar_one() == 0
            columns = inspect(connection).get_columns("feed_subscriptions")
            assert "retry_after" not in {column["name"] for column in columns}
        assert get_schema_version(engine) == 38
        run_migrations(engine, Base.metadata, MIGRATIONS[:39])
        assert get_schema_version(engine) == 39
    finally:
        engine.dispose()


@pytest.mark.parametrize("rebuild", [False, True], ids=["current-schema", "rebuild"])
@pytest.mark.parametrize("broken_table", ["feed_subscriptions", "feed_entries"])
def test_v39_rolls_back_dangling_feed_references(
    tmp_path: Path, rebuild: bool, broken_table: str
) -> None:
    engine = make_engine(tmp_path)
    try:
        # The baseline installs current tables even when we stop the history at v38.
        run_migrations(engine, Base.metadata, MIGRATIONS[:38])
        with engine.connect() as connection:
            connection.exec_driver_sql("PRAGMA foreign_keys = OFF")
            connection.execute(
                FeedSubscription.__table__.insert().values(
                    id="sub", adapter="rss_atom", title="Updates", config_json="{}",
                    config_fingerprint="fingerprint",
                    knowledge_base_id="missing" if broken_table == "feed_subscriptions" else None,
                )
            )
            if broken_table == "feed_entries":
                connection.execute(
                    FeedEntry.__table__.insert().values(
                        subscription_id="sub", guid="guid", item_id="missing",
                    )
                )
            if rebuild:
                connection.exec_driver_sql("ALTER TABLE feed_subscriptions DROP COLUMN retry_after")
            connection.commit()
            connection.exec_driver_sql("PRAGMA foreign_keys = ON")

        with pytest.raises(MigrationError, match=broken_table):
            run_migrations(engine, Base.metadata, MIGRATIONS[:39])
        assert get_schema_version(engine) == 38
        inspector = inspect(engine)
        assert not inspector.has_table("_feed_subscriptions_legacy_v38")
        columns = {column["name"] for column in inspector.get_columns("feed_subscriptions")}
        assert ("retry_after" in columns) == (not rebuild)
        with engine.connect() as connection:
            assert connection.exec_driver_sql("PRAGMA foreign_keys").scalar_one() == 1
            assert connection.exec_driver_sql("PRAGMA legacy_alter_table").scalar_one() == 0
            assert connection.scalars(select(FeedSubscription.id)).all() == ["sub"]
            assert connection.exec_driver_sql(f"PRAGMA foreign_key_check({broken_table})").first()
    finally:
        engine.dispose()


def test_unversioned_legacy_database_is_baselined_without_data_loss(tmp_path: Path) -> None:
    engine = make_engine(tmp_path)
    try:
        with engine.begin() as connection:
            connection.exec_driver_sql(
                "CREATE TABLE items (id INTEGER PRIMARY KEY, name TEXT NOT NULL)"
            )
            connection.execute(text("INSERT INTO items (id, name) VALUES (1, 'keep me')"))

        assert get_migration_history(engine) == ()
        run_migrations(engine, item_metadata())

        with engine.connect() as connection:
            row = connection.execute(text("SELECT id, name FROM items")).one()
        assert row == (1, "keep me")
        assert get_schema_version(engine) == LATEST_SCHEMA_VERSION
    finally:
        engine.dispose()


def test_v31_database_creates_the_key_results_tables(tmp_path: Path) -> None:
    engine = make_engine(tmp_path)
    names = ("key_results", "key_result_evidence", "key_result_jobs")
    previous = MetaData()
    for table in Base.metadata.sorted_tables:
        if table.name not in names:
            table.to_metadata(previous)
    try:
        run_migrations(engine, previous, MIGRATIONS[:31])
        assert get_schema_version(engine) == 31
        assert not any(inspect(engine).has_table(name) for name in names)
        run_migrations(engine, Base.metadata)
        assert get_schema_version(engine) == LATEST_SCHEMA_VERSION
        assert all(inspect(engine).has_table(name) for name in names)
        assert ["origin_kind", "origin_id"] in [
            constraint["column_names"]
            for constraint in inspect(engine).get_unique_constraints("key_result_jobs")
        ]
    finally:
        engine.dispose()


def test_v32_upgrade_indexes_only_kept_key_results(tmp_path: Path) -> None:
    engine = make_engine(tmp_path)
    old_stamp = datetime(2000, 1, 1)
    try:
        run_migrations(engine, Base.metadata, MIGRATIONS[:32])
        with session_scope(create_session_factory(engine)) as session:
            session.add(KnowledgeBaseRecord(id="study", title="Study", question="", description=""))
            session.flush()
            for status in ("kept", "removed"):
                session.add(KeyResult(
                    id=status, knowledge_base_id="study", text="The trial measured soil moisture.",
                    status=status, created_origin_kind="answer", created_origin_id=status,
                    updated_at=old_stamp,
                ))
            session.flush()
            session.add(KeyResultEvidence(
                id="proof", key_result_id="removed", source_id="source", revision_id="revision",
                block_id="block", quote="We measured soil moisture.", source_content_hash="a" * 64,
                origin_kind="answer", origin_id="alternate",
            ))

        run_migrations(engine, Base.metadata)
        with session_scope(create_session_factory(engine)) as session:
            assert session.get(KeyResult, "removed").updated_at > old_stamp
        with engine.begin() as connection:
            assert connection.exec_driver_sql(
                "SELECT result_id FROM key_results_fts WHERE key_results_fts MATCH 'moisture'"
            ).scalars().all() == ["kept"]
            assert connection.exec_driver_sql("SELECT count(*) FROM key_results").scalar() == 2
            connection.exec_driver_sql("DELETE FROM knowledge_bases WHERE id = 'study'")
            assert connection.exec_driver_sql("SELECT count(*) FROM key_results_fts").scalar() == 0
    finally:
        engine.dispose()


def test_repeated_startup_is_idempotent(tmp_path: Path) -> None:
    engine = make_engine(tmp_path)
    try:
        first_history = run_migrations(engine, item_metadata())
        second_history = run_migrations(engine, item_metadata())

        assert second_history == first_history
        with engine.connect() as connection:
            migration_count = connection.execute(
                text(f"SELECT COUNT(*) FROM {MIGRATION_TABLE}")
            ).scalar_one()
        assert migration_count == LATEST_SCHEMA_VERSION
    finally:
        engine.dispose()


def test_library_overview_upgrade_preserves_the_existing_queue_and_staged_assets(tmp_path: Path):
    engine = make_engine(tmp_path)
    try:
        with engine.begin() as connection:
            connection.exec_driver_sql("""
                CREATE TABLE processing_jobs (
                    id TEXT PRIMARY KEY, source_id TEXT NOT NULL REFERENCES sources(id)
                    ON DELETE CASCADE, kind TEXT NOT NULL, dedupe_key TEXT NOT NULL UNIQUE,
                    revision_id TEXT REFERENCES source_revisions(id) ON DELETE CASCADE,
                    model_id TEXT, state TEXT NOT NULL, attempts INTEGER NOT NULL,
                    lease_token TEXT, lease_until DATETIME, available_at DATETIME NOT NULL,
                    error TEXT, created_at DATETIME NOT NULL, updated_at DATETIME NOT NULL
                )
            """)
        run_migrations(engine, Base.metadata, MIGRATIONS[:29])
        with engine.begin() as connection:
            connection.exec_driver_sql("""
                INSERT INTO sources (id, title, kind, content, content_hash, created_at)
                VALUES ('src', 'Original', 'file', '', 'source-hash', CURRENT_TIMESTAMP)
            """)
            connection.exec_driver_sql("""
                INSERT INTO assets (id, content_hash, original_name, media_type, size_bytes,
                                    relative_path, created_at)
                VALUES ('asset', 'asset-hash', 'original.pdf', 'application/pdf', 1,
                        'original.pdf', CURRENT_TIMESTAMP)
            """)
            connection.exec_driver_sql("""
                INSERT INTO processing_jobs (id, source_id, kind, dedupe_key, state, attempts,
                                             lease_token, available_at, created_at, updated_at)
                VALUES ('job', 'src', 'parse_asset', 'parse:src', 'running', 1, 'lease',
                        CURRENT_TIMESTAMP, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)
            """)
            connection.exec_driver_sql("""
                INSERT INTO processing_assets (job_id, lease_token, asset_id)
                VALUES ('job', 'lease', 'asset')
            """)
        run_migrations(engine, Base.metadata)
        with session_scope(create_session_factory(engine)) as session:
            job = session.get(ProcessingJob, "job")
            assert (job.source_id, job.knowledge_base_id, job.state, job.attempts) == (
                "src", None, "running", 1,
            )
            assert session.get(ProcessingAsset, ("job", "lease", "asset")) is not None
        with engine.connect() as connection:
            assert inspect(connection).has_table("library_overviews")
            assert connection.exec_driver_sql("PRAGMA foreign_key_check").all() == []
    finally:
        engine.dispose()


def test_v10_upgrade_backfills_evidence_without_rewriting_original(tmp_path: Path) -> None:
    engine = make_engine(tmp_path)
    added = {
        "source_revisions",
        "source_index_heads",
        "content_blocks",
        "block_embeddings",
        "processing_jobs",
        "topic_nodes",
        "topic_evidence_links",
        *PAPER_TABLES,  # later still (v15)
        "source_digests",  # v16
        "speech_clips",  # v17
        "message_traces",  # v18
        "document_elements",  # v22
        "block_element_maps",
        "element_assets",
        "reference_entries",
        "citation_mentions",
        "processing_assets",
        "artifact_assets",
        "artifact_audio",  # v34
        *ARTIFACT_CONVERSATION_TABLES,  # v27
        "source_text_snapshots",  # v43
        "feed_briefs",  # v45
        "feed_signal_scores",  # v45
    }
    legacy = MetaData()
    for table in Base.metadata.sorted_tables:
        if table.name not in added:
            table.to_metadata(legacy)
    content = "# Methods\nGenome quality requires careful controls."
    fingerprint = source_fingerprint("Original", "note", content)
    try:
        run_migrations(engine, legacy, MIGRATIONS[:10])
        sessions = create_session_factory(engine)
        with session_scope(sessions) as session:
            session.add(
                Source(
                    id="src_legacy",
                    title="Original",
                    kind="note",
                    content=content,
                    content_hash=fingerprint,
                )
            )
        assert not inspect(engine).has_table("content_blocks")
        run_migrations(engine, Base.metadata)
        index = KnowledgeIndex(sessions)
        assert index.backfill() == 1
        assert index.backfill() == 0
        with session_scope(sessions) as session:
            original = session.get(Source, "src_legacy")
            assert (original.content, original.content_hash) == (content, fingerprint)
            assert (
                index.retrieve(session, [original.id], "genome quality")[0].block.content
                == content.split("\n")[1]
            )
            assert session.execute(text("PRAGMA foreign_key_check")).all() == []
        assert get_schema_version(engine) == LATEST_SCHEMA_VERSION
    finally:
        engine.dispose()


@pytest.mark.parametrize("rebuilds_parent", [False, True])
def test_failed_migration_rolls_back_schema_and_does_not_advance_version(
    tmp_path: Path, rebuilds_parent: bool,
) -> None:
    engine = make_engine(tmp_path)
    try:
        metadata = item_metadata()
        run_migrations(engine, metadata)

        def fail_after_ddl(connection, _metadata: MetaData) -> None:
            connection.exec_driver_sql("CREATE TABLE should_be_rolled_back (id INTEGER)")
            raise RuntimeError("simulated migration failure")

        failing = Migration(
            LATEST_SCHEMA_VERSION + 1, "failing_change", fail_after_ddl,
            rebuilds_parent=rebuilds_parent,
        )
        with pytest.raises(MigrationExecutionError) as error:
            run_migrations(engine, metadata, (*MIGRATIONS, failing))

        assert isinstance(error.value.__cause__, RuntimeError)
        assert get_schema_version(engine) == LATEST_SCHEMA_VERSION
        assert not inspect(engine).has_table("should_be_rolled_back")
        with engine.connect() as connection:
            assert connection.exec_driver_sql("PRAGMA foreign_keys").scalar_one() == 1
            assert connection.exec_driver_sql("PRAGMA legacy_alter_table").scalar_one() == 0
    finally:
        engine.dispose()


def test_column_migration_preserves_existing_rows_and_is_safe_if_column_exists(
    tmp_path: Path,
) -> None:
    engine = make_engine(tmp_path)
    try:
        metadata = MetaData()
        Table(
            "documents",
            metadata,
            Column("id", Integer, primary_key=True),
            Column("title", String, nullable=False),
            Column("state", String, nullable=False, server_default="inbox"),
        )
        with engine.begin() as connection:
            connection.exec_driver_sql(
                "CREATE TABLE documents (id INTEGER PRIMARY KEY, title TEXT NOT NULL)"
            )
            connection.execute(
                text("INSERT INTO documents (id, title) VALUES (7, 'existing source')")
            )

        def add_state(connection, _metadata: MetaData) -> None:
            add_column_if_missing(
                connection,
                "documents",
                "state",
                "TEXT NOT NULL DEFAULT 'inbox'",
            )

        plan = (*MIGRATIONS, Migration(LATEST_SCHEMA_VERSION + 1, "documents_state", add_state))
        run_migrations(engine, metadata, plan)
        run_migrations(engine, metadata, plan)

        with engine.connect() as connection:
            row = connection.execute(
                text("SELECT id, title, state FROM documents WHERE id = 7")
            ).one()
        assert row == (7, "existing source", "inbox")
        assert get_schema_version(engine) == LATEST_SCHEMA_VERSION + 1
    finally:
        engine.dispose()


def test_v1_database_adds_recording_lifecycle_without_touching_existing_data(
    tmp_path: Path,
) -> None:
    engine = make_engine(tmp_path)
    try:
        with engine.begin() as connection:
            connection.exec_driver_sql(
                "CREATE TABLE legacy_marker (id INTEGER PRIMARY KEY, value TEXT NOT NULL)"
            )
            connection.execute(
                text("INSERT INTO legacy_marker (id, value) VALUES (1, 'preserve me')")
            )

        run_migrations(engine, Base.metadata, (MIGRATIONS[0],))
        with engine.begin() as connection:
            connection.exec_driver_sql("DROP TABLE recording_chunks")
            connection.exec_driver_sql("DROP TABLE recording_sessions")

        history = run_migrations(engine, Base.metadata)
        repeated_history = run_migrations(engine, Base.metadata)

        inspector = inspect(engine)
        assert inspector.has_table("recording_sessions")
        assert inspector.has_table("recording_chunks")
        assert {index["name"] for index in inspector.get_indexes("recording_sessions")} >= {
            "ix_recording_sessions_status",
            "ix_recording_sessions_updated_at",
        }
        assert {index["name"] for index in inspector.get_indexes("recording_chunks")} >= {
            "ix_recording_chunks_recording_id"
        }
        with engine.connect() as connection:
            marker = connection.execute(
                text("SELECT id, value FROM legacy_marker WHERE id = 1")
            ).one()
        assert marker == (1, "preserve me")
        assert repeated_history == history
        assert get_schema_version(engine) == LATEST_SCHEMA_VERSION
    finally:
        engine.dispose()


def test_v2_database_adds_asset_store_and_source_link_without_data_loss(
    tmp_path: Path,
) -> None:
    engine = make_engine(tmp_path)
    try:
        with engine.begin() as connection:
            connection.exec_driver_sql(
                "CREATE TABLE sources (id TEXT PRIMARY KEY, title TEXT NOT NULL)"
            )
            connection.exec_driver_sql(
                "INSERT INTO sources (id, title) VALUES ('src_legacy', 'Keep this source')"
            )
            connection.exec_driver_sql(
                f"CREATE TABLE {MIGRATION_TABLE} ("
                "version INTEGER PRIMARY KEY, name TEXT NOT NULL, applied_at TEXT NOT NULL)"
            )
            connection.execute(
                text(
                    f"INSERT INTO {MIGRATION_TABLE} (version, name, applied_at) VALUES "
                    "(1, 'baseline_current_schema', '2026-01-01T00:00:00Z'), "
                    "(2, 'durable_recording_lifecycle', '2026-01-02T00:00:00Z')"
                )
            )

        run_migrations(engine, Base.metadata)
        run_migrations(engine, Base.metadata)

        inspector = inspect(engine)
        assert inspector.has_table("assets")
        assert any(column["name"] == "asset_id" for column in inspector.get_columns("sources"))
        assert "ix_sources_asset_id" in {
            index["name"] for index in inspector.get_indexes("sources")
        }
        with engine.connect() as connection:
            source = connection.execute(
                text("SELECT id, title, asset_id FROM sources WHERE id = 'src_legacy'")
            ).one()
        assert source == ("src_legacy", "Keep this source", None)
        assert get_schema_version(engine) == LATEST_SCHEMA_VERSION
    finally:
        engine.dispose()


def test_v3_database_adds_recording_recovery_fields_without_losing_session(
    tmp_path: Path,
) -> None:
    engine = make_engine(tmp_path)
    try:
        with engine.begin() as connection:
            connection.exec_driver_sql(
                """
                CREATE TABLE recording_sessions (
                    id TEXT PRIMARY KEY,
                    title TEXT NOT NULL,
                    status TEXT NOT NULL,
                    content_type TEXT NOT NULL,
                    file_name TEXT NOT NULL UNIQUE,
                    byte_size INTEGER NOT NULL,
                    next_sequence INTEGER NOT NULL,
                    created_at DATETIME NOT NULL,
                    updated_at DATETIME NOT NULL,
                    completed_at DATETIME
                )
                """
            )
            connection.exec_driver_sql(
                """
                INSERT INTO recording_sessions (
                    id, title, status, content_type, file_name, byte_size,
                    next_sequence, created_at, updated_at
                ) VALUES (
                    'rec_111111111111111111111111', 'Keep this recording',
                    'capturing', 'audio/webm',
                    'rec_111111111111111111111111.keep.webm', 42, 2,
                    '2026-01-01T00:00:00', '2026-01-01T00:01:00'
                )
                """
            )
            connection.exec_driver_sql(
                f"CREATE TABLE {MIGRATION_TABLE} ("
                "version INTEGER PRIMARY KEY, name TEXT NOT NULL, applied_at TEXT NOT NULL)"
            )
            connection.execute(
                text(
                    f"INSERT INTO {MIGRATION_TABLE} (version, name, applied_at) VALUES "
                    "(1, 'baseline_current_schema', '2026-01-01T00:00:00Z'), "
                    "(2, 'durable_recording_lifecycle', '2026-01-02T00:00:00Z'), "
                    "(3, 'immutable_source_assets', '2026-01-03T00:00:00Z')"
                )
            )

        first_history = run_migrations(engine, Base.metadata)
        assert run_migrations(engine, Base.metadata) == first_history

        columns = {column["name"] for column in inspect(engine).get_columns("recording_sessions")}
        assert {
            "transcript",
            "duration_seconds",
            "moments_json",
            "recording_context",
            "knowledge_base_id",
            "checkpoint_revision",
            "checkpoint_hash",
            "checkpointed_at",
        } <= columns
        assert "ix_recording_sessions_knowledge_base_id" in {
            index["name"] for index in inspect(engine).get_indexes("recording_sessions")
        }
        with engine.connect() as connection:
            recording = connection.execute(
                text(
                    "SELECT title, byte_size, next_sequence, transcript, duration_seconds, "
                    "moments_json, recording_context, knowledge_base_id, checkpoint_revision "
                    "FROM recording_sessions WHERE id = 'rec_111111111111111111111111'"
                )
            ).one()
        assert recording == (
            "Keep this recording",
            42,
            2,
            "",
            0,
            "[]",
            "lecture",
            None,
            0,
        )
        assert get_schema_version(engine) == LATEST_SCHEMA_VERSION
    finally:
        engine.dispose()


def test_v4_database_rekeys_sources_without_losing_identity_or_content(
    tmp_path: Path,
) -> None:
    engine = make_engine(tmp_path)
    content = "Same body, distinct capture context."
    legacy_hash = hashlib.sha256(content.encode()).hexdigest()
    try:
        run_migrations(engine, Base.metadata, MIGRATIONS[:4])
        with engine.begin() as connection:
            connection.execute(
                text(
                    "INSERT INTO sources "
                    "(id, title, kind, content, content_hash, created_at) "
                    "VALUES (:id, :title, :kind, :content, :content_hash, CURRENT_TIMESTAMP)"
                ),
                {
                    "id": "src_legacy_identity",
                    "title": "Legacy title",
                    "kind": "note",
                    "content": content,
                    "content_hash": legacy_hash,
                },
            )

        history = run_migrations(engine, Base.metadata)
        assert run_migrations(engine, Base.metadata) == history
        with engine.connect() as connection:
            row = connection.execute(
                text(
                    "SELECT title, kind, content, content_hash FROM sources "
                    "WHERE id = 'src_legacy_identity'"
                )
            ).one()
        assert row[:3] == ("Legacy title", "note", content)
        assert row[3] == source_fingerprint("Legacy title", "note", content)
        assert row[3] != legacy_hash
        assert get_schema_version(engine) == LATEST_SCHEMA_VERSION
    finally:
        engine.dispose()


def test_v5_database_adds_quick_note_capture_id_without_losing_notes(
    tmp_path: Path,
) -> None:
    engine = make_engine(tmp_path)
    try:
        with engine.begin() as connection:
            connection.exec_driver_sql(
                "CREATE TABLE notebook_notes ("
                "id TEXT PRIMARY KEY, title TEXT NOT NULL, content TEXT NOT NULL)"
            )
            connection.execute(
                text(
                    "INSERT INTO notebook_notes (id, title, content) "
                    "VALUES ('nte_keep', 'Keep me', 'Offline thought')"
                )
            )
            connection.exec_driver_sql(
                f"CREATE TABLE {MIGRATION_TABLE} ("
                "version INTEGER PRIMARY KEY, name TEXT NOT NULL, applied_at TEXT NOT NULL)"
            )
            names = [migration.name for migration in MIGRATIONS[:5]]
            for version, name in enumerate(names, start=1):
                connection.execute(
                    text(
                        f"INSERT INTO {MIGRATION_TABLE} "
                        "(version, name, applied_at) VALUES (:version, :name, '2026-01-01')"
                    ),
                    {"version": version, "name": name},
                )

        run_migrations(engine, Base.metadata)
        columns = {column["name"] for column in inspect(engine).get_columns("notebook_notes")}
        indexes = {index["name"] for index in inspect(engine).get_indexes("notebook_notes")}
        with engine.connect() as connection:
            note = connection.execute(
                text(
                    "SELECT id, title, content, client_capture_id FROM notebook_notes "
                    "WHERE id = 'nte_keep'"
                )
            ).one()
        assert "client_capture_id" in columns
        assert "ix_notebook_notes_client_capture_id" in indexes
        assert note == ("nte_keep", "Keep me", "Offline thought", None)
        assert get_schema_version(engine) == LATEST_SCHEMA_VERSION
    finally:
        engine.dispose()


def test_v6_database_creates_one_stable_workspace_and_device_tables(
    tmp_path: Path,
) -> None:
    engine = make_engine(tmp_path)
    try:
        run_migrations(engine, Base.metadata, MIGRATIONS[:6])
        with engine.begin() as connection:
            connection.exec_driver_sql("DROP TABLE device_pairing_sessions")
            connection.exec_driver_sql("DROP TABLE paired_devices")
            connection.exec_driver_sql("DROP TABLE workspace_identity")

        history = run_migrations(engine, Base.metadata)
        with engine.connect() as connection:
            first_identity = connection.execute(
                text("SELECT singleton_key, workspace_id, display_name FROM workspace_identity")
            ).one()
        repeated = run_migrations(engine, Base.metadata)
        with engine.connect() as connection:
            second_identity = connection.execute(
                text("SELECT singleton_key, workspace_id, display_name FROM workspace_identity")
            ).one()

        inspector = inspect(engine)
        assert inspector.has_table("workspace_identity")
        assert inspector.has_table("paired_devices")
        assert inspector.has_table("device_pairing_sessions")
        assert first_identity == second_identity
        assert first_identity[0] == "primary"
        assert str(first_identity[1]).startswith("wsp_")
        assert repeated == history
        assert get_schema_version(engine) == LATEST_SCHEMA_VERSION
    finally:
        engine.dispose()


def test_v7_database_adds_web_snapshot_provenance_without_losing_sources(
    tmp_path: Path,
) -> None:
    engine = make_engine(tmp_path)
    content = "Existing source remains intact."
    try:
        run_migrations(engine, Base.metadata, MIGRATIONS[:7])
        with engine.begin() as connection:
            # The current baseline creates current metadata even when a historical
            # plan is used, so remove the v8 table to model an actual shipped v7 DB.
            connection.exec_driver_sql("DROP TABLE web_snapshots")
            connection.execute(
                text(
                    "INSERT INTO assets "
                    "(id, content_hash, original_name, media_type, size_bytes, "
                    "relative_path, created_at) VALUES "
                    "('ast_11111111111111111111111111111111', :asset_hash, "
                    "'legacy.html', 'text/html', 6, 'aa/legacy.html', CURRENT_TIMESTAMP)"
                ),
                {"asset_hash": "a" * 64},
            )
            connection.execute(
                text(
                    "INSERT INTO sources "
                    "(id, title, kind, content, content_hash, asset_id, created_at) VALUES "
                    "('src_legacy_web_ready', 'Existing source', 'link', :content, "
                    ":content_hash, 'ast_11111111111111111111111111111111', "
                    "CURRENT_TIMESTAMP)"
                ),
                {
                    "content": content,
                    "content_hash": source_fingerprint("Existing source", "link", content),
                },
            )

        history = run_migrations(engine, Base.metadata)
        assert run_migrations(engine, Base.metadata) == history
        inspector = inspect(engine)
        assert inspector.has_table("web_snapshots")
        assert {
            "source_id",
            "asset_id",
            "client_capture_id",
            "request_fingerprint",
            "original_url",
            "final_url",
            "captured_at",
            "status",
            "content_type",
            "content_hash",
        } <= {column["name"] for column in inspector.get_columns("web_snapshots")}
        with engine.connect() as connection:
            source = connection.execute(
                text(
                    "SELECT title, content, asset_id FROM sources WHERE id = 'src_legacy_web_ready'"
                )
            ).one()
        assert source == (
            "Existing source",
            content,
            "ast_11111111111111111111111111111111",
        )
        assert get_schema_version(engine) == LATEST_SCHEMA_VERSION
    finally:
        engine.dispose()


def test_v8_web_snapshot_rows_gain_nullable_request_identity_without_data_loss(
    tmp_path: Path,
) -> None:
    engine = make_engine(tmp_path)
    content = "# Web snapshot\n\nExisting v8 capture remains intact."
    asset_id = "ast_22222222222222222222222222222222"
    source_id = "src_existing_v8_web_capture"
    snapshot_id = "wbs_22222222222222222222222222222222"
    try:
        run_migrations(engine, Base.metadata, MIGRATIONS[:8])
        with engine.begin() as connection:
            # Baseline uses current metadata; remove the v9 column to model a
            # database that was genuinely created by the shipped v8 schema.
            connection.exec_driver_sql("ALTER TABLE web_snapshots DROP COLUMN request_fingerprint")
            connection.execute(
                text(
                    "INSERT INTO assets "
                    "(id, content_hash, original_name, media_type, size_bytes, "
                    "relative_path, created_at) VALUES "
                    "(:id, :content_hash, 'legacy-v8.html', 'text/html', 12, "
                    "'bb/legacy-v8.html', CURRENT_TIMESTAMP)"
                ),
                {"id": asset_id, "content_hash": "b" * 64},
            )
            connection.execute(
                text(
                    "INSERT INTO sources "
                    "(id, title, kind, content, content_hash, asset_id, created_at) "
                    "VALUES (:id, 'Existing v8 capture', 'link', :content, "
                    ":content_hash, :asset_id, CURRENT_TIMESTAMP)"
                ),
                {
                    "id": source_id,
                    "content": content,
                    "content_hash": source_fingerprint("Existing v8 capture", "link", content),
                    "asset_id": asset_id,
                },
            )
            connection.execute(
                text(
                    "INSERT INTO web_snapshots "
                    "(id, source_id, asset_id, client_capture_id, original_url, "
                    "final_url, captured_at, status, content_type, content_hash, "
                    "created_at) VALUES "
                    "(:id, :source_id, :asset_id, 'legacy_capture_1234', "
                    "'https://example.com/legacy', 'https://example.com/legacy', "
                    "CURRENT_TIMESTAMP, 200, 'text/html', :content_hash, "
                    "CURRENT_TIMESTAMP)"
                ),
                {
                    "id": snapshot_id,
                    "source_id": source_id,
                    "asset_id": asset_id,
                    "content_hash": "b" * 64,
                },
            )

        history = run_migrations(engine, Base.metadata)
        assert run_migrations(engine, Base.metadata) == history
        assert "request_fingerprint" in {
            column["name"] for column in inspect(engine).get_columns("web_snapshots")
        }
        with engine.connect() as connection:
            row = connection.execute(
                text(
                    "SELECT source_id, asset_id, client_capture_id, original_url, "
                    "request_fingerprint FROM web_snapshots WHERE id = :id"
                ),
                {"id": snapshot_id},
            ).one()
        assert row == (
            source_id,
            asset_id,
            "legacy_capture_1234",
            "https://example.com/legacy",
            None,
        )
        assert get_schema_version(engine) == LATEST_SCHEMA_VERSION
    finally:
        engine.dispose()


def test_v9_database_adds_immutable_artifact_history_without_touching_library(
    tmp_path: Path,
) -> None:
    engine = make_engine(tmp_path)
    try:
        run_migrations(engine, Base.metadata, MIGRATIONS[:9])
        with engine.begin() as connection:
            # Baseline adopts current metadata, so remove the future table to
            # reproduce the schema that the shipped v9 application created.
            connection.exec_driver_sql("DROP TABLE artifact_unit_bindings")
            connection.exec_driver_sql("DROP TABLE artifacts")
            connection.execute(
                text(
                    "INSERT INTO knowledge_bases "
                    "(id, title, eyebrow, subtitle, question, description, color, "
                    "status, created_at, updated_at) VALUES "
                    "('kept-library', 'Kept library', 'Personal knowledge', "
                    "'A field worth shaping', 'What should remain?', "
                    "'Existing content', 'green', 'Outline', "
                    "CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)"
                )
            )

        history = run_migrations(engine, Base.metadata)
        assert run_migrations(engine, Base.metadata) == history
        inspector = inspect(engine)
        assert inspector.has_table("artifacts")
        assert {
            "id",
            "workspace_id",
            "knowledge_base_id",
            "client_request_id",
            "request_fingerprint",
            "lineage_id",
            "version_number",
            "supersedes_artifact_id",
            "format",
            "audience",
            "title",
            "content",
            "content_hash",
            "manifest_hash",
            "accepted_unit_ids_json",
            "revision_snapshot_json",
            "provenance_json",
            "kind",
            "style",
            "brief",
            "origin",
            "scope_json",
            "inputs_json",
            "outline_json",
            "citations_json",
            "created_at",
            "trashed_at",
            "trash_batch_id",
        } == {column["name"] for column in inspector.get_columns("artifacts")}
        assert inspector.has_table("artifact_unit_bindings")
        assert {
            "id",
            "artifact_id",
            "position",
            "unit_id",
            "revision_id",
            "content_hash",
        } == {column["name"] for column in inspector.get_columns("artifact_unit_bindings")}
        assert {
            tuple(constraint["column_names"])
            for constraint in inspector.get_unique_constraints("artifacts")
        } >= {
            ("lineage_id", "version_number"),
            ("workspace_id", "client_request_id"),
        }
        assert {
            tuple(constraint["column_names"])
            for constraint in inspector.get_unique_constraints("artifact_unit_bindings")
        } >= {
            ("artifact_id", "position"),
            ("artifact_id", "unit_id"),
        }
        binding_foreign_keys = {
            tuple(foreign_key["constrained_columns"]): foreign_key["referred_table"]
            for foreign_key in inspector.get_foreign_keys("artifact_unit_bindings")
        }
        assert binding_foreign_keys == {
            ("artifact_id",): "artifacts",
            ("unit_id",): "knowledge_units",
            ("revision_id",): "knowledge_unit_revisions",
        }
        with engine.connect() as connection:
            assert connection.execute(
                text("SELECT title, description FROM knowledge_bases WHERE id = 'kept-library'")
            ).one() == ("Kept library", "Existing content")
        assert get_schema_version(engine) == LATEST_SCHEMA_VERSION
    finally:
        engine.dispose()


def _prepare_pre_release_outputs(engine) -> str:
    """Reach v11, then replace the Output tables as a pre-release build left them."""

    run_migrations(engine, Base.metadata, MIGRATIONS[:11])
    with engine.begin() as connection:
        connection.exec_driver_sql("DROP TABLE artifact_unit_bindings")
        connection.exec_driver_sql("DROP TABLE artifacts")
        connection.execute(
            text(
                "INSERT INTO knowledge_bases "
                "(id, title, eyebrow, subtitle, question, description, color, "
                "status, created_at, updated_at) VALUES "
                "('cells', 'Cells', 'Personal knowledge', 'A field worth shaping', "
                "'Which markers?', 'Existing content', 'green', 'Outline', "
                "CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)"
            )
        )
        return connection.execute(text("SELECT workspace_id FROM workspace_identity")).scalar_one()


def test_v11_outputs_without_request_identity_are_repaired_in_place(tmp_path: Path) -> None:
    engine = make_engine(tmp_path)
    try:
        workspace_id = _prepare_pre_release_outputs(engine)
        with engine.begin() as connection:
            connection.exec_driver_sql(
                "CREATE TABLE artifacts ("
                "id VARCHAR(40) PRIMARY KEY, "
                "workspace_id VARCHAR(40) NOT NULL REFERENCES workspace_identity(workspace_id), "
                "knowledge_base_id VARCHAR(160) NOT NULL REFERENCES knowledge_bases(id), "
                "lineage_id VARCHAR(40) NOT NULL, version_number INTEGER NOT NULL, "
                "supersedes_artifact_id VARCHAR(40) REFERENCES artifacts(id), "
                "format VARCHAR(40) NOT NULL, audience VARCHAR(40) NOT NULL, "
                "title VARCHAR(160) NOT NULL, content TEXT NOT NULL, "
                "content_hash VARCHAR(64) NOT NULL, manifest_hash VARCHAR(64) NOT NULL, "
                "accepted_unit_ids_json TEXT NOT NULL, revision_snapshot_json TEXT NOT NULL, "
                "provenance_json TEXT NOT NULL, created_at DATETIME NOT NULL, "
                "UNIQUE (lineage_id, version_number))"
            )
            connection.execute(
                text(
                    "INSERT INTO artifacts VALUES ('art_old', :workspace, 'cells', 'lin_1', 1, "
                    "NULL, 'markdown', 'self', 'Marker review', '# Markers', :hash, :hash, "
                    "'[]', '{}', '{}', CURRENT_TIMESTAMP)"
                ),
                {"workspace": workspace_id, "hash": "a" * 64},
            )

        history = run_migrations(engine, Base.metadata)
        assert run_migrations(engine, Base.metadata) == history

        inspector = inspect(engine)
        assert {"client_request_id", "request_fingerprint"} <= {
            column["name"] for column in inspector.get_columns("artifacts")
        }
        assert any(
            index["unique"] and index["column_names"] == ["workspace_id", "client_request_id"]
            for index in inspector.get_indexes("artifacts")
        )
        assert not inspector.has_table("artifacts_legacy")
        sessions = create_session_factory(engine)
        with session_scope(sessions) as session:
            kept = session.scalars(select(Artifact)).one()
            assert (kept.id, kept.title, kept.content) == ("art_old", "Marker review", "# Markers")
            assert kept.trashed_at is None and kept.trash_batch_id is None
            assert kept.client_request_id == "legacy-art_old"
            assert len(kept.request_fingerprint) == 64
            assert session.execute(text("PRAGMA foreign_key_check")).all() == []
        assert get_schema_version(engine) == LATEST_SCHEMA_VERSION
    finally:
        engine.dispose()


def test_unrecognised_output_tables_are_kept_as_legacy_beside_current_ones(
    tmp_path: Path,
) -> None:
    engine = make_engine(tmp_path)
    try:
        workspace_id = _prepare_pre_release_outputs(engine)
        with engine.begin() as connection:
            connection.exec_driver_sql(
                "CREATE TABLE artifacts (id VARCHAR(40) PRIMARY KEY, "
                "knowledge_base_id VARCHAR(160) NOT NULL, title TEXT NOT NULL, "
                "body TEXT NOT NULL)"
            )
            # Same name the current table's index needs.
            connection.exec_driver_sql(
                "CREATE INDEX ix_artifacts_knowledge_base_id ON artifacts (knowledge_base_id)"
            )
            connection.exec_driver_sql(
                "CREATE TABLE artifact_unit_bindings (id VARCHAR(40) PRIMARY KEY, "
                "artifact_id VARCHAR(40) NOT NULL REFERENCES artifacts(id), "
                "unit_id VARCHAR(40) NOT NULL)"
            )
            connection.exec_driver_sql(
                "INSERT INTO artifacts VALUES ('art_draft', 'cells', 'Draft', 'Early body')"
            )
            connection.exec_driver_sql(
                "INSERT INTO artifact_unit_bindings VALUES ('bind_1', 'art_draft', 'unit_1')"
            )

        run_migrations(engine, Base.metadata)

        inspector = inspect(engine)
        assert {column["name"] for column in inspector.get_columns("artifacts")} == {
            column.name for column in Artifact.__table__.columns
        }
        assert "ix_artifacts_knowledge_base_id" in {
            index["name"] for index in inspector.get_indexes("artifacts")
        }
        assert [
            foreign_key["referred_table"]
            for foreign_key in inspector.get_foreign_keys("artifact_unit_bindings_legacy")
        ] == ["artifacts_legacy"]
        with engine.connect() as connection:
            assert connection.execute(
                text("SELECT id, title, body FROM artifacts_legacy")
            ).one() == ("art_draft", "Draft", "Early body")
            assert connection.execute(
                text("SELECT id, artifact_id FROM artifact_unit_bindings_legacy")
            ).one() == ("bind_1", "art_draft")
            assert connection.execute(text("PRAGMA foreign_key_check")).all() == []
        sessions = create_session_factory(engine)
        with session_scope(sessions) as session:
            assert (
                session.scalars(select(Artifact).where(Artifact.workspace_id == workspace_id)).all()
                == []
            )
        assert get_schema_version(engine) == LATEST_SCHEMA_VERSION
    finally:
        engine.dispose()


def test_v12_database_gains_trash_columns_without_touching_rows(tmp_path: Path) -> None:
    engine = make_engine(tmp_path)
    trash_columns = {"trashed_at", "trash_batch_id"}
    try:
        run_migrations(engine, Base.metadata, MIGRATIONS[:12])
        with engine.begin() as connection:
            # Baseline adopts current metadata; remove what v12 did not have.
            for table_name in ("knowledge_bases", "sources", "notebook_notes"):
                for column_name in sorted(trash_columns):
                    connection.exec_driver_sql(f"DROP INDEX ix_{table_name}_{column_name}")
                    connection.exec_driver_sql(
                        f"ALTER TABLE {table_name} DROP COLUMN {column_name}"
                    )
            connection.execute(
                text(
                    "INSERT INTO sources (id, title, kind, content, content_hash, created_at) "
                    "VALUES ('src_kept', 'Kept', 'note', 'Body', :hash, CURRENT_TIMESTAMP)"
                ),
                {"hash": "c" * 64},
            )
        assert "trashed_at" not in {c["name"] for c in inspect(engine).get_columns("sources")}

        run_migrations(engine, Base.metadata)

        inspector = inspect(engine)
        for table_name in ("knowledge_bases", "sources", "notebook_notes"):
            assert trash_columns <= {c["name"] for c in inspector.get_columns(table_name)}
            assert {
                f"ix_{table_name}_trashed_at",
                f"ix_{table_name}_trash_batch_id",
            } <= {index["name"] for index in inspector.get_indexes(table_name)}
        with engine.connect() as connection:
            assert connection.execute(
                text("SELECT title, trashed_at FROM sources WHERE id = 'src_kept'")
            ).one() == ("Kept", None)
        assert get_schema_version(engine) == LATEST_SCHEMA_VERSION
    finally:
        engine.dispose()


def test_v16_database_gains_speech_clips(tmp_path: Path) -> None:
    """Read aloud shipped its table without a migration; v17 adds it to older databases."""

    engine = make_engine(tmp_path)
    try:
        run_migrations(engine, Base.metadata, MIGRATIONS[:16])
        with engine.begin() as connection:
            # Baseline adopts current metadata; drop the table a v16 app never made.
            connection.exec_driver_sql("DROP TABLE speech_clips")
        assert not inspect(engine).has_table("speech_clips")

        history = run_migrations(engine, Base.metadata)
        assert run_migrations(engine, Base.metadata) == history
        inspector = inspect(engine)
        assert {column["name"] for column in inspector.get_columns("speech_clips")} == {
            column.name for column in Base.metadata.tables["speech_clips"].columns
        }
        assert {
            "ix_speech_clips_message_id",
            "ix_speech_clips_cache_key",
        } <= {index["name"] for index in inspector.get_indexes("speech_clips")}
        with engine.connect() as connection:
            # The query that failed before, when Settings asked for the cache's size.
            assert connection.exec_driver_sql(
                "SELECT COUNT(id), COALESCE(SUM(audio_bytes), 0) FROM speech_clips"
            ).one() == (0, 0)
        assert get_schema_version(engine) == LATEST_SCHEMA_VERSION
    finally:
        engine.dispose()


def test_v18_database_counts_waiting_suggestions_as_saved_knowledge(tmp_path: Path) -> None:
    """Saving an answer is the only review step now, so suggestions still waiting are saved."""

    engine = make_engine(tmp_path)
    try:
        run_migrations(engine, Base.metadata, MIGRATIONS[:18])
        assert get_schema_version(engine) == 18
        sessions = create_session_factory(engine)
        statuses = ("pending", "held", "accepted", "rejected")
        with session_scope(sessions) as session:
            session.add(KnowledgeSession(id="ses_1", knowledge_base_id="base"))
            session.flush()
            for status in statuses:
                session.add(
                    SessionMessage(
                        id=f"msg_{status}",
                        session_id="ses_1",
                        role="assistant",
                        content=f"The {status} answer",
                    )
                )
            session.flush()
            for status in statuses:
                session.add(
                    KnowledgeProposal(
                        id=f"prp_{status}",
                        knowledge_base_id="base",
                        session_id="ses_1",
                        message_id=f"msg_{status}",
                        title=status,
                        content=f"The {status} answer",
                        status=status,
                    )
                )
            session.flush()
            # Held back after it was accepted, and removed after it was accepted.
            for status, unit_status in (("held", "provisional"), ("rejected", "deprecated")):
                session.add(
                    KnowledgeUnit(
                        id=f"unt_{status}",
                        knowledge_base_id="base",
                        title=status,
                        status=unit_status,
                    )
                )
                session.flush()
                session.add(
                    KnowledgeUnitRevision(
                        id=f"urv_{status}",
                        unit_id=f"unt_{status}",
                        revision_number=1,
                        content=f"The {status} answer",
                        source_proposal_id=f"prp_{status}",
                    )
                )

        history = run_migrations(engine, Base.metadata)
        assert run_migrations(engine, Base.metadata) == history

        with session_scope(sessions) as session:
            assert dict(
                session.execute(select(KnowledgeProposal.id, KnowledgeProposal.status)).all()
            ) == {
                "prp_pending": "accepted",
                "prp_held": "accepted",
                "prp_accepted": "accepted",
                "prp_rejected": "rejected",
            }
            # The held answer's unit is trusted again; the removed one stays removed.
            assert dict(session.execute(select(KnowledgeUnit.id, KnowledgeUnit.status)).all()) == {
                "unt_held": "trusted",
                "unt_rejected": "deprecated",
            }
        assert get_schema_version(engine) == LATEST_SCHEMA_VERSION
    finally:
        engine.dispose()


def test_v19_outputs_gain_agent_columns_and_a_checks_table_without_losing_versions(
    tmp_path: Path,
) -> None:
    """A version from the old builder stays a readable report; its format becomes its style."""

    engine = make_engine(tmp_path)
    agent_columns = {
        "kind", "style", "brief", "origin", "scope_json", "inputs_json", "outline_json",
        "citations_json",
    }
    try:
        workspace_id = _prepare_pre_release_outputs(engine)
        with engine.begin() as connection:
            # An Outputs table as a v11 to v19 app had it: request identity, no agent columns.
            current = [
                column.name for column in Artifact.__table__.columns
                if column.name not in agent_columns
            ]
            assert "client_request_id" in current
            connection.exec_driver_sql(
                "CREATE TABLE artifacts ("
                "id VARCHAR(40) PRIMARY KEY, "
                "workspace_id VARCHAR(40) NOT NULL REFERENCES workspace_identity(workspace_id), "
                "knowledge_base_id VARCHAR(160) NOT NULL REFERENCES knowledge_bases(id), "
                "client_request_id VARCHAR(128) NOT NULL, "
                "request_fingerprint VARCHAR(64) NOT NULL, "
                "lineage_id VARCHAR(40) NOT NULL, version_number INTEGER NOT NULL, "
                "supersedes_artifact_id VARCHAR(40) REFERENCES artifacts(id), "
                "format VARCHAR(40) NOT NULL, audience VARCHAR(40) NOT NULL, "
                "title VARCHAR(160) NOT NULL, content TEXT NOT NULL, "
                "content_hash VARCHAR(64) NOT NULL, manifest_hash VARCHAR(64) NOT NULL, "
                "accepted_unit_ids_json TEXT NOT NULL, revision_snapshot_json TEXT NOT NULL, "
                "provenance_json TEXT NOT NULL, created_at DATETIME NOT NULL, "
                "UNIQUE (lineage_id, version_number), "
                "UNIQUE (workspace_id, client_request_id))"
            )
            connection.execute(
                text(
                    "INSERT INTO artifacts VALUES ('art_old', :workspace, 'cells', 'req_1', "
                    ":hash, 'lin_1', 1, NULL, 'teaching_path', 'student', 'Markers', "
                    "'# Markers', :hash, :hash, '[]', '[]', '{}', CURRENT_TIMESTAMP)"
                ),
                {"workspace": workspace_id, "hash": "a" * 64},
            )

        history = run_migrations(engine, Base.metadata)
        assert run_migrations(engine, Base.metadata) == history

        inspector = inspect(engine)
        assert not inspector.has_table("artifacts_legacy")
        assert {column["name"] for column in inspector.get_columns("artifacts")} == {
            column.name for column in Artifact.__table__.columns
        }
        assert inspector.has_table("artifact_checks")
        assert [
            foreign_key["referred_table"]
            for foreign_key in inspector.get_foreign_keys("artifact_checks")
        ] == ["artifacts"]
        sessions = create_session_factory(engine)
        with session_scope(sessions) as session:
            kept = session.scalars(select(Artifact)).one()
            assert (kept.id, kept.format, kept.title) == ("art_old", "teaching_path", "Markers")
            assert (kept.kind, kept.style, kept.origin) == ("report", "teaching_path", "legacy")
            assert (kept.brief, kept.scope_json, kept.inputs_json) == ("", "{}", "{}")
            assert (kept.outline_json, kept.citations_json) == ("[]", "[]")
        assert get_schema_version(engine) == LATEST_SCHEMA_VERSION
    finally:
        engine.dispose()


def test_v20_database_gains_session_briefs_without_losing_conversations(tmp_path: Path) -> None:
    engine = make_engine(tmp_path)
    try:
        run_migrations(engine, Base.metadata, MIGRATIONS[:20])
        with engine.begin() as connection:
            # Baseline adopts current metadata; remove what a v20 app never had.
            connection.exec_driver_sql("ALTER TABLE knowledge_sessions DROP COLUMN brief_json")
            connection.execute(
                text(
                    "INSERT INTO knowledge_sessions (id, knowledge_base_id, title, summary, "
                    "selected_source_ids_json, pinned, archived, created_at, updated_at) "
                    "VALUES ('ses_old', 'kb', 'Kept', '', '[]', 0, 0, "
                    "CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)"
                )
            )
        assert "brief_json" not in {
            c["name"] for c in inspect(engine).get_columns("knowledge_sessions")
        }

        history = run_migrations(engine, Base.metadata)
        assert run_migrations(engine, Base.metadata) == history
        with engine.connect() as connection:
            assert connection.execute(
                text("SELECT title, brief_json FROM knowledge_sessions WHERE id = 'ses_old'")
            ).one() == ("Kept", "{}")
        assert get_schema_version(engine) == LATEST_SCHEMA_VERSION
    finally:
        engine.dispose()


def test_v27_recordings_keep_the_timer_estimate_when_audio_duration_is_added(
    tmp_path: Path,
) -> None:
    engine = make_engine(tmp_path)
    try:
        run_migrations(engine, Base.metadata, MIGRATIONS[:27])
        sessions = create_session_factory(engine)
        with session_scope(sessions) as session:
            session.add(RecordingSession(
                id="rec_0123456789abcdef01234567", title="Kept recording",
                file_name="kept.webm", status="completed", duration_seconds=17,
            ))
        with engine.begin() as connection:
            connection.exec_driver_sql(
                "ALTER TABLE recording_sessions DROP COLUMN audio_duration_ms"
            )
        history = run_migrations(engine, Base.metadata)
        assert run_migrations(engine, Base.metadata) == history
        with session_scope(sessions) as session:
            recording = session.get(RecordingSession, "rec_0123456789abcdef01234567")
            assert recording.duration_seconds == 17
            assert recording.audio_duration_ms is None
            assert recording.effective_duration_seconds == 17
    finally:
        engine.dispose()


def test_v22_database_gains_transcript_segments_without_losing_recordings(tmp_path: Path) -> None:
    engine = make_engine(tmp_path)
    try:
        run_migrations(engine, Base.metadata, MIGRATIONS[:22])
        with engine.begin() as connection:
            # Baseline adopts current metadata; remove what a v22 app never had.
            connection.exec_driver_sql(
                "ALTER TABLE recording_sessions DROP COLUMN transcript_segments_json"
            )
            connection.execute(
                text(
                    "INSERT INTO recording_sessions (id, title, status, content_type, file_name, "
                    "byte_size, next_sequence, transcript, duration_seconds, moments_json, "
                    "recording_context, checkpoint_revision, created_at, updated_at) "
                    "VALUES ('rec_old', 'Kept', 'completed', 'audio/webm', 'old.webm', 0, 0, "
                    "'[00:00] Hello', 5, '[]', 'lecture', 0, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)"
                )
            )
        history = run_migrations(engine, Base.metadata)
        assert run_migrations(engine, Base.metadata) == history
        with engine.connect() as connection:
            assert connection.execute(
                text(
                    "SELECT transcript, transcript_segments_json FROM recording_sessions "
                    "WHERE id = 'rec_old'"
                )
            ).one() == ("[00:00] Hello", None)
        assert get_schema_version(engine) == LATEST_SCHEMA_VERSION
    finally:
        engine.dispose()


def test_v25_database_loses_the_upgrade_table_and_keeps_its_recordings(tmp_path: Path) -> None:
    engine = make_engine(tmp_path)
    try:
        run_migrations(engine, Base.metadata, MIGRATIONS[:25])
        with engine.begin() as connection:
            # A v25 app had background upgrades in this table.
            connection.exec_driver_sql(
                "CREATE TABLE transcript_upgrades (recording_id VARCHAR PRIMARY KEY, "
                "state VARCHAR(16), old_transcript TEXT)"
            )
            connection.exec_driver_sql(
                "INSERT INTO transcript_upgrades VALUES ('rec_old', 'failed', '[00:00] Hello')"
            )
            connection.execute(
                text(
                    "INSERT INTO recording_sessions (id, title, status, content_type, file_name, "
                    "byte_size, next_sequence, transcript, duration_seconds, moments_json, "
                    "recording_context, checkpoint_revision, created_at, updated_at) "
                    "VALUES ('rec_old', 'Kept', 'completed', 'audio/webm', 'old.webm', 0, 0, "
                    "'[00:00] Hello', 5, '[]', 'lecture', 0, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)"
                )
            )
        history = run_migrations(engine, Base.metadata)
        assert run_migrations(engine, Base.metadata) == history
        assert not inspect(engine).has_table("transcript_upgrades")
        with engine.connect() as connection:
            assert connection.execute(
                text("SELECT transcript FROM recording_sessions WHERE id = 'rec_old'")
            ).scalar_one() == "[00:00] Hello"
        assert get_schema_version(engine) == LATEST_SCHEMA_VERSION
    finally:
        engine.dispose()


def test_v24_database_gets_one_place_per_source_and_a_shared_order(tmp_path: Path) -> None:
    engine = make_engine(tmp_path)
    try:
        run_migrations(engine, Base.metadata, MIGRATIONS[:24])
        with engine.begin() as connection:
            # Baseline adopts current metadata; put back the table a v24 app had.
            connection.exec_driver_sql("DROP TABLE topic_sources")
            connection.exec_driver_sql(
                "CREATE TABLE topic_sources (id VARCHAR PRIMARY KEY, "
                "topic_id VARCHAR NOT NULL REFERENCES topic_nodes (id) ON DELETE CASCADE, "
                "source_id VARCHAR NOT NULL REFERENCES sources (id) ON DELETE CASCADE, "
                "created_at DATETIME NOT NULL, UNIQUE (topic_id, source_id))"
            )
            connection.exec_driver_sql(
                "INSERT INTO knowledge_bases (id, title, eyebrow, subtitle, question, "
                "description, color, status, created_at, updated_at) VALUES "
                "('kb_1', 'One', '', '', 'q', 'd', 'green', 'Outline', "
                "'2026-01-01', '2026-01-01')"
            )
            for number, name in ((1, "a"), (2, "b"), (3, "c")):
                connection.exec_driver_sql(
                    "INSERT INTO sources (id, title, kind, content, content_hash, created_at) "
                    f"VALUES ('src_{name}', '{name}', 'note', '{name}', 'h{number}', "
                    "'2026-01-01')"
                )
            # Two top-level sections in a stored order, one sub-section.
            for topic, parent, position, created in (
                ("t_second", None, 1, "2026-01-02"),
                ("t_first", None, 0, "2026-01-03"),
                ("t_sub", "t_first", 0, "2026-01-04"),
            ):
                connection.exec_driver_sql(
                    "INSERT INTO topic_nodes (id, knowledge_base_id, parent_id, title, "
                    "description, position, version, created_at) VALUES "
                    f"('{topic}', 'kb_1', {'NULL' if parent is None else repr(parent)}, "
                    f"'{topic}', '', {position}, 1, '{created}')"
                )
            for link, topic, source, created in (
                ("l1", "t_first", "src_a", "2026-02-01"),
                ("l2", "t_second", "src_a", "2026-02-02"),  # a repeat: dropped
                ("l3", "t_first", "src_b", "2026-02-03"),
                ("l4", "t_second", "src_c", "2026-02-04"),
            ):
                connection.exec_driver_sql(
                    "INSERT INTO topic_sources (id, topic_id, source_id, created_at) VALUES "
                    f"('{link}', '{topic}', '{source}', '{created}')"
                )
        history = run_migrations(engine, Base.metadata)
        assert [item.name for item in history[24:29]] == [
            "library_contents",
            "drop_transcript_upgrades",
            "artifact_conversations",
            "recording_audio_duration",
            "model_usage",
        ]
        assert run_migrations(engine, Base.metadata) == history
        with engine.connect() as connection:
            links = connection.execute(
                text("SELECT id, knowledge_base_id, position FROM topic_sources ORDER BY id")
            ).all()
            nodes = connection.execute(
                text("SELECT id, position FROM topic_nodes ORDER BY id")
            ).all()
        # The earliest placement of a_source stays; sections come before sources.
        assert links == [("l1", "kb_1", 1), ("l3", "kb_1", 2), ("l4", "kb_1", 0)]
        assert nodes == [("t_first", 0), ("t_second", 1), ("t_sub", 0)]
        indexes = {index["name"] for index in inspect(engine).get_indexes("topic_sources")}
        assert "ux_topic_sources_base_source" in indexes
        with pytest.raises(Exception, match="UNIQUE"), engine.begin() as connection:
            connection.exec_driver_sql(
                "INSERT INTO topic_sources (id, topic_id, source_id, created_at, "
                "knowledge_base_id, position) VALUES "
                "('l9', 't_second', 'src_b', '2026-03-01', 'kb_1', 5)"
            )
    finally:
        engine.dispose()
