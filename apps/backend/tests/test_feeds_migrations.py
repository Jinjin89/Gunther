import json
from collections.abc import Iterator
from datetime import datetime
from pathlib import Path

import pytest
from pydantic import ValidationError
from sqlalchemy import Engine, inspect, select
from sqlalchemy.exc import IntegrityError

from gunther.database import Base, create_database_engine, create_session_factory
from gunther.feed_language import (
    detect_language,
    detect_language_with_origin,
    item_language,
    normalize_language_code,
)
from gunther.migrations import (
    LATEST_SCHEMA_VERSION,
    MIGRATIONS,
    MigrationError,
    get_schema_version,
    run_migrations,
)
from gunther.models import (
    FeedEntry,
    FeedItem,
    FeedItemKey,
    FeedItemTranslation,
    FeedSubscription,
    KnowledgeBaseRecord,
)
from gunther.schemas import (
    FeedArticleTranslationInput,
    FeedCardTranslationBatchInput,
    FeedContentBlockOut,
    FeedItemOut,
    FeedPreviewInput,
    FeedReaderInput,
    FeedReaderOut,
    FeedTranslationOut,
)
from gunther.service_settings import ServiceSettingsError, ServiceSettingsStore

ENGLISH = "The latest findings include results from multiple independent studies."
CHINESE = "研究人员公布了最新的实验结果并讨论了这些发现的潜在影响。"


@pytest.mark.parametrize(("sample", "language"), [
    (ENGLISH, "en"),
    (CHINESE, "zh"),
    ("分析 DNA 和 RNA 测序数据的方法与实验结果", "zh"),
    ("日本語の研究で使われたデータ解析手法について説明します。", "other"),
    ("한국어 연구에서 사용한 분석 방법에 대해 설명합니다.", "other"),
    ("Научные результаты нового исследования опубликованы сегодня.", "other"),
    ("简短消息", None),
    ("Only 123!", None),
    ("12345" * 20, None),
    ("a" * 19, None),
    ("汉" * 6 + "a" * 14, "zh"),
    ("汉" * 5 + "a" * 15, "other"),
    ("汉" * 4 + "a" * 16, "en"),
    ("汉" * 30 + "あ", "other"),
    ("汉" * 30 + "가", "other"),
])
def test_feed_language_uses_letters_and_script_shares(sample: str, language: str | None) -> None:
    assert detect_language(sample) == language


@pytest.mark.parametrize(("code", "language"), [
    ("zh", "zh"), (" zh-CN ", "zh"), ("zh-Hans", "zh"), ("zh-Hant-TW", "zh"),
    ("chi", "zh"), ("ZHO", "zh"), ("en", "en"), ("en-US", "en"), ("en-gb", "en"),
    ("ENG", "en"), ("fr-CA", "other"), ("jpn", "other"), ("ko", "other"),
    ("eng-GB", "en"), ("zho-Hant", "zh"), ("fr", "other"), ("fr-FR", "other"),
    ("de", "other"), ("es", "other"), ("ja", "other"), ("ko-KR", "other"),
    (None, None), ("", None), ("   ", None), ("Und", None), ("und-Latn", None),
    ("en--US", None), ("zh/invalid", None), ("123", None),
])
def test_normalize_feed_language_code(code: str | None, language: str | None) -> None:
    assert normalize_language_code(code) == language


def test_listing_language_distinguishes_declarations_from_script_estimates() -> None:
    for explicit, expected in (
        ("fr", ("other", True)), ("eng", ("en", True)), ("zh-Hant", ("zh", True)),
        (None, ("en", False)), ("und", ("en", False)), ("--", ("en", False)),
    ):
        assert detect_language_with_origin(ENGLISH, "", explicit=explicit) == expected
        assert item_language(ENGLISH, "", explicit=explicit) == expected[0]
    assert detect_language_with_origin("短", "") == (None, False)
    assert detect_language_with_origin("", "", [{"text": CHINESE}]) == ("zh", False)


