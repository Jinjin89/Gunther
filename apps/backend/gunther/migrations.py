"""Small, dependency-free schema migrations for Gunther's SQLite database.

Add a migration by appending a :class:`Migration` to ``MIGRATIONS``. Upgrade
functions receive the active connection and the application's current
``MetaData``. They should use idempotent checks, such as
``add_column_if_missing``, because a previously unversioned database may
already contain some or all of a change.

The baseline deliberately calls ``MetaData.create_all(checkfirst=True)``. On a
new database it creates the current schema; on a legacy database it adopts the
existing tables without replacing them or deleting their data. Every later
migration then runs in version order.
"""

from __future__ import annotations

import hashlib
import json
import logging
import secrets
import unicodedata
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime

from sqlalchemy import CheckConstraint, Engine, MetaData, Table, inspect, select, text
from sqlalchemy.engine import Connection

from gunther.content import search_tokens
from gunther.database import connection_transaction
from gunther.feed_language import block_text, item_language, normalize_language_code
from gunther.source_identity import source_fingerprint

logger = logging.getLogger(__name__)

MIGRATION_TABLE = "gunther_schema_migrations"


class MigrationError(RuntimeError):
    """Base error for invalid migration definitions or database state."""


class MigrationExecutionError(MigrationError):
    """A migration failed and its transaction was rolled back."""

    def __init__(self, migration: Migration) -> None:
        super().__init__(f"Migration {migration.version} ({migration.name}) failed")
        self.migration = migration


MigrationUpgrade = Callable[[Connection, MetaData], None]


@dataclass(frozen=True, slots=True)
class Migration:
    """One immutable, ordered schema change."""

    version: int
    name: str
    upgrade: MigrationUpgrade
    rebuilds_parent: bool = False


@dataclass(frozen=True, slots=True)
class MigrationRecord:
    """One successfully committed row from the migration history."""

    version: int
    name: str
    applied_at: str


def _create_current_schema(connection: Connection, metadata: MetaData) -> None:
    metadata.create_all(bind=connection, checkfirst=True)


def _create_recording_lifecycle_tables(connection: Connection, metadata: MetaData) -> None:
    """Add durable recording sessions to databases already baselined at v1."""

    for table_name in ("recording_sessions", "recording_chunks"):
        table = metadata.tables.get(table_name)
        if table is not None:
            table.create(bind=connection, checkfirst=True)


def _create_asset_store(connection: Connection, metadata: MetaData) -> None:
    assets = metadata.tables.get("assets")
    if assets is not None:
        assets.create(bind=connection, checkfirst=True)
    if inspect(connection).has_table("sources"):
        add_column_if_missing(
            connection,
            "sources",
            "asset_id",
            "TEXT REFERENCES assets(id) ON DELETE SET NULL",
        )
        connection.exec_driver_sql(
            "CREATE INDEX IF NOT EXISTS ix_sources_asset_id ON sources (asset_id)"
        )


def _add_recording_recovery_checkpoints(
    connection: Connection, _metadata: MetaData
) -> None:
    """Persist transcript/UI progress for recording recovery after a restart."""

    if not inspect(connection).has_table("recording_sessions"):
        return
    columns = (
        ("transcript", "TEXT NOT NULL DEFAULT ''"),
        ("duration_seconds", "INTEGER NOT NULL DEFAULT 0"),
        ("moments_json", "TEXT NOT NULL DEFAULT '[]'"),
        ("recording_context", "TEXT NOT NULL DEFAULT 'lecture'"),
        ("knowledge_base_id", "TEXT"),
        ("checkpoint_revision", "INTEGER NOT NULL DEFAULT 0"),
        ("checkpoint_hash", "TEXT"),
        ("checkpointed_at", "DATETIME"),
    )
    for column_name, definition in columns:
        add_column_if_missing(
            connection,
            "recording_sessions",
            column_name,
            definition,
        )
    connection.exec_driver_sql(
        "CREATE INDEX IF NOT EXISTS ix_recording_sessions_knowledge_base_id "
        "ON recording_sessions (knowledge_base_id)"
    )


def _separate_source_identity_from_body_hash(
    connection: Connection, _metadata: MetaData
) -> None:
    """Make title and kind part of Source identity while preserving exact retries."""

    required = {"id", "title", "kind", "content", "content_hash"}
    if not inspect(connection).has_table("sources"):
        return
    available = {
        str(column["name"]) for column in inspect(connection).get_columns("sources")
    }
    if not required.issubset(available):
        # Some deliberately partial legacy schemas are adopted only so their
        # unrelated data can be inspected. There is nothing safe to rehash.
        return

    rows = connection.execute(
        text("SELECT id, title, kind, content FROM sources ORDER BY id")
    ).mappings().all()
    for row in rows:
        connection.execute(
            text("UPDATE sources SET content_hash = :placeholder WHERE id = :id"),
            {"placeholder": f"__gunther_source_v5__{row['id']}", "id": row["id"]},
        )
    for row in rows:
        connection.execute(
            text("UPDATE sources SET content_hash = :fingerprint WHERE id = :id"),
            {
                "fingerprint": source_fingerprint(
                    str(row["title"]), str(row["kind"]), str(row["content"])
                ),
                "id": row["id"],
            },
        )


def _add_capture_idempotency(connection: Connection, _metadata: MetaData) -> None:
    """Give durable mobile outbox retries an exactly-once Quick Note boundary."""

    if not inspect(connection).has_table("notebook_notes"):
        return
    add_column_if_missing(
        connection,
        "notebook_notes",
        "client_capture_id",
        "VARCHAR(128)",
    )
    connection.exec_driver_sql(
        "CREATE UNIQUE INDEX IF NOT EXISTS ix_notebook_notes_client_capture_id "
        "ON notebook_notes (client_capture_id)"
    )


def _create_workspace_device_identity(connection: Connection, metadata: MetaData) -> None:
    """Create the durable workspace and revocable device-authentication boundary."""

    for table_name in (
        "workspace_identity",
        "paired_devices",
        "device_pairing_sessions",
    ):
        table = metadata.tables.get(table_name)
        if table is None:
            # Migration framework tests and deliberately partial legacy schemas
            # may use unrelated metadata. Production startup always supplies
            # Base.metadata with the complete device-identity boundary.
            return
        table.create(bind=connection, checkfirst=True)

    workspace_table = metadata.tables["workspace_identity"]
    workspace_count = int(
        connection.execute(text("SELECT COUNT(*) FROM workspace_identity")).scalar_one()
    )
    if workspace_count > 1:
        raise MigrationError("Gunther supports exactly one workspace identity per database")
    if workspace_count == 0:
        connection.execute(
            workspace_table.insert().values(
                singleton_key="primary",
                workspace_id=f"wsp_{secrets.token_hex(16)}",
                display_name="My Gunther Workspace",
                created_at=datetime.now(UTC).replace(tzinfo=None),
            )
        )


def _create_web_snapshot_provenance(connection: Connection, metadata: MetaData) -> None:
    """Add the immutable URL-to-Asset-to-Source provenance boundary."""

    table = metadata.tables.get("web_snapshots")
    if table is not None:
        table.create(bind=connection, checkfirst=True)


def _add_web_capture_request_identity(
    connection: Connection, _metadata: MetaData
) -> None:
    """Persist new capture intent without inventing intent for existing v8 rows."""

    if not inspect(connection).has_table("web_snapshots"):
        return
    add_column_if_missing(
        connection,
        "web_snapshots",
        "request_fingerprint",
        "VARCHAR(64)",
    )


def _create_artifact_history(connection: Connection, metadata: MetaData) -> None:
    """Create immutable, workspace-bound Output versions for existing databases."""

    for table_name in ("artifacts", "artifact_unit_bindings"):
        table = metadata.tables.get(table_name)
        if table is not None:
            table.create(bind=connection, checkfirst=True)


# Output request identity arrived after the first Output tables; a table created
# before it is repaired in place rather than set aside.
ARTIFACT_REQUEST_IDENTITY_COLUMNS = frozenset({"client_request_id", "request_fingerprint"})
# Columns migration 20 adds. Migration 12 compares a stored table with the current models,
# so these are not drift in a table that is older than they are.
AGENT_OUTPUT_COLUMNS = frozenset(
    {
        "kind",
        "style",
        "brief",
        "origin",
        "scope_json",
        "inputs_json",
        "outline_json",
        "citations_json",
    }
)
OUTPUT_TRASH_COLUMNS = {"trashed_at": "DATETIME", "trash_batch_id": "VARCHAR(40)"}