def test_item_language_prefers_metadata_and_samples_only_visible_listing_content() -> None:
    assert item_language(CHINESE, "", explicit="eng") == "en"
    assert item_language(ENGLISH, "", explicit="chi") == "zh"
    assert item_language(ENGLISH, "", explicit="spa") == "other"
    assert item_language("x", CHINESE, explicit="und") == "zh"
    assert item_language("", "", [{"text": ENGLISH}]) == "en"
    assert item_language("", "", [{"items": [CHINESE]}]) == "zh"
    assert item_language("", "", [{"headers": [CHINESE]}]) == "zh"
    assert item_language("", "", [{"rows": [["x", ENGLISH]]}]) == "en"
    assert item_language("", "", [{"url": ENGLISH, "alt": CHINESE}]) is None
    assert item_language("", "", [{"text": " " * 2_000 + ENGLISH}]) is None
    assert item_language("", "", [{"text": "a" * 2_000}, {"items": ["あ"]}]) == "en"


def test_feed_contract_preserves_old_blocks_and_uses_scalar_offsets() -> None:
    old = FeedContentBlockOut.model_validate({
        "kind": "paragraph", "text": "Original", "links": [{"text": "More", "url": "/page"}],
    })
    assert old.links[0].text == "More" and not old.runs and not old.ordered
    block = FeedContentBlockOut.model_validate({
        "kind": "list", "items": ["🔬论文"], "ordered": True,
        "itemRuns": [[{"start": 1, "end": 3, "marks": ["strong"]}]],
    })
    run = block.item_runs[0][0]
    assert block.items[0][run.start:run.end] == "论文"
    assert block.model_dump(by_alias=True)["itemRuns"][0][0]["marks"] == ["strong"]
    for runs in (
        [{"start": 0, "end": 4}],
        [{"start": 0, "end": 2}, {"start": 1, "end": 3}],
        [{"start": 2, "end": 3}, {"start": 0, "end": 1}],
    ):
        with pytest.raises(ValidationError):
            FeedContentBlockOut(kind="paragraph", text="🔬论文", runs=runs)
    assert FeedReaderInput().mode == "manual"
    assert FeedPreviewInput(adapter="openalex", config={}).adapter == "openalex"
    with pytest.raises(ValidationError):
        FeedCardTranslationBatchInput(item_ids=["id"] * 41, target_language="en")


def test_feed_verification_fields_are_optional_and_use_camel_case() -> None:
    request = {"itemIds": ["one"], "targetLanguage": "en"}
    first = FeedCardTranslationBatchInput.model_validate(request)
    first.expected_digests["one"] = "digest"
    assert FeedCardTranslationBatchInput.model_validate(request).expected_digests == {}
    assert first.model_dump(by_alias=True)["expectedDigests"] == {"one": "digest"}
    article = FeedArticleTranslationInput(target_language="en")
    assert article.model_dump(by_alias=True)["expectedContentDigest"] is None
    for schema, field, alias, default in (
        (FeedTranslationOut, "source_digest", "sourceDigest", None),
        (FeedReaderOut, "content_digest", "contentDigest", None),
        (FeedItemOut, "auto_reader_eligible", "autoReaderEligible", False),
    ):
        assert schema.model_fields[field].alias == alias
        assert schema.model_fields[field].default is default


@pytest.fixture
def engine(tmp_path: Path) -> Iterator[Engine]:
    database = create_database_engine(f"sqlite+pysqlite:///{tmp_path / 'feeds.sqlite'}")
    try:
        yield database
    finally:
        database.dispose()


def test_new_feed_schema_and_translation_identity_and_cascade(engine: Engine) -> None:
    history = run_migrations(engine, Base.metadata)
    assert LATEST_SCHEMA_VERSION == get_schema_version(engine) == 46
    assert history[-1].name == "feeds_v4_intelligence_context_hashes"
    assert run_migrations(engine, Base.metadata) == history
    inspector = inspect(engine)
    assert inspector.get_pk_constraint("feed_item_translations")["constrained_columns"] == [
        "item_id", "source_digest", "scope", "target_language",
    ]
    indexes = inspector.get_indexes("feed_item_translations")
    assert {i["name"]: i["column_names"] for i in indexes} == {
        "ix_feed_item_translations_lookup": ["item_id", "scope", "target_language"],
    }
    sessions = create_session_factory(engine)
    with sessions.begin() as session:
        item = FeedItem(
            id="item", title=CHINESE, url="https://example.org/",
            canonical_url="https://example.org/", version_digest="original",
        )
        session.add(item)
        session.flush()
        assert item.language is None and item.depth == "unknown"
        for scope, target, digest in (
            ("card", "en", "v1"), ("card", "zh", "v1"), ("card", "en", "v2"),
            ("article", "en", "v1"),
        ):
            session.add(FeedItemTranslation(
                item_id=item.id, source_digest=digest, scope=scope, target_language=target,
                body_json="{}", model="local",
            ))
    with sessions.begin() as session:
        rows = session.scalars(select(FeedItemTranslation)).all()
        assert len(rows) == 4
        assert all(row.created_at and not row.truncated for row in rows)
        original = session.get(FeedItem, "item")
        assert original.title == CHINESE and original.version_digest == "original"
        session.delete(original)
        session.flush()
        assert session.scalar(select(FeedItemTranslation)) is None