def _stored_column_drift(connection: Connection, table: Table) -> tuple[set[str], set[str]]:
    """Return the stored table's missing columns and unknown columns that block inserts."""

    inspector = inspect(connection)
    if not inspector.has_table(table.name):
        return set(), set()
    stored = {column["name"]: column for column in inspector.get_columns(table.name)}
    expected = {column.name for column in table.columns}
    blocking = {
        name
        for name, column in stored.items()
        if name not in expected and not column["nullable"] and column.get("default") is None
    }
    return expected - stored.keys(), blocking


def _set_aside_as_legacy(
    connection: Connection, table_name: str, *, name: str | None = None
) -> str:
    """Rename a table out of the way with every row, freeing its index names."""

    inspector = inspect(connection)
    base_name = name or f"{table_name}_legacy"
    legacy_name = base_name
    suffix = 2
    while inspector.has_table(legacy_name):
        legacy_name = f"{base_name}_{suffix}"
        suffix += 1
    preparer = connection.dialect.identifier_preparer
    connection.exec_driver_sql(
        f"ALTER TABLE {preparer.quote(table_name)} RENAME TO {preparer.quote(legacy_name)}"
    )
    # SQLite index names are global and the renamed table keeps its explicit
    # indexes, whose names the replacement table needs. Dropping an index keeps rows.
    for index in connection.exec_driver_sql(
        f"PRAGMA index_list({preparer.quote(legacy_name)})"
    ).all():
        if index.origin == "c":
            connection.exec_driver_sql(f"DROP INDEX {preparer.quote(index.name)}")
    return legacy_name


def _repair_legacy_artifact_tables(connection: Connection, metadata: MetaData) -> None:
    """Bring Output tables left by a pre-release build to the current shape.

    Migration 10 creates these tables with ``checkfirst``, so a table that an
    earlier build had already created kept its old columns and every query on it
    failed. No row is discarded: missing request identity is backfilled, and any
    other shape is kept under a ``_legacy`` name beside a fresh, empty table.
    """

    artifacts = metadata.tables.get("artifacts")
    bindings = metadata.tables.get("artifact_unit_bindings")
    if artifacts is None or bindings is None:
        return
    artifact_missing, artifact_blocking = _stored_column_drift(connection, artifacts)
    artifact_missing.difference_update(AGENT_OUTPUT_COLUMNS, OUTPUT_TRASH_COLUMNS)
    binding_missing, binding_blocking = _stored_column_drift(connection, bindings)

    if artifact_missing and not (
        artifact_missing - ARTIFACT_REQUEST_IDENTITY_COLUMNS
        or artifact_blocking
        or binding_missing
        or binding_blocking
    ):
        added_request_id = add_column_if_missing(
            connection, "artifacts", "client_request_id", "VARCHAR(128)"
        )
        add_column_if_missing(connection, "artifacts", "request_fingerprint", "VARCHAR(64)")
        # Synthetic identity for Outputs made before requests carried one. No client
        # sends a "legacy-" id, so an old row can never answer a new request.
        legacy_ids = connection.execute(
            text(
                "SELECT id FROM artifacts "
                "WHERE client_request_id IS NULL OR request_fingerprint IS NULL"
            )
        ).scalars().all()
        for artifact_id in legacy_ids:
            connection.execute(
                text(
                    "UPDATE artifacts SET "
                    "client_request_id = COALESCE(client_request_id, :request_id), "
                    "request_fingerprint = COALESCE(request_fingerprint, :fingerprint) "
                    "WHERE id = :id"
                ),
                {
                    "id": artifact_id,
                    "request_id": f"legacy-{artifact_id}",
                    "fingerprint": hashlib.sha256(
                        f"gunther.legacy-artifact:{artifact_id}".encode()
                    ).hexdigest(),
                },
            )
        if added_request_id:
            connection.exec_driver_sql(
                "CREATE UNIQUE INDEX IF NOT EXISTS uq_artifact_workspace_request "
                "ON artifacts (workspace_id, client_request_id)"
            )
    elif artifact_missing or artifact_blocking or binding_missing or binding_blocking:
        # An unrecognised earlier shape: keep it readable, start the current one.
        for table in (artifacts, bindings):
            if inspect(connection).has_table(table.name):
                _set_aside_as_legacy(connection, table.name)
    artifacts.create(bind=connection, checkfirst=True)
    bindings.create(bind=connection, checkfirst=True)


def _create_structured_knowledge(connection: Connection, metadata: MetaData) -> None:
    for name in (
        "source_revisions", "source_index_heads", "content_blocks", "block_embeddings",
        "processing_jobs", "topic_nodes", "topic_evidence_links",
    ):
        if name in metadata.tables:
            metadata.tables[name].create(bind=connection, checkfirst=True)
    if "content_blocks" not in metadata.tables:
        return
    connection.exec_driver_sql(
        "CREATE VIRTUAL TABLE IF NOT EXISTS knowledge_fts USING fts5("
        "block_id UNINDEXED, source_id UNINDEXED, revision_id UNINDEXED, tokens)"
    )
    connection.exec_driver_sql(
        "CREATE TRIGGER IF NOT EXISTS knowledge_fts_delete AFTER DELETE ON content_blocks "
        "BEGIN DELETE FROM knowledge_fts WHERE block_id = old.id; END"
    )


TRASHABLE_TABLES = ("knowledge_bases", "sources", "notebook_notes")


def _add_trash(connection: Connection, _metadata: MetaData) -> None:
    """Let libraries, sources and notes rest in Trash before permanent deletion."""

    for table_name in TRASHABLE_TABLES:
        if not inspect(connection).has_table(table_name):
            continue
        add_column_if_missing(connection, table_name, "trashed_at", "DATETIME")
        add_column_if_missing(connection, table_name, "trash_batch_id", "VARCHAR(40)")
        for column_name in ("trashed_at", "trash_batch_id"):
            # The names SQLAlchemy gives ``index=True``, so new databases match.
            connection.exec_driver_sql(
                f"CREATE INDEX IF NOT EXISTS ix_{table_name}_{column_name} "
                f"ON {table_name} ({column_name})"
            )


def _drop_json_vectors(connection: Connection, _metadata: MetaData) -> None:
    """Vectors now live in sqlite-vec (vector_index); drop the JSON copies.

    They belonged to the optional sentence-transformers model, which is gone.
    The bundled model embeds every source again in the background.
    """

    if inspect(connection).has_table("block_embeddings"):
        connection.exec_driver_sql("DELETE FROM block_embeddings WHERE vector_json != ''")


PAPER_TABLES = ("works", "source_papers", "topic_sources", "topic_syntheses")


def _create_paper_structure(connection: Connection, metadata: MetaData) -> None:
    """Papers, their copies, topics of whole papers, and topic overviews."""

    for name in PAPER_TABLES:
        if name in metadata.tables:
            metadata.tables[name].create(bind=connection, checkfirst=True)


def _create_source_digests(connection: Connection, metadata: MetaData) -> None:
    """Summaries written after a source is read."""

    if "source_digests" in metadata.tables:
        metadata.tables["source_digests"].create(bind=connection, checkfirst=True)


def _create_speech_clips(connection: Connection, metadata: MetaData) -> None:
    """Answers read aloud, cached so a second listen only plays."""

    if "speech_clips" in metadata.tables:
        metadata.tables["speech_clips"].create(bind=connection, checkfirst=True)


def _create_message_traces(connection: Connection, metadata: MetaData) -> None:
    """How answers were made, kept while Settings → Developer asks for it."""

    if "message_traces" in metadata.tables:
        metadata.tables["message_traces"].create(bind=connection, checkfirst=True)


def _save_knowledge_without_review(connection: Connection, _metadata: MetaData) -> None:
    """Saving an answer as knowledge is the only review step, so suggestions count as saved.

    Their knowledge units are made on the next start (``ensure_saved_knowledge_units``).
    A unit that was held back with its suggestion becomes trusted again.
    """

    inspector = inspect(connection)
    if not inspector.has_table("knowledge_proposals") or not inspector.has_table(
        "knowledge_units"
    ):
        return
    waiting = "status IN ('pending', 'held')"
    connection.execute(
        text(
            "UPDATE knowledge_units SET status = 'trusted' "
            "WHERE status = 'provisional' AND id IN ("
            "SELECT unit_id FROM knowledge_unit_revisions WHERE source_proposal_id IN ("
            f"SELECT id FROM knowledge_proposals WHERE {waiting}))"
        )
    )
    connection.execute(
        text(f"UPDATE knowledge_proposals SET status = 'accepted' WHERE {waiting}")
    )


def _create_agent_outputs(connection: Connection, metadata: MetaData) -> None:
    """Outputs built by agents: kind, style, brief, scope, outline and citations on each
    version, and a table for what the Checker found. Versions made before keep working:
    they are reports, their old format is their style, and they have no citations."""

    inspector = inspect(connection)
    if inspector.has_table("artifacts"):
        for column, definition in (
            ("kind", "VARCHAR(16) NOT NULL DEFAULT 'report'"),
            ("style", "VARCHAR(40)"),
            ("brief", "TEXT NOT NULL DEFAULT ''"),
            ("origin", "VARCHAR(16) NOT NULL DEFAULT 'legacy'"),
            ("scope_json", "TEXT NOT NULL DEFAULT '{}'"),
            ("inputs_json", "TEXT NOT NULL DEFAULT '{}'"),
            ("outline_json", "TEXT NOT NULL DEFAULT '[]'"),
            ("citations_json", "TEXT NOT NULL DEFAULT '[]'"),
        ):
            add_column_if_missing(connection, "artifacts", column, definition)
        connection.execute(
            text("UPDATE artifacts SET style = format WHERE style IS NULL AND origin = 'legacy'")
        )
    if "artifact_checks" in metadata.tables:
        metadata.tables["artifact_checks"].create(bind=connection, checkfirst=True)


def _add_session_briefs(connection: Connection, _metadata: MetaData) -> None:
    """Each conversation keeps a short brief of what the user wants (goal, constraints,
    settled, open). Older conversations start with an empty one."""

    if inspect(connection).has_table("knowledge_sessions"):
        add_column_if_missing(
            connection, "knowledge_sessions", "brief_json", "TEXT NOT NULL DEFAULT '{}'"
        )


def _add_canonical_documents(connection: Connection, metadata: MetaData) -> None:
    if inspect(connection).has_table("source_revisions"):
        add_column_if_missing(
            connection, "source_revisions", "manifest_json", "TEXT NOT NULL DEFAULT '{}'"
        )
    for name in (
        "document_elements",
        "block_element_maps",
        "element_assets",
        "reference_entries",
        "citation_mentions",
        "processing_assets",
        "artifact_assets",
    ):
        table = metadata.tables.get(name)
        if table is not None:
            table.create(bind=connection, checkfirst=True)


def _add_recording_transcript_segments(connection: Connection, _metadata: MetaData) -> None:
    """A recording keeps its transcript as sentences, check windows and paragraphs, so
    recovery restores the paragraph view. Older recordings have none (NULL)."""

    if inspect(connection).has_table("recording_sessions"):
        add_column_if_missing(
            connection, "recording_sessions", "transcript_segments_json", "TEXT"
        )


def _create_transcript_upgrades(connection: Connection, metadata: MetaData) -> None:
    """Version 24 kept background upgrades of old recordings here; version 26 drops the
    table again (a Transcribe again button replaced them), so nothing is created now."""

    if "transcript_upgrades" in metadata.tables:
        metadata.tables["transcript_upgrades"].create(bind=connection, checkfirst=True)


def _drop_transcript_upgrades(connection: Connection, _metadata: MetaData) -> None:
    """Recordings are transcribed again when the user asks, with nothing kept between runs.
    Every earlier transcript stays in its source's earlier revisions."""

    connection.exec_driver_sql("DROP TABLE IF EXISTS transcript_upgrades")


def _add_library_contents(connection: Connection, _metadata: MetaData) -> None:
    """A library's contents are arranged by the user: each source has one place in a
    library, and sections and sources share one order inside their parent.

    Older data allowed one source under several sections and ordered only the sections.
    The earliest placement is kept, and each parent is numbered sections first.
    """

    inspector = inspect(connection)
    if not inspector.has_table("topic_sources") or not inspector.has_table("topic_nodes"):
        return
    add_column_if_missing(
        connection, "topic_sources", "knowledge_base_id", "VARCHAR(160) NOT NULL DEFAULT ''"
    )
    add_column_if_missing(connection, "topic_sources", "position", "INTEGER NOT NULL DEFAULT 0")
    connection.execute(
        text(
            "UPDATE topic_sources SET knowledge_base_id = ("
            "SELECT knowledge_base_id FROM topic_nodes "
            "WHERE topic_nodes.id = topic_sources.topic_id)"
            " WHERE knowledge_base_id = ''"
        )
    )
    # One place: keep the earliest placement of each source in each library.
    repeated = [
        row[0]
        for row in connection.execute(
            text(
                "SELECT id FROM ("
                "SELECT id, ROW_NUMBER() OVER ("
                "PARTITION BY knowledge_base_id, source_id ORDER BY created_at, id) AS place "
                "FROM topic_sources) WHERE place > 1"
            )
        )
    ]
    for link_id in repeated:
        connection.execute(text("DELETE FROM topic_sources WHERE id = :id"), {"id": link_id})
    if repeated:
        logger.info("Library contents: removed %d repeated placements", len(repeated))
    connection.execute(
        text(
            "CREATE UNIQUE INDEX IF NOT EXISTS ux_topic_sources_base_source "
            "ON topic_sources (knowledge_base_id, source_id)"
        )
    )
    # Number each parent's children: sections first, then its sources.
    nodes = connection.execute(
        text(
            "SELECT id, knowledge_base_id, parent_id FROM topic_nodes "
            "ORDER BY knowledge_base_id, position, created_at, id"
        )
    ).all()
    sources_by_topic: dict[str, list[str]] = {}
    for link_id, topic_id in connection.execute(
        text("SELECT id, topic_id FROM topic_sources ORDER BY created_at, id")
    ):
        sources_by_topic.setdefault(topic_id, []).append(link_id)
    sections_by_parent: dict[tuple[str, str | None], list[str]] = {}
    for node_id, base_id, parent_id in nodes:
        sections_by_parent.setdefault((base_id, parent_id), []).append(node_id)
    sections_in: dict[str, int] = {}
    for (_base_id, parent_id), ids in sections_by_parent.items():
        if parent_id is not None:
            sections_in[parent_id] = len(ids)
        for index, node_id in enumerate(ids):
            connection.execute(
                text("UPDATE topic_nodes SET position = :position WHERE id = :id"),
                {"position": index, "id": node_id},
            )
    for topic_id, link_ids in sources_by_topic.items():
        for index, link_id in enumerate(link_ids, start=sections_in.get(topic_id, 0)):
            connection.execute(
                text("UPDATE topic_sources SET position = :position WHERE id = :id"),
                {"position": index, "id": link_id},
            )


ARTIFACT_CONVERSATION_TABLES = ("artifact_conversations", "artifact_messages")


def _create_artifact_conversations(connection: Connection, metadata: MetaData) -> None:
    """The Artifacts agent's conversations and their messages, kept on the backend. The
    versions they made stay where they were; their provenance already names the conversation."""

    for name in ARTIFACT_CONVERSATION_TABLES:
        if name in metadata.tables:
            metadata.tables[name].create(bind=connection, checkfirst=True)


def _add_recording_audio_duration(connection: Connection, metadata: MetaData) -> None:
    if inspect(connection).has_table("recording_sessions"):
        add_column_if_missing(connection, "recording_sessions", "audio_duration_ms", "INTEGER")


def _create_model_usage(connection: Connection, metadata: MetaData) -> None:
    if "model_usage" in metadata.tables:
        metadata.tables["model_usage"].create(bind=connection, checkfirst=True)


def _create_library_overviews(connection: Connection, metadata: MetaData) -> None:
    overview = metadata.tables.get("library_overviews")
    if overview is None:
        return
    overview.create(bind=connection, checkfirst=True)
    jobs = metadata.tables["processing_jobs"]
    if has_column(connection, jobs.name, "knowledge_base_id"):
        return

    # Move the child table first so staged originals can follow their jobs to the new queue.
    assets = metadata.tables["processing_assets"]
    legacy_assets = (
        _set_aside_as_legacy(connection, assets.name)
        if inspect(connection).has_table(assets.name) else None
    )
    legacy_jobs = _set_aside_as_legacy(connection, jobs.name)

    def copy_rows(table: Table, legacy_name: str) -> Table:
        table.create(bind=connection)
        legacy = Table(legacy_name, MetaData(), autoload_with=connection, resolve_fks=False)
        columns = [column.name for column in table.columns if column.name in legacy.c]
        connection.execute(
            table.insert().from_select(columns, select(*(legacy.c[name] for name in columns)))
        )
        return legacy

    # Keep the old job table until the staging table has been copied and dropped.
    legacy = copy_rows(jobs, legacy_jobs)
    if legacy_assets:
        copy_rows(assets, legacy_assets).drop(connection)
    else:
        assets.create(bind=connection)
    legacy.drop(connection)


def _add_output_trash(connection: Connection, _metadata: MetaData) -> None:
    for name in ("artifacts", "artifact_conversations"):
        if not inspect(connection).has_table(name):
            continue
        for field, definition in OUTPUT_TRASH_COLUMNS.items():
            add_column_if_missing(connection, name, field, definition)
            connection.exec_driver_sql(
                f"CREATE INDEX IF NOT EXISTS ix_{name}_{field} ON {name} ({field})"
            )