def _legacy_feeds(engine: Engine, version: int) -> None:
    """Install the columns actually present before v41, independent of today's ORM defaults."""
    run_migrations(engine, Base.metadata, MIGRATIONS[:version])
    with engine.begin() as db:
        # Drop children first so SQLite can enforce their references throughout setup.
        for name in (
            "feed_item_translations", "feed_item_keys", "feed_entries",
            "feed_items", "feed_subscriptions",
        ):
            db.exec_driver_sql(f"DROP TABLE {name}")
        adapters = "'rss_atom', 'arxiv', 'pubmed', 'web_watch'"
        if version >= 39:
            adapters += ", 'page_links', 'sitemap', 'rsshub'"
        db.exec_driver_sql(f"""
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
        """)
        db.exec_driver_sql("""
            CREATE TABLE feed_items (
                id TEXT PRIMARY KEY, url TEXT NOT NULL, canonical_url TEXT NOT NULL, pdf_url TEXT,
                title TEXT NOT NULL, summary TEXT NOT NULL, authors_json TEXT NOT NULL, venue TEXT,
                identifiers_json TEXT NOT NULL, published_at DATETIME, published_text TEXT,
                first_seen_at DATETIME NOT NULL, last_seen_at DATETIME NOT NULL, state TEXT NOT NULL
                    CHECK (state IN ('unread', 'read', 'dismissed')), bookmarked BOOLEAN NOT NULL,
                extra_json TEXT NOT NULL, version_digest TEXT NOT NULL
            )
        """)
        if version >= 39:
            db.exec_driver_sql(
                "ALTER TABLE feed_subscriptions ADD COLUMN category TEXT NOT NULL DEFAULT 'news'"
                " CHECK (category IN ('articles', 'news', 'papers', 'media', "
                "'discussions', 'releases'))"
            )
            db.exec_driver_sql("ALTER TABLE feed_subscriptions ADD COLUMN retry_after DATETIME")
        # Recreate the children and restore the indexes supported by the old schema.
        MIGRATIONS[37].upgrade(db, Base.metadata)
        if version < 40:
            db.exec_driver_sql("ALTER TABLE feed_entries DROP COLUMN absent_since")
        db.execute(KnowledgeBaseRecord.__table__.insert().values(
            id="kb", title="Library", question="", description="",
        ))
        db.exec_driver_sql("""
            INSERT INTO feed_subscriptions
                (id, adapter, title, config_json, config_fingerprint, knowledge_base_id,
                 refresh_interval_minutes, etag, last_modified, last_status, skipped_entries_count,
                 enabled, position, created_at, updated_at)
            VALUES ('sub', 'pubmed', 'Updates', '{}', 'fingerprint', 'kb',
                    60, 'validator', 'modified', 'ok', 2, 1, 3,
                    CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)
        """)
        if version >= 39:
            db.exec_driver_sql("UPDATE feed_subscriptions SET retry_after = '2030-01-01 00:00:00'")
        db.exec_driver_sql(
            """
            INSERT INTO feed_items
                (id, url, canonical_url, title, summary, authors_json, identifiers_json,
                 first_seen_at, last_seen_at, state, bookmarked, extra_json, version_digest)
            VALUES (?, 'https://example.org/', 'https://example.org/', ?, ?, '[]', '[]',
                    CURRENT_TIMESTAMP, CURRENT_TIMESTAMP, 'read', 1, ?, 'original')
            """,
            [
                ("item", "Title", "", json.dumps({"_blocks": [{"text": CHINESE}]})),
                ("english", "Title", ENGLISH, "{}"),
                ("short", "Short", "", "{"),
            ],
        )
        db.execute(FeedEntry.__table__.insert().values(
            subscription_id="sub", guid="guid", item_id="item",
        ))
        db.execute(FeedItemKey.__table__.insert().values(key="link", item_id="item"))