def _create_key_results(connection: Connection, metadata: MetaData) -> None:
    for name in ("key_results", "key_result_evidence", "key_result_jobs"):
        if name in metadata.tables:
            metadata.tables[name].create(bind=connection, checkfirst=True)


def _create_key_result_indexes(connection: Connection, metadata: MetaData) -> None:
    if "key_results" not in metadata.tables:
        return
    connection.exec_driver_sql(
        "CREATE VIRTUAL TABLE IF NOT EXISTS key_results_fts USING fts5(result_id UNINDEXED, tokens)"
    )
    connection.exec_driver_sql(
        "CREATE TRIGGER IF NOT EXISTS key_results_fts_delete AFTER DELETE ON key_results "
        "BEGIN DELETE FROM key_results_fts WHERE result_id = old.id; END"
    )
    # Earlier origin Undo could leave an old removal stamp on an already removed result.
    connection.exec_driver_sql(
        "UPDATE key_results SET updated_at = ? WHERE status = 'removed' AND NOT EXISTS ("
        "SELECT 1 FROM key_result_evidence AS evidence "
        "WHERE evidence.key_result_id = key_results.id "
        "AND evidence.origin_kind = key_results.created_origin_kind "
        "AND evidence.origin_id = key_results.created_origin_id)",
        (datetime.now(UTC).replace(tzinfo=None).isoformat(sep=" "),),
    )
    connection.exec_driver_sql("DELETE FROM key_results_fts")
    rows = connection.exec_driver_sql("SELECT id, text FROM key_results WHERE status = 'kept'")
    while batch := rows.fetchmany(100):
        connection.exec_driver_sql(
            "INSERT INTO key_results_fts(result_id, tokens) VALUES (?, ?)",
            [(result_id, " ".join(search_tokens(sentence))) for result_id, sentence in batch],
        )


# Keep applied entries immutable. New migrations are appended with the next
# consecutive integer; never edit or reorder an entry already shipped.
def _create_artifact_audio(connection: Connection, metadata: MetaData) -> None:
    if "artifact_audio" in metadata.tables:
        metadata.tables["artifact_audio"].create(bind=connection, checkfirst=True)


# Lineages and conversations can have identical client-provided IDs. Plans live
# under the conversation owner and use their own sub-ID and field.
HOME_LINEAGE = "lineage:"
HOME_CONVERSATION = "conv:"
_HOME_OWNERS = {
    "knowledge_bases": ("library", "id", ""),
    "sources": ("source", "id", ""),
    "notebook_notes": ("note", "id", ""),
    "knowledge_sessions": ("chat", "id", ""),
    "artifacts": ("output", "lineage_id", HOME_LINEAGE),
    "artifact_conversations": ("output", "id", HOME_CONVERSATION),
    "knowledge_units": ("saved_answer", "id", ""),
}
_HOME_WRITERS = _HOME_OWNERS | {
    "session_messages": ("chat", "session_id", ""),
    "artifact_messages": ("output", "conversation_id", HOME_CONVERSATION),
    "knowledge_unit_revisions": ("saved_answer", "unit_id", ""),
    "key_result_jobs": ("saved_answer", "origin_id", ""),
}
_HOME_EVENTS = {"insert": ("NEW",), "update": ("OLD", "NEW"), "delete": ("OLD",)}


def home_search_schema_complete(connection: Connection) -> bool:
    names = set(connection.exec_driver_sql(
        "SELECT name FROM sqlite_schema WHERE type IN ('table','trigger','index')"
    ).scalars())
    required = {
        "home_search_fts", "home_search_dirty", "home_search_rows", "idx_home_search_rows_owner",
    }
    required.update(
        f"home_search_{table}_{event}"
        for table in _HOME_WRITERS if table in names for event in _HOME_EVENTS
    )
    return required <= names


def home_search_purge_sql(predicate: str) -> tuple[str, str]:
    """Use the owner index to delete by FTS rowid, including from SQLite triggers."""
    return (
        "DELETE FROM home_search_fts WHERE rowid IN "
        f"(SELECT fts_rowid FROM home_search_rows WHERE {predicate})",
        f"DELETE FROM home_search_rows WHERE {predicate}",
    )


def _create_home_search_index(connection: Connection, metadata: MetaData) -> None:
    connection.exec_driver_sql(
        "CREATE VIRTUAL TABLE IF NOT EXISTS home_search_fts USING fts5("
        "kind UNINDEXED, entity_id UNINDEXED, sub_id UNINDEXED, field UNINDEXED, tokens)"
    )
    connection.exec_driver_sql(
        "CREATE TABLE IF NOT EXISTS home_search_dirty (kind TEXT NOT NULL, "
        "entity_id TEXT NOT NULL, PRIMARY KEY (kind, entity_id))"
    )
    connection.exec_driver_sql(
        "CREATE TABLE IF NOT EXISTS home_search_rows (fts_rowid INTEGER PRIMARY KEY, "
        "kind TEXT NOT NULL, entity_id TEXT NOT NULL, sub_id TEXT NOT NULL, field TEXT NOT NULL)"
    )
    connection.exec_driver_sql(
        "CREATE INDEX IF NOT EXISTS idx_home_search_rows_owner "
        "ON home_search_rows(kind, entity_id)"
    )
    # Reinstalling a partial schema must not leave stale or unmapped tokens. Only
    # derived rows are cleared. Queue IDs now and tokenize in bounded batches later.
    for table in ("home_search_fts", "home_search_rows", "home_search_dirty"):
        connection.exec_driver_sql(f"DELETE FROM {table}")
    tables = set(inspect(connection).get_table_names())
    for table, (kind, key, prefix) in _HOME_WRITERS.items():
        if table not in tables:
            continue
        if table in _HOME_OWNERS:
            connection.exec_driver_sql(
                f"INSERT OR IGNORE INTO home_search_dirty "
                f"SELECT '{kind}', '{prefix}' || {key} FROM {table}"
            )
        for event, refs in _HOME_EVENTS.items():
            statements = []
            for ref in refs:
                owner = f"'{prefix}' || {ref}.{key}"
                condition = (
                    f" AND {ref}.origin_kind = 'saved_answer'" if table == "key_result_jobs"
                    else ""
                )
                if event == "delete":
                    # Purge the entire owner now, even when a child deletion reveals
                    # an older version. The marker below rebuilds any remaining fields.
                    statements.extend(home_search_purge_sql(
                        f"kind='{kind}' AND entity_id=({owner}){condition}"
                    ))
                statements.append(
                    "INSERT OR IGNORE INTO home_search_dirty(kind, entity_id) "
                    f"SELECT '{kind}', {owner} WHERE 1{condition}"
                )
                if table == "artifacts":
                    # A sealed version can also change the visible plan and messages.
                    conversation = (
                        f"CASE WHEN json_valid({ref}.provenance_json) THEN "
                        f"json_extract({ref}.provenance_json, '$.conversation_id') END"
                    )
                    statements.append(
                        "INSERT OR IGNORE INTO home_search_dirty(kind, entity_id) "
                        f"SELECT 'output', '{HOME_CONVERSATION}' || {conversation} "
                        f"WHERE {conversation} IS NOT NULL"
                    )
            name = f"home_search_{table}_{event}"
            connection.exec_driver_sql(f"DROP TRIGGER IF EXISTS {name}")
            connection.exec_driver_sql(
                f"CREATE TRIGGER {name} AFTER {event} ON {table} "
                f"BEGIN {'; '.join(statements)}; END"
            )


def _actions_v2_tables(connection: Connection, metadata: MetaData) -> None:
    if inspect(connection).has_table("sources"):
        add_column_if_missing(connection, "sources", "origin_json", "TEXT")
    for name in (
        "tool_runs", "tool_approvals", "approved_package_locks",
        "authorized_folders", "registered_commands", "mcp_servers",
    ):
        table = metadata.tables.get(name)
        if table is not None:
            table.create(bind=connection, checkfirst=True)


def _tool_run_save_origin(connection: Connection, metadata: MetaData) -> None:
    """SQLite requires rebuilding the v36 table to widen its origin CHECK."""
    table = metadata.tables.get("tool_runs")
    if table is None or connection.dialect.name != "sqlite":
        return
    ddl = connection.exec_driver_sql(
        "SELECT sql FROM sqlite_schema WHERE type='table' AND name='tool_runs'"
    ).scalar_one_or_none()
    if not ddl or "'save'" in ddl:
        return
    legacy = _set_aside_as_legacy(connection, table.name)
    table.create(bind=connection)
    quote = connection.dialect.identifier_preparer.quote
    columns = ", ".join(quote(column.name) for column in table.columns)
    connection.exec_driver_sql(
        f"INSERT INTO tool_runs ({columns}) SELECT {columns} FROM {quote(legacy)}"
    )
    connection.exec_driver_sql(f"DROP TABLE {quote(legacy)}")


_FEED_TABLES = (
    "feed_groups", "feed_subscriptions", "feed_items", "feed_entries", "feed_item_keys",
)


def _ensure_feed_table(connection: Connection, table: Table) -> None:
    table.create(bind=connection, checkfirst=True)
    # The model includes indexes added after v38. An adopted table can still
    # lack their columns until a later migration runs.
    stored = {column["name"] for column in inspect(connection).get_columns(table.name)}
    for index in table.indexes:
        if stored.issuperset(index.columns.keys()):
            index.create(bind=connection, checkfirst=True)


def _create_knowledge_feeds(connection: Connection, metadata: MetaData) -> None:
    for name in _FEED_TABLES:
        table = metadata.tables.get(name)
        if table is not None:
            _ensure_feed_table(connection, table)

    snapshots = metadata.tables.get("web_snapshots")
    if snapshots is not None and inspect(connection).has_table(snapshots.name):
        for index in snapshots.indexes:
            if index.name in {"ix_web_snapshots_original_url", "ix_web_snapshots_final_url"}:
                index.create(bind=connection, checkfirst=True)

    if inspect(connection).has_table("source_papers"):
        # Match the expressions used for secondary identifiers in library_lookup.
        connection.exec_driver_sql(
            "CREATE INDEX IF NOT EXISTS ix_source_papers_doi_lower ON source_papers (lower(doi))"
        )
        connection.exec_driver_sql(
            "CREATE INDEX IF NOT EXISTS ix_source_papers_arxiv_lower "
            "ON source_papers (lower(arxiv_id))"
        )


def _upgrade_feeds_v2(connection: Connection, metadata: MetaData) -> None:
    """Widen the adapter CHECK and keep each entry linked to its original subscription."""
    if connection.dialect.name != "sqlite" or "feed_subscriptions" not in metadata.tables:
        return
    _ensure_feed_subscriptions(connection, metadata)
    _check_feed_references(connection, _FEED_TABLES)


def _feed_checks_match(connection: Connection, table: Table) -> bool:
    stored = {c["sqltext"] for c in inspect(connection).get_check_constraints(table.name)}
    expected = {
        str(check.sqltext) for check in table.constraints if isinstance(check, CheckConstraint)
    }
    return stored == expected


def _feed_group_checks_ok(connection: Connection, table: Table) -> tuple[bool, bool]:
    inspector = inspect(connection)
    columns = {col["name"]: col for col in inspector.get_columns(table.name)}
    expected_cols = set(table.columns.keys())
    cols_ok = (
        set(columns) == expected_cols
        and all(columns[col.name]["nullable"] == col.nullable for col in table.columns)
    )
    fks = inspector.get_foreign_keys(table.name)
    fk_ok = any(
        fk["constrained_columns"] == ["knowledge_base_id"]
        and fk["referred_table"] == "knowledge_bases"
        and fk["referred_columns"] == ["id"]
        and (fk.get("options", {}).get("ondelete") or "").upper() == "SET NULL"
        for fk in fks
    )
    unique_cols = {
        tuple(idx["column_names"])
        for idx in inspector.get_indexes(table.name)
        if idx.get("unique")
    }
    unique_cols.update(
        tuple(uc["column_names"]) for uc in inspector.get_unique_constraints(table.name)
    )
    # SQLite reflects inline column UNIQUE constraints as autoindexes; also check DDL fallback.
    has_unique_name_key = ("name_key",) in unique_cols
    return cols_ok and fk_ok, has_unique_name_key


def _parse_migration_datetime(raw: object) -> datetime | None:
    if raw is None:
        return None
    if isinstance(raw, datetime):
        return raw.replace(tzinfo=None) if raw.tzinfo is not None else raw
    if isinstance(raw, str):
        text_value = raw.strip()
        if not text_value:
            return None
        if text_value.endswith("Z"):
            text_value = text_value[:-1] + "+00:00"
        try:
            parsed = datetime.fromisoformat(text_value)
        except ValueError:
            return None
        return parsed.replace(tzinfo=None) if parsed.tzinfo is not None else parsed
    return None


def _ensure_feed_groups(connection: Connection, metadata: MetaData) -> None:
    if "feed_groups" not in metadata.tables:
        return
    table = metadata.tables["feed_groups"]
    inspector = inspect(connection)
    if not inspector.has_table(table.name):
        _ensure_feed_table(connection, table)
        return
    structure_ok, has_unique = _feed_group_checks_ok(connection, table)
    if structure_ok and has_unique:
        _ensure_feed_table(connection, table)
        return
    quote = connection.dialect.identifier_preparer.quote
    stored = {col["name"] for col in inspector.get_columns(table.name)}
    recoverable = {"id", "name"}.issubset(stored)
    rows_to_copy: list[dict[str, object]] = []
    seen_name_keys: dict[str, str] = {}
    if recoverable:
        selected = [col.name for col in table.columns if col.name in stored]
        select_sql = ", ".join(quote(name) for name in selected)
        for row in connection.exec_driver_sql(
            f"SELECT {select_sql} FROM {quote(table.name)}",
        ).mappings():
            gid = row.get("id")
            name = row.get("name")
            if not gid or not isinstance(name, str) or not name.strip():
                continue
            raw_key = row.get("name_key") if "name_key" in stored else None
            name_key = (
                raw_key.strip()
                if isinstance(raw_key, str) and raw_key.strip()
                else unicodedata.normalize("NFKC", name.strip()).casefold()
            )
            if name_key in seen_name_keys:
                raise MigrationError(
                    f"Duplicate normalized feed group name {name_key!r} "
                    f"for groups {seen_name_keys[name_key]!r} and {gid!r}"
                )
            seen_name_keys[name_key] = str(gid)
            rows_to_copy.append({
                "id": gid,
                "name": name.strip(),
                "name_key": name_key,
                "position": 0 if row.get("position") is None else row["position"],
                "knowledge_base_id": row.get("knowledge_base_id"),
                "focus": row.get("focus"),
                "created_at": _parse_migration_datetime(row.get("created_at")),
            })
    expected_ids = {str(row["id"]) for row in rows_to_copy}
    with _replace_feed_table(connection, table):
        if not rows_to_copy:
            return
        for row in rows_to_copy:
            if row["created_at"] is None:
                connection.execute(
                    table.insert().values(
                        id=row["id"], name=row["name"], name_key=row["name_key"],
                        position=row["position"],
                        knowledge_base_id=row["knowledge_base_id"],
                        focus=row["focus"],
                    )
                )
            else:
                connection.execute(table.insert().values(**row))
        copied_ids = {
            str(gid) for gid in connection.execute(select(table.c.id)).scalars().all()
        }
        if not expected_ids.issubset(copied_ids):
            missing = sorted(expected_ids - copied_ids)
            raise MigrationError(f"Failed to copy legacy feed groups: {missing}")


def _ensure_feed_subscriptions(connection: Connection, metadata: MetaData) -> None:
    table = metadata.tables["feed_subscriptions"]
    inspector = inspect(connection)
    if "feed_groups" in metadata.tables:
        _ensure_feed_groups(connection, metadata)
    if not set(_FEED_TABLES).issubset(inspector.get_table_names()):
        _create_knowledge_feeds(connection, metadata)
    columns = {column["name"]: column for column in inspector.get_columns(table.name)}
    fks = inspector.get_foreign_keys(table.name)
    has_group_fk = any(
        fk["constrained_columns"] == ["group_id"]
        and fk["referred_table"] == "feed_groups"
        and fk["referred_columns"] == ["id"]
        and (fk.get("options", {}).get("ondelete") or "").upper() == "SET NULL"
        for fk in fks
    )
    current = (
        _feed_checks_match(connection, table)
        and set(columns) == set(table.columns.keys())
        and all(columns[col.name]["nullable"] == col.nullable for col in table.columns)
        and has_group_fk
        and "reader_policy" in columns
        and columns["reader_policy"]["default"] == "'manual'"
        and connection.exec_driver_sql(
            "SELECT 1 FROM feed_subscriptions WHERE category IS NULL LIMIT 1"
        ).first() is None
    )
    if not current:
        _rebuild_feed_subscriptions(connection, table, set(columns))


def _check_feed_references(connection: Connection, names: Sequence[str]) -> None:
    """Validate the feed graph before committing a rebuild with SQLite cascades disabled."""
    inspector = inspect(connection)
    invalid = [
        name for name in names
        if inspector.has_table(name)
        and connection.exec_driver_sql(f"PRAGMA foreign_key_check({name})").first() is not None
    ]
    if invalid:
        raise MigrationError(f"Invalid foreign key references in {', '.join(invalid)}")