@pytest.mark.parametrize("version", [38, 39, 40])
def test_upgrades_preserve_feed_content_and_backfill_language(engine: Engine, version: int) -> None:
    _legacy_feeds(engine, version)
    run_migrations(engine, Base.metadata)
    assert get_schema_version(engine) == 46
    with engine.begin() as db:
        assert db.exec_driver_sql("PRAGMA foreign_keys").scalar_one() == 1
        assert db.exec_driver_sql("PRAGMA legacy_alter_table").scalar_one() == 0
        assert db.exec_driver_sql("PRAGMA foreign_key_check").all() == []
        assert "ix_feed_items_language_stream" in {
            index["name"] for index in inspect(db).get_indexes("feed_items")
        }
        assert inspect(db).has_table("feed_item_translations")
        sub = db.execute(select(FeedSubscription.__table__)).mappings().one()
        assert sub["id"] == "sub" and sub["config_fingerprint"] == "fingerprint"
        assert sub["etag"] == "validator" and sub["last_modified"] == "modified"
        assert sub["category"] == ("papers" if version == 38 else "news")
        assert sub["retry_after"] == (None if version == 38 else datetime(2030, 1, 1))
        assert sub["reader_policy"] == "manual"
        assert sub["catalog_id"] is None and sub["domain"] is None
        assert sub["knowledge_base_id"] == "kb" and sub["position"] == 3
        rows = {r["id"]: r for r in db.execute(select(FeedItem.__table__)).mappings()}
        assert {key: r["language"] for key, r in rows.items()} == {
            "item": "zh", "english": "en", "short": None,
        }
        assert rows["item"]["extra_json"] == json.dumps({"_blocks": [{"text": CHINESE}]})
        assert rows["item"]["state"] == "read" and rows["item"]["bookmarked"]
        assert rows["item"]["version_digest"] == "original"
        assert {key: row["depth"] for key, row in rows.items()} == {
            "item": "abstract", "english": "summary", "short": "link",
        }
        assert db.scalar(select(FeedItemKey.item_id)) == "item"
        entry = db.execute(select(FeedEntry.__table__)).mappings().one()
        keys = (entry["subscription_id"], entry["guid"], entry["item_id"])
        assert keys == ("sub", "guid", "item")
        assert entry["absent_since"] is None
        for adapter in ("europe_pmc", "openalex", "sec_edgar"):
            db.execute(FeedSubscription.__table__.insert().values(
                id=adapter, adapter=adapter, title=adapter, config_json="{}",
                config_fingerprint=adapter, reader_policy="on_open",
            ))
        with pytest.raises(IntegrityError):
            db.exec_driver_sql("UPDATE feed_subscriptions SET reader_policy='invalid'")
        with pytest.raises(IntegrityError):
            db.exec_driver_sql("UPDATE feed_items SET depth='invalid'")
        db.exec_driver_sql("DELETE FROM knowledge_bases WHERE id='kb'")
        assert db.scalar(select(FeedSubscription.knowledge_base_id).filter_by(id="sub")) is None
        db.exec_driver_sql("DELETE FROM feed_subscriptions WHERE id='sub'")
        assert db.scalar(select(FeedEntry.guid)) is None
        assert db.scalar(select(FeedItemKey.item_id)) == "item"