@contextmanager
def _replace_feed_table(connection: Connection, table: Table) -> Iterator[str]:
    """Create the replacement, keeping child FKs on its name until the copy is complete."""
    # A direct upgrade outside the runner must never cascade-delete the entries.
    if connection.exec_driver_sql("PRAGMA foreign_keys").scalar_one() or not (
        connection.exec_driver_sql("PRAGMA legacy_alter_table").scalar_one()
    ):
        raise MigrationError(f"Rebuilding {table.name} requires a parent table transaction")

    legacy = _set_aside_as_legacy(connection, table.name)
    table.create(bind=connection)
    quoted = connection.dialect.identifier_preparer.quote(legacy)
    yield quoted
    connection.exec_driver_sql(f"DROP TABLE {quoted}")


def _rebuild_feed_subscriptions(connection: Connection, table: Table, stored: set[str]) -> None:
    quote = connection.dialect.identifier_preparer.quote
    expressions = {col.name: quote(col.name) for col in table.columns if col.name in stored}
    # A partial upgrade may have allowed NULL or unknown categories.
    category = '"category"' if "category" in stored else "NULL"
    expressions["category"] = (
        f"CASE WHEN {category} IN ('articles', 'news', 'papers', 'trending', 'media', "
        f"'discussions', 'releases') THEN {category} "
        "WHEN adapter IN ('arxiv', 'pubmed') THEN 'papers' "
        "WHEN adapter = 'trending' THEN 'trending' "
        "WHEN adapter = 'web_watch' THEN 'news' ELSE 'articles' END"
    )
    for col_name, default_sql in (
        ("retry_after", "NULL"),
        ("group_id", "NULL"),
        ("retry_kind", "NULL"),
        ("edit_version", "0"),
        ("config_generation", "0"),
    ):
        if col_name in table.columns:
            expressions.setdefault(col_name, default_sql)
    if "reader_policy" in stored:
        expressions["reader_policy"] = (
            "CASE WHEN reader_policy = 'on_open' THEN 'on_open' ELSE 'manual' END"
        )
    columns = ", ".join(quote(name) for name in expressions)
    values = ", ".join(expressions.values())
    with _replace_feed_table(connection, table) as legacy:
        connection.exec_driver_sql(
            f"INSERT INTO feed_subscriptions ({columns}) SELECT {values} FROM {legacy}"
        )


def _add_feed_entry_absence_tracking(connection: Connection, metadata: MetaData) -> None:
    """Upgrade both variants of v39 without resetting any recorded absences."""
    if connection.dialect.name != "sqlite" or "feed_entries" not in metadata.tables:
        return
    add_column_if_missing(connection, "feed_entries", "absent_since", "DATETIME")
    # A final unstar after unsubscribe used to strand items. This transaction has
    # FK enforcement enabled, so deleting them also removes their aliases.
    connection.exec_driver_sql(
        "DELETE FROM feed_items WHERE bookmarked = 0 AND NOT EXISTS "
        "(SELECT 1 FROM feed_entries WHERE item_id = feed_items.id)"
    )


_FEED_DEPTH_CHECK = (
    "depth IN ('unknown', 'link', 'snippet', 'summary', 'abstract', 'body', 'record')"
)


def _ensure_feed_item_columns(connection: Connection, items: Table) -> None:
    add_column_if_missing(connection, items.name, "language", "VARCHAR(16)")
    stored = {col.name: col for col in connection.exec_driver_sql("PRAGMA table_info(feed_items)")}
    depth = stored.get("depth")
    # Short listings can legitimately lack a language after normalization.
    nullable_language = not stored["language"].notnull
    if depth is None and nullable_language:
        add_column_if_missing(
            connection, items.name, "depth",
            f"VARCHAR(16) NOT NULL DEFAULT 'unknown' CHECK ({_FEED_DEPTH_CHECK})",
        )
        return
    # table_info reports the default and nullability, but only the DDL contains CHECKs.
    ddl = connection.exec_driver_sql(
        "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'feed_items'"
    ).scalar_one()
    if (
        nullable_language and depth is not None and depth.notnull
        and depth.dflt_value == "'unknown'"
        and f"CHECK ({_FEED_DEPTH_CHECK})" in ddl
    ):
        # A workspace imported with CHECK enforcement suspended may still contain bad rows.
        connection.exec_driver_sql(
            f"UPDATE feed_items SET depth = 'unknown' WHERE NOT ({_FEED_DEPTH_CHECK})"
        )
        return

    quote = connection.dialect.identifier_preparer.quote
    fields = {col.name: quote(col.name) for col in items.columns if col.name in stored}
    if depth is not None:
        fields["depth"] = f"CASE WHEN {_FEED_DEPTH_CHECK} THEN depth ELSE 'unknown' END"
    columns = ", ".join(quote(name) for name in fields)
    with _replace_feed_table(connection, items) as legacy:
        connection.exec_driver_sql(
            f"INSERT INTO feed_items ({columns}) SELECT {', '.join(fields.values())} FROM {legacy}"
        )


def _legacy_feed_depth(adapter: str | None, blocks: list[dict], summary: str) -> str:
    """Use protocol semantics first, then visible evidence for syndicated listings."""
    if adapter == "web_watch":
        return "snippet"
    if adapter in ("arxiv", "pubmed", "europe_pmc", "openalex"):
        return "abstract"
    if adapter == "sec_edgar":
        return "record"
    if adapter in ("sitemap", "page_links"):
        return "link"
    # Two distinct blocks or a full passage provide more evidence than a short teaser.
    if len(blocks) >= 2 or sum(map(len, block_text(blocks))) >= 600:
        return "body"
    return "summary" if summary.strip() else "link"


def _stored_feed_blocks(extra_json: str) -> list[dict]:
    try:
        extra = json.loads(extra_json)
    except (TypeError, ValueError, RecursionError):
        return []
    blocks = extra.get("_blocks") if isinstance(extra, dict) else None
    if not isinstance(blocks, list):
        return []
    return [block for block in blocks if isinstance(block, dict)]


def _backfill_feed_items(connection: Connection, metadata: MetaData) -> None:
    items = metadata.tables["feed_items"]
    entries = metadata.tables["feed_entries"]
    subscriptions = metadata.tables["feed_subscriptions"]
    # Ingestion assigns the listing to its earliest surviving subscription.
    adapter = (
        select(subscriptions.c.adapter).select_from(entries.join(subscriptions))
        .where(entries.c.item_id == items.c.id)
        .order_by(entries.c.first_seen_at, entries.c.subscription_id)
        .limit(1).scalar_subquery()
    )
    # Page by immutable ID to bound memory for cached articles, including short
    # listings that still have NULL language after sampling.
    fields = items.c
    page = (
        select(
            fields.id, fields.title, fields.summary, fields.extra_json,
            fields.language, fields.depth, adapter,
        ).order_by(fields.id).limit(100)
    )
    query = page
    while rows := connection.execute(query).all():
        updates = []
        for item_id, title, summary, extra_json, language, depth, adapter_name in rows:
            normalized = normalize_language_code(language)
            inferred = depth
            if depth == "unknown" or normalized is None:
                blocks = _stored_feed_blocks(extra_json)
                normalized = normalized or item_language(title, summary, blocks)
                if depth == "unknown":
                    inferred = _legacy_feed_depth(adapter_name, blocks, summary)
            if (normalized, inferred) != (language, depth):
                updates.append((normalized, inferred, item_id))
        if updates:
            connection.exec_driver_sql(
                "UPDATE feed_items SET language = ?, depth = ? WHERE id = ?", updates,
            )
        query = page.where(fields.id > rows[-1].id)


def _ensure_feed_translations(connection: Connection, table: Table) -> None:
    """Verify the cache identity and its deletion boundary before trusting existing rows."""
    columns = connection.exec_driver_sql("PRAGMA table_info(feed_item_translations)").all()
    if not columns:
        _ensure_feed_table(connection, table)
        return
    stored = {column.name: column for column in columns}
    primary = [col.name for col in sorted(columns, key=lambda col: col.pk) if col.pk]
    references = connection.exec_driver_sql(
        "PRAGMA foreign_key_list(feed_item_translations)"
    ).mappings().all()
    current = (
        set(table.columns.keys()) == set(stored)
        and all(col.nullable == (not stored[col.name].notnull) for col in table.columns)
        and primary == table.primary_key.columns.keys()
        and len(references) == 1
        and references[0]["from"] == "item_id"
        and references[0]["table"] == "feed_items"
        and references[0]["to"] == "id"
        and references[0]["on_delete"] == "CASCADE"
        and _feed_checks_match(connection, table)
    )
    if current:
        _ensure_feed_table(connection, table)
        return

    # Never fabricate missing source identity, provenance or translated content.
    required = {
        column.name for column in table.columns
        if not column.nullable and column.server_default is None
    }
    with _replace_feed_table(connection, table) as legacy:
        if not required.issubset(stored):
            return
        quote = connection.dialect.identifier_preparer.quote
        fields = {col.name: quote(col.name) for col in table.columns if col.name in stored}
        if "truncated" in stored:
            fields["truncated"] = "COALESCE(truncated, 0)"
        columns = ", ".join(quote(name) for name in fields)
        # The replacement constraints filter invalid keys. On duplicate identities
        # keep the newest complete translation belonging to a live listing.
        connection.exec_driver_sql(
            f"INSERT OR IGNORE INTO feed_item_translations ({columns}) "
            f"SELECT {', '.join(fields.values())} FROM {legacy} "
            "WHERE item_id IN (SELECT id FROM feed_items) AND json_valid(body_json) "
            "ORDER BY created_at DESC"
        )