@pytest.mark.parametrize("definition", [
    "VARCHAR(16)", "VARCHAR(16) NOT NULL DEFAULT 'unknown'",
    "VARCHAR(16) NOT NULL DEFAULT 'link'",
])
def test_v41_repairs_partial_depth_and_preserves_entry_links(
    engine: Engine, definition: str,
) -> None:
    _legacy_feeds(engine, 40)
    with engine.begin() as db:
        db.exec_driver_sql(f"ALTER TABLE feed_items ADD COLUMN depth {definition}")
        db.exec_driver_sql("ALTER TABLE feed_items ADD COLUMN language VARCHAR(16)")
        db.exec_driver_sql("UPDATE feed_items SET depth='bad', language='und' WHERE id='english'")
        db.exec_driver_sql("UPDATE feed_items SET depth='unknown' WHERE id='short'")
        db.exec_driver_sql("UPDATE feed_items SET language='fr-FR' WHERE id='item'")
        if "NOT NULL" in definition:
            db.exec_driver_sql("UPDATE feed_items SET depth='unknown' WHERE id='item'")
        else:
            assert db.scalar(select(FeedItem.depth).where(FeedItem.id == "item")) is None
        for key, blocks, depth in (
            ("several", [{"text": "First"}, {"text": "Second"}], "unknown"),
            ("long", [{"text": "a" * 600}], "unknown"),
            ("observed", [{"text": "a" * 600}], "record"),
        ):
            db.execute(FeedItem.__table__.insert().values(
                id=key, url="https://example.org/", canonical_url="https://example.org/",
                title="Title", depth=depth, language="zh-Hans", version_digest=key,
                extra_json=json.dumps({"_blocks": blocks}),
            ))

    run_migrations(engine, Base.metadata)
    with engine.begin() as db:
        rows = {r.id: (r.depth, r.language) for r in db.execute(
            select(FeedItem.id, FeedItem.depth, FeedItem.language)
        )}
        assert rows == {
            "item": ("abstract", "other"), "english": ("summary", "en"),
            "short": ("link", None), "several": ("body", "zh"),
            "long": ("body", "zh"), "observed": ("record", "zh"),
        }
        assert db.scalar(select(FeedItemKey.item_id)) == "item"
        assert db.scalar(select(FeedEntry.item_id)) == "item"
        assert db.scalar(select(FeedItem.version_digest).where(FeedItem.id == "item")) == "original"
        assert db.exec_driver_sql("PRAGMA foreign_key_check").all() == []
        column = next(c for c in inspect(db).get_columns("feed_items") if c["name"] == "depth")
        assert not column["nullable"] and column["default"] == "'unknown'"
        for invalid in (None, "bad"):
            with pytest.raises(IntegrityError):
                db.exec_driver_sql("UPDATE feed_items SET depth=? WHERE id='short'", (invalid,))


def test_v41_adapter_semantics_take_priority_over_visible_blocks(engine: Engine) -> None:
    expected = {
        "web_watch": "snippet", "arxiv": "abstract", "pubmed": "abstract",
        "europe_pmc": "abstract", "openalex": "abstract", "sec_edgar": "record",
        "sitemap": "link", "page_links": "link",
    }
    run_migrations(engine, Base.metadata, MIGRATIONS[:40])
    with engine.begin() as db:
        for adapter in expected:
            db.execute(FeedSubscription.__table__.insert().values(
                id=adapter, adapter=adapter, title="Feed", config_json="{}",
                config_fingerprint=adapter,
            ))
            db.execute(FeedItem.__table__.insert().values(
                id=adapter, title=ENGLISH, summary="Short", url="https://example.org/",
                canonical_url="https://example.org/", version_digest="version",
                extra_json=json.dumps({"_blocks": [{"text": ENGLISH}, {"text": CHINESE}]}),
            ))
            db.execute(FeedEntry.__table__.insert().values(
                subscription_id=adapter, guid="guid", item_id=adapter,
            ))
    run_migrations(engine, Base.metadata)
    with engine.connect() as db:
        assert {r.id: r.depth for r in db.execute(select(FeedItem.id, FeedItem.depth))} == expected


@pytest.mark.parametrize("defect", ["missing-cascade", "incomplete-key", "missing-columns"])
def test_v41_repairs_partial_translation_cache_and_preserves_live_rows(
    engine: Engine, defect: str,
) -> None:
    _legacy_feeds(engine, 40)
    with engine.begin() as db:
        db.exec_driver_sql("ALTER TABLE feed_items ADD COLUMN depth VARCHAR(16)")
        db.exec_driver_sql("ALTER TABLE feed_items ADD COLUMN language VARCHAR(16)")
        key = "item_id, source_digest, scope"
        if defect != "incomplete-key":
            key += ", target_language"
        reference = "REFERENCES feed_items(id) ON DELETE CASCADE"
        if defect == "missing-cascade":
            reference = ""
        db.exec_driver_sql(f"""
            CREATE TABLE feed_item_translations (
                item_id VARCHAR(40) NOT NULL {reference},
                source_digest VARCHAR(64) NOT NULL,
                scope VARCHAR(16) NOT NULL CHECK (scope IN ('card', 'article')),
                target_language VARCHAR(8) NOT NULL CHECK (target_language IN ('zh', 'en')),
                source_language VARCHAR(8), body_json TEXT NOT NULL, model VARCHAR(120) NOT NULL,
                truncated BOOLEAN NOT NULL DEFAULT 0, created_at DATETIME NOT NULL,
                PRIMARY KEY ({key})
            )
        """)
        db.execute(FeedItemTranslation.__table__.insert(), [
            {
                "item_id": item_id, "source_digest": "version", "scope": "card",
                "target_language": "en", "body_json": '{"title":"Reading"}', "model": "local",
            }
            for item_id in (["item"] if reference else ["item", "orphan"])
        ])
        if defect == "missing-columns":
            db.exec_driver_sql("ALTER TABLE feed_item_translations DROP COLUMN source_language")
            db.exec_driver_sql("ALTER TABLE feed_item_translations DROP COLUMN truncated")
    run_migrations(engine, Base.metadata)
    with engine.begin() as db:
        inspector = inspect(db)
        table = "feed_item_translations"
        assert inspector.get_pk_constraint(table)["constrained_columns"] == [
            "item_id", "source_digest", "scope", "target_language",
        ]
        [fk] = inspector.get_foreign_keys(table)
        assert fk["constrained_columns"] == ["item_id"] and fk["referred_table"] == "feed_items"
        assert fk["referred_columns"] == ["id"] and fk["options"]["ondelete"] == "CASCADE"
        assert db.exec_driver_sql("PRAGMA foreign_key_check").all() == []
        saved = db.execute(select(FeedItemTranslation.__table__)).mappings().one()
        assert saved["item_id"] == "item" and saved["source_digest"] == "version"
        assert saved["body_json"] == '{"title":"Reading"}' and not saved["truncated"]
        db.exec_driver_sql("DELETE FROM feed_items WHERE id = 'item'")
        assert db.scalar(select(FeedItemTranslation.item_id)) is None
        assert db.scalar(select(FeedEntry.guid)) is None
        assert db.scalar(select(FeedItemKey.key)) is None


def test_v41_preserves_explicit_hints_during_a_partial_upgrade(engine: Engine) -> None:
    _legacy_feeds(engine, 40)
    with engine.begin() as db:
        db.exec_driver_sql("ALTER TABLE feed_subscriptions ADD COLUMN catalog_id VARCHAR(120)")
        db.exec_driver_sql("ALTER TABLE feed_subscriptions ADD COLUMN domain VARCHAR(32)")
        db.exec_driver_sql("ALTER TABLE feed_subscriptions ADD COLUMN reader_policy VARCHAR(16)")
        db.exec_driver_sql(
            "UPDATE feed_subscriptions SET catalog_id='stream', domain='medicine', "
            "reader_policy='on_open'"
        )
        db.exec_driver_sql("ALTER TABLE feed_items ADD COLUMN language VARCHAR(16)")
        db.exec_driver_sql("UPDATE feed_items SET language='other' WHERE id='item'")

    run_migrations(engine, Base.metadata)
    with engine.connect() as db:
        sub = db.execute(select(FeedSubscription.__table__)).mappings().one()
        assert sub["catalog_id"] == "stream" and sub["domain"] == "medicine"
        assert sub["reader_policy"] == "on_open"
        assert db.scalar(select(FeedItem.language).where(FeedItem.id == "item")) == "other"
        assert db.scalar(select(FeedItem.language).where(FeedItem.id == "english")) == "en"
        assert db.exec_driver_sql("PRAGMA foreign_key_check").all() == []