def _upgrade_feeds_pro(connection: Connection, metadata: MetaData) -> None:
    """Upgrade already-versioned workspaces and finish any partial feed schema."""
    if connection.dialect.name != "sqlite" or "feed_subscriptions" not in metadata.tables:
        return
    _ensure_feed_subscriptions(connection, metadata)
    items = metadata.tables["feed_items"]
    _ensure_feed_item_columns(connection, items)
    _backfill_feed_items(connection, metadata)
    _ensure_feed_table(connection, items)
    translations = metadata.tables["feed_item_translations"]
    _ensure_feed_translations(connection, translations)
    _check_feed_references(connection, (*_FEED_TABLES, translations.name))


def _m42_ask_v4_transcript(connection: Connection, metadata: MetaData) -> None:
    if (entries := metadata.tables.get("ask_transcript_entries")) is not None:
        entries.create(bind=connection, checkfirst=True)
        for index in entries.indexes:
            index.create(bind=connection, checkfirst=True)

    approvals = metadata.tables.get("tool_approvals")
    if approvals is None or connection.dialect.name != "sqlite":
        return
    # SQLite cannot widen the approval kind CHECK in place. Preserve pending
    # cards and their digests so existing decisions still bind to the same payload.
    ddl = connection.exec_driver_sql(
        "SELECT sql FROM sqlite_schema WHERE type='table' AND name='tool_approvals'"
    ).scalar_one_or_none()
    if not ddl or "'web_search'" in ddl:
        return
    legacy = _set_aside_as_legacy(connection, approvals.name)
    approvals.create(bind=connection)
    quote = connection.dialect.identifier_preparer.quote
    columns = ", ".join(quote(column.name) for column in approvals.columns)
    connection.exec_driver_sql(
        f"INSERT INTO tool_approvals ({columns}) SELECT {columns} FROM {quote(legacy)}"
    )
    connection.exec_driver_sql(f"DROP TABLE {quote(legacy)}")


def _create_source_text_snapshots(connection: Connection, metadata: MetaData) -> None:
    if (snapshots := metadata.tables.get("source_text_snapshots")) is not None:
        snapshots.create(bind=connection, checkfirst=True)
        for index in snapshots.indexes:
            index.create(bind=connection, checkfirst=True)


def _upgrade_feeds_v4(connection: Connection, metadata: MetaData) -> None:
    """Add feed groups, per-entry trending metadata, retry_kind, and edit revisions."""
    if connection.dialect.name != "sqlite" or "feed_subscriptions" not in metadata.tables:
        return
    _ensure_feed_groups(connection, metadata)
    _ensure_feed_subscriptions(connection, metadata)
    if inspect(connection).has_table("feed_entries"):
        add_column_if_missing(connection, "feed_entries", "trending_json", "TEXT")
    _check_feed_references(connection, (*_FEED_TABLES, "feed_item_translations"))


def _has_unique_column(inspector, table_name: str, col_name: str) -> bool:
    unique_cols = {
        tuple(idx["column_names"])
        for idx in inspector.get_indexes(table_name)
        if idx.get("unique")
    }
    unique_cols.update(
        tuple(uc["column_names"]) for uc in inspector.get_unique_constraints(table_name)
    )
    return (col_name,) in unique_cols


def _has_fk(inspector, table_name: str, col: str, ref_table: str, ondelete: str) -> bool:
    return any(
        fk["constrained_columns"] == [col]
        and fk["referred_table"] == ref_table
        and fk["referred_columns"] == ["id"]
        and (fk.get("options", {}).get("ondelete") or "").upper() == ondelete
        for fk in inspector.get_foreign_keys(table_name)
    )


def _table_columns_match(inspector, table: Table) -> bool:
    columns = {col["name"]: col for col in inspector.get_columns(table.name)}
    return (
        set(columns) == set(table.columns.keys())
        and all(columns[col.name]["nullable"] == col.nullable for col in table.columns)
    )


def _ensure_derived_feed_cache(
    connection: Connection, table: Table, *, unique_col: str,
    fks: Sequence[tuple[str, str, str]], check_constraints: bool = False,
) -> None:
    inspector = inspect(connection)
    if not inspector.has_table(table.name):
        _ensure_feed_table(connection, table)
        return
    pk_cols = inspector.get_pk_constraint(table.name).get("constrained_columns") or []
    valid = (
        _table_columns_match(inspector, table)
        and pk_cols == ["id"]
        and _has_unique_column(inspector, table.name, unique_col)
        and all(_has_fk(inspector, table.name, c, rt, od) for c, rt, od in fks)
        and (not check_constraints or _feed_checks_match(connection, table))
    )
    if valid:
        _ensure_feed_table(connection, table)
        return
    # Derived AI cache tables can be rebuilt cleanly from scratch.
    quote = connection.dialect.identifier_preparer.quote
    connection.exec_driver_sql(f"DROP TABLE {quote(table.name)}")
    _ensure_feed_table(connection, table)


def _create_feed_intelligence_caches(connection: Connection, metadata: MetaData) -> None:
    """Idempotently create or repair on-demand brief and signal score cache tables."""
    specs = (
        ("feed_briefs", "cache_key", (("group_id", "feed_groups", "CASCADE"),), False),
        (
            "feed_signal_scores", "score_key",
            (("group_id", "feed_groups", "CASCADE"), ("item_id", "feed_items", "CASCADE")),
            True,
        ),
    )
    for name, unique_col, fks, checks in specs:
        if (table := metadata.tables.get(name)) is not None:
            _ensure_derived_feed_cache(
                connection, table, unique_col=unique_col, fks=fks, check_constraints=checks,
            )
    if connection.dialect.name == "sqlite":
        _check_feed_references(connection, ("feed_briefs", "feed_signal_scores"))


def _create_feed_search_index(connection: Connection, _metadata: MetaData) -> None:
    from gunther.feed_search import backfill_feed_search, install_feed_search_schema

    if inspect(connection).has_table("feed_items"):
        install_feed_search_schema(connection)
        backfill_feed_search(connection)


MIGRATIONS: tuple[Migration, ...] = (
    Migration(1, "baseline_current_schema", _create_current_schema),
    Migration(2, "durable_recording_lifecycle", _create_recording_lifecycle_tables),
    Migration(3, "immutable_source_assets", _create_asset_store),
    Migration(4, "recording_recovery_checkpoints", _add_recording_recovery_checkpoints),
    Migration(5, "source_capture_identity", _separate_source_identity_from_body_hash),
    Migration(6, "capture_idempotency", _add_capture_idempotency),
    Migration(7, "workspace_device_identity", _create_workspace_device_identity),
    Migration(8, "web_snapshot_provenance", _create_web_snapshot_provenance),
    Migration(9, "web_capture_request_identity", _add_web_capture_request_identity),
    Migration(10, "immutable_artifact_history", _create_artifact_history),
    Migration(11, "structured_knowledge_and_durable_processing", _create_structured_knowledge),
    Migration(12, "repair_legacy_artifact_tables", _repair_legacy_artifact_tables),
    Migration(13, "reversible_trash", _add_trash),
    Migration(14, "vectors_in_sqlite_vec", _drop_json_vectors),
    Migration(15, "paper_structure", _create_paper_structure),
    Migration(16, "source_digests", _create_source_digests),
    Migration(17, "speech_clips", _create_speech_clips),
    Migration(18, "message_traces", _create_message_traces),
    Migration(19, "knowledge_saved_without_review", _save_knowledge_without_review),
    Migration(20, "agent_outputs", _create_agent_outputs),
    Migration(21, "session_briefs", _add_session_briefs),
    Migration(22, "canonical_documents", _add_canonical_documents),
    Migration(23, "recording_transcript_segments", _add_recording_transcript_segments),
    Migration(24, "transcript_upgrades", _create_transcript_upgrades),
    Migration(25, "library_contents", _add_library_contents),
    Migration(26, "drop_transcript_upgrades", _drop_transcript_upgrades),
    Migration(27, "artifact_conversations", _create_artifact_conversations),
    Migration(28, "recording_audio_duration", _add_recording_audio_duration),
    Migration(29, "model_usage", _create_model_usage),
    Migration(30, "library_overviews", _create_library_overviews),
    Migration(31, "output_trash", _add_output_trash),
    Migration(32, "key_results", _create_key_results),
    Migration(33, "key_result_indexes", _create_key_result_indexes),
    Migration(34, "artifact_audio", _create_artifact_audio),
    Migration(35, "home_search_index", _create_home_search_index),
    Migration(36, "actions_v2_tables", _actions_v2_tables),
    Migration(37, "tool_run_save_origin", _tool_run_save_origin),
    Migration(38, "knowledge_feeds", _create_knowledge_feeds),
    Migration(39, "feeds_v2_structured_and_bridge", _upgrade_feeds_v2, rebuilds_parent=True),
    Migration(40, "feed_entry_absence_tracking", _add_feed_entry_absence_tracking),
    Migration(41, "feeds_pro", _upgrade_feeds_pro, rebuilds_parent=True),
    Migration(42, "ask_v4_transcript", _m42_ask_v4_transcript),
    Migration(43, "source_text_snapshots", _create_source_text_snapshots),
    Migration(44, "feeds_v4_groups_trending_and_editing", _upgrade_feeds_v4, rebuilds_parent=True),
    Migration(45, "feeds_v4_intelligence_caches", _create_feed_intelligence_caches),
    Migration(46, "feeds_v4_intelligence_context_hashes", _create_feed_intelligence_caches),
    Migration(47, "feed_search_index", _create_feed_search_index),
)