def test_v41_rolls_back_on_invalid_item_reference(engine: Engine) -> None:
    _legacy_feeds(engine, 40)
    with engine.connect() as db:
        db.exec_driver_sql("PRAGMA foreign_keys=OFF")
        db.exec_driver_sql("UPDATE feed_item_keys SET item_id='missing'")
        db.commit()
        db.exec_driver_sql("PRAGMA foreign_keys=ON")
    with pytest.raises(MigrationError, match="feed_item_keys"):
        run_migrations(engine, Base.metadata)
    assert get_schema_version(engine) == 40
    inspector = inspect(engine)
    assert not inspector.has_table("feed_item_translations")
    assert "language" not in {c["name"] for c in inspector.get_columns("feed_items")}
    with engine.connect() as db:
        assert db.exec_driver_sql("PRAGMA foreign_keys").scalar_one() == 1
        assert db.exec_driver_sql("PRAGMA legacy_alter_table").scalar_one() == 0
        assert db.scalar(select(FeedEntry.subscription_id)) == "sub"


def test_feed_preferences_are_atomic_and_do_not_reconnect_models(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    path = tmp_path / "settings.json"
    path.write_text(json.dumps({"values": {}, "developer": {"traces": True}}))
    store = ServiceSettingsStore(path)
    assert store.feeds_preferences() == {
        "reading_language": None, "display_mode": "original", "view_mode": "magazine",
    }
    updates, reconnects = [], []
    store.subscribe(
        lambda: updates.append(store.feeds_preferences()),
        reconnect_models=lambda: reconnects.append(True),
    )
    store.save_feeds_preferences(reading_language="zh")
    saved = store.save_feeds_preferences(display_mode="bilingual")
    assert saved == {
        "reading_language": "zh", "display_mode": "bilingual", "view_mode": "magazine",
    }
    assert ServiceSettingsStore(path).feeds_preferences() == saved
    assert json.loads(path.read_text())["developer"] == {"traces": True}
    previous = path.read_bytes()

    def fail_write(*_args):
        raise OSError("disk full")

    with monkeypatch.context() as patch:
        patch.setattr("gunther.service_settings.os.replace", fail_write)
        with pytest.raises(OSError):
            store.save_feeds_preferences(reading_language="en", display_mode="translated")
    for invalid in (
        {"display_mode": "invalid"}, {"reading_language": "other"},
        {"reading_language": "en", "clear_reading_language": True},
        {"clear_reading_language": "yes"},
    ):
        with pytest.raises(ServiceSettingsError):
            store.save_feeds_preferences(**invalid)
    assert store.feeds_preferences() == saved
    assert path.read_bytes() == previous
    assert len(updates) == 2 and not reconnects
    store.save_feeds_preferences(clear_reading_language=True)
    assert ServiceSettingsStore(path).feeds_preferences() == {
        "reading_language": None, "display_mode": "bilingual", "view_mode": "magazine",
    }
    assert len(updates) == 3 and not reconnects


def test_feed_preferences_recover_valid_fields_and_fill_missing_defaults(tmp_path: Path) -> None:
    path = tmp_path / "settings.json"
    path.write_text(json.dumps({"feeds": {"reading_language": "en"}}))
    store = ServiceSettingsStore(path)
    assert store.feeds_preferences() == {
        "reading_language": "en", "display_mode": "original", "view_mode": "magazine",
    }
    invalid = {"reading_language": "unknown", "display_mode": "translated"}
    path.write_text(json.dumps({"feeds": invalid}))
    store = ServiceSettingsStore(path)
    assert store.feeds_preferences() == {
        "reading_language": None, "display_mode": "translated", "view_mode": "magazine",
    }
    store.save_developer(traces=True)
    assert ServiceSettingsStore(path).feeds_preferences() == store.feeds_preferences()


def test_migration_44_parses_string_timestamps_and_rejects_duplicate_name_keys(
    tmp_path: Path,
) -> None:
    from gunther.migrations import MIGRATION_TABLE
    from gunther.models import FeedGroup

    engine = create_database_engine(f"sqlite+pysqlite:///{tmp_path / 'm44_ts.sqlite'}")
    try:
        run_migrations(engine, Base.metadata)
        with engine.begin() as db:
            db.exec_driver_sql("PRAGMA foreign_keys = OFF")
            db.exec_driver_sql("PRAGMA legacy_alter_table = ON")
            db.exec_driver_sql("DROP TABLE feed_groups")
            db.exec_driver_sql(
                "CREATE TABLE feed_groups (id VARCHAR(40) PRIMARY KEY, name TEXT, "
                "created_at TEXT)"
            )
            db.exec_driver_sql(
                "INSERT INTO feed_groups (id, name, created_at) VALUES "
                "('g1', '  Alpha  ', '2026-05-01T12:30:45Z')"
            )
            db.exec_driver_sql(f"DELETE FROM {MIGRATION_TABLE} WHERE version >= 44")
        run_migrations(engine, Base.metadata)
        with create_session_factory(engine)() as session:
            group = session.get(FeedGroup, "g1")
            assert group is not None
            assert group.name == "Alpha"
            assert group.name_key == "alpha"
            assert group.created_at == datetime(2026, 5, 1, 12, 30, 45)

        # Duplicate normalized name_key must fail explicitly instead of silently dropping rows.
        with engine.begin() as db:
            db.exec_driver_sql("PRAGMA foreign_keys = OFF")
            db.exec_driver_sql("PRAGMA legacy_alter_table = ON")
            db.exec_driver_sql("DROP TABLE feed_groups")
            db.exec_driver_sql(
                "CREATE TABLE feed_groups (id VARCHAR(40) PRIMARY KEY, name TEXT)"
            )
            db.exec_driver_sql(
                "INSERT INTO feed_groups (id, name) VALUES ('a', 'Macro'), ('b', 'ｍacro')"
            )
            db.exec_driver_sql(f"DELETE FROM {MIGRATION_TABLE} WHERE version >= 44")
        with pytest.raises(MigrationError, match="Duplicate normalized"):
            run_migrations(engine, Base.metadata)
    finally:
        engine.dispose()


def test_migration_46_upgrades_v45_intelligence_caches_with_context_hashes(tmp_path: Path) -> None:
    from gunther.migrations import MIGRATION_TABLE

    engine = create_database_engine(f"sqlite+pysqlite:///{tmp_path / 'v45_to_v46.sqlite'}")
    try:
        run_migrations(engine, Base.metadata)
        with engine.begin() as db:
            db.exec_driver_sql("PRAGMA foreign_keys = OFF")
            db.exec_driver_sql("DROP TABLE feed_briefs")
            db.exec_driver_sql(
                "CREATE TABLE feed_briefs (id VARCHAR(40) PRIMARY KEY, "
                "cache_key VARCHAR(64) NOT NULL UNIQUE, group_id VARCHAR(40), "
                "scope_key VARCHAR(40) NOT NULL, language VARCHAR(16) NOT NULL, "
                "model_label TEXT NOT NULL, payload_json TEXT NOT NULL, "
                "generated_at DATETIME NOT NULL)"
            )
            db.exec_driver_sql("DROP TABLE feed_signal_scores")
            db.exec_driver_sql(
                "CREATE TABLE feed_signal_scores (id VARCHAR(40) PRIMARY KEY, "
                "group_id VARCHAR(40) NOT NULL, item_id VARCHAR(40) NOT NULL, "
                "score_key VARCHAR(64) NOT NULL UNIQUE, signal VARCHAR(16) NOT NULL, "
                "reason TEXT NOT NULL, model_label TEXT NOT NULL, created_at DATETIME NOT NULL)"
            )
            db.exec_driver_sql(f"DELETE FROM {MIGRATION_TABLE} WHERE version >= 46")
        history = run_migrations(engine, Base.metadata)
        assert LATEST_SCHEMA_VERSION == get_schema_version(engine) == 46
        assert history[-1].name == "feeds_v4_intelligence_context_hashes"
        inspector = inspect(engine)
        assert "context_hash" in {c["name"] for c in inspector.get_columns("feed_briefs")}
        sig_cols = {c["name"] for c in inspector.get_columns("feed_signal_scores")}
        assert {"context_hash", "language"}.issubset(sig_cols)
        assert any(
            fk["referred_table"] == "feed_groups"
            and (fk.get("options", {}).get("ondelete") or "").upper() == "CASCADE"
            for fk in inspector.get_foreign_keys("feed_briefs")
        )
        assert any(
            fk["referred_table"] == "feed_items"
            and (fk.get("options", {}).get("ondelete") or "").upper() == "CASCADE"
            for fk in inspector.get_foreign_keys("feed_signal_scores")
        )
    finally:
        engine.dispose()