LATEST_SCHEMA_VERSION = MIGRATIONS[-1].version


def has_column(connection: Connection, table_name: str, column_name: str) -> bool:
    """Return whether a column exists, for safe/idempotent upgrade functions."""

    inspector = inspect(connection)
    if not inspector.has_table(table_name):
        return False
    return any(column["name"] == column_name for column in inspector.get_columns(table_name))


def add_column_if_missing(
    connection: Connection,
    table_name: str,
    column_name: str,
    column_definition: str,
) -> bool:
    """Add one SQLite-compatible column if absent and report whether it changed.

    ``column_definition`` contains only the SQL following the column name, for
    example ``"TEXT NOT NULL DEFAULT ''"``. Inputs are migration constants, not
    user data. Table and column identifiers are quoted by SQLAlchemy's dialect.
    """

    inspector = inspect(connection)
    if not inspector.has_table(table_name):
        raise MigrationError(f"Cannot add {table_name}.{column_name}: table does not exist")
    if has_column(connection, table_name, column_name):
        return False

    preparer = connection.dialect.identifier_preparer
    quoted_table = preparer.quote(table_name)
    quoted_column = preparer.quote(column_name)
    connection.exec_driver_sql(
        f"ALTER TABLE {quoted_table} ADD COLUMN {quoted_column} {column_definition}"
    )
    return True


def _validate_plan(migrations: Sequence[Migration]) -> tuple[Migration, ...]:
    plan = tuple(migrations)
    versions = [migration.version for migration in plan]
    expected = list(range(1, len(plan) + 1))
    if versions != expected:
        raise MigrationError(
            "Migration versions must be unique, ordered, and consecutive from 1; "
            f"received {versions}"
        )
    if any(not migration.name.strip() for migration in plan):
        raise MigrationError("Migration names must not be empty")
    if len({migration.name for migration in plan}) != len(plan):
        raise MigrationError("Migration names must be unique")
    return plan


def _ensure_migration_table(engine: Engine) -> None:
    with connection_transaction(engine, sqlite_immediate=True) as connection:
        connection.exec_driver_sql(
            f"""
            CREATE TABLE IF NOT EXISTS {MIGRATION_TABLE} (
                version INTEGER PRIMARY KEY,
                name TEXT NOT NULL,
                applied_at TEXT NOT NULL
            )
            """
        )


def get_migration_history(engine: Engine) -> tuple[MigrationRecord, ...]:
    """Read committed migration history; an untouched database has no history."""

    if not inspect(engine).has_table(MIGRATION_TABLE):
        return ()
    with engine.connect() as connection:
        rows = connection.execute(
            text(
                f"SELECT version, name, applied_at FROM {MIGRATION_TABLE} "
                "ORDER BY version"
            )
        ).mappings()
        return tuple(
            MigrationRecord(
                version=int(row["version"]),
                name=str(row["name"]),
                applied_at=str(row["applied_at"]),
            )
            for row in rows
        )


def get_schema_version(engine: Engine) -> int:
    """Return the latest successfully committed version, or zero if unversioned."""

    history = get_migration_history(engine)
    return history[-1].version if history else 0


def _validate_history(history: Sequence[MigrationRecord], plan: Sequence[Migration]) -> None:
    if [record.version for record in history] != list(range(1, len(history) + 1)):
        raise MigrationError("Migration history contains a version gap")
    if len(history) > len(plan):
        raise MigrationError(
            f"Database schema version {history[-1].version} is newer than this application"
        )
    for record, migration in zip(history, plan[: len(history)], strict=True):
        if record.name != migration.name:
            raise MigrationError(
                f"Migration {record.version} name mismatch: database has "
                f"{record.name!r}, application expects {migration.name!r}"
            )


def _restore_rebuild_connection(connection: Connection, pragmas: dict[str, int]) -> None:
    """Return only a clean SQLite connection to the pool."""
    if connection.invalidated:
        return
    try:
        # After a failed commit SQLAlchemy can detach its transaction while SQLite
        # still has pending writes. SQLite ignores foreign_keys until those end.
        dbapi_conn = connection.connection.driver_connection
        connection.rollback()
        if dbapi_conn.in_transaction:
            dbapi_conn.rollback()
        if dbapi_conn.in_transaction:
            raise MigrationError("SQLite did not roll back the table rebuild")
        for name, value in pragmas.items():
            connection.exec_driver_sql(f"PRAGMA {name} = {value}")
            if connection.exec_driver_sql(f"PRAGMA {name}").scalar_one() != value:
                raise MigrationError(f"SQLite did not restore PRAGMA {name}")
    except BaseException:
        connection.invalidate()
        raise


@contextmanager
def _migration_transaction(engine: Engine, migration: Migration) -> Iterator[Connection]:
    if not migration.rebuilds_parent or engine.dialect.name != "sqlite":
        with connection_transaction(engine, sqlite_immediate=True) as connection:
            yield connection
        return

    # SQLite ignores foreign_keys changes inside a transaction. Both settings must
    # surround BEGIN IMMEDIATE so RENAME leaves child references on the original name.
    with engine.connect() as connection:
        pragmas = {
            name: connection.exec_driver_sql(f"PRAGMA {name}").scalar_one()
            for name in ("foreign_keys", "legacy_alter_table")
        }
        try:
            connection.exec_driver_sql("PRAGMA foreign_keys = OFF")
            connection.exec_driver_sql("PRAGMA legacy_alter_table = ON")
            connection.exec_driver_sql("BEGIN IMMEDIATE")
            yield connection
            connection.commit()
        finally:
            _restore_rebuild_connection(connection, pragmas)


def _apply_migration(engine: Engine, metadata: MetaData, migration: Migration) -> None:
    try:
        with _migration_transaction(engine, migration) as connection:
            existing = connection.execute(
                text(f"SELECT name FROM {MIGRATION_TABLE} WHERE version = :version"),
                {"version": migration.version},
            ).scalar_one_or_none()
            if existing is not None:
                if existing != migration.name:
                    raise MigrationError(
                        f"Migration {migration.version} is already recorded as {existing!r}"
                    )
                return

            current = connection.execute(
                text(f"SELECT COALESCE(MAX(version), 0) FROM {MIGRATION_TABLE}")
            ).scalar_one()
            if int(current) != migration.version - 1:
                raise MigrationError(
                    f"Cannot apply migration {migration.version} after schema version {current}"
                )

            migration.upgrade(connection, metadata)
            connection.execute(
                text(
                    f"INSERT INTO {MIGRATION_TABLE} (version, name, applied_at) "
                    "VALUES (:version, :name, :applied_at)"
                ),
                {
                    "version": migration.version,
                    "name": migration.name,
                    "applied_at": datetime.now(UTC).isoformat(),
                },
            )
    except MigrationError:
        raise
    except Exception as error:
        raise MigrationExecutionError(migration) from error


def run_migrations(
    engine: Engine,
    metadata: MetaData,
    migrations: Sequence[Migration] | None = None,
) -> tuple[MigrationRecord, ...]:
    """Bring a database to the latest planned version and return its history."""

    plan = _validate_plan(MIGRATIONS if migrations is None else migrations)
    _ensure_migration_table(engine)
    _validate_history(get_migration_history(engine), plan)
    for migration in plan:
        _apply_migration(engine, metadata, migration)
    history = get_migration_history(engine)
    _validate_history(history, plan)
    return history
