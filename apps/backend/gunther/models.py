from __future__ import annotations

from datetime import UTC, datetime

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    Float,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    case,
    func,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from gunther.database import Base


def utc_now() -> datetime:
    return datetime.now(UTC).replace(tzinfo=None)


class ModelUsage(Base):
    __tablename__ = "model_usage"

    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    at: Mapped[datetime] = mapped_column(default=utc_now, index=True)
    provider_id: Mapped[str] = mapped_column(String(160))
    model_id: Mapped[str] = mapped_column(String(240))
    job: Mapped[str] = mapped_column(String(40))
    detail: Mapped[str | None] = mapped_column(String(160))
    ref: Mapped[str | None] = mapped_column(String(160))
    input: Mapped[int | None] = mapped_column(Integer)
    cached: Mapped[int | None] = mapped_column(Integer)
    output: Mapped[int | None] = mapped_column(Integer)
    reasoning: Mapped[int | None] = mapped_column(Integer)
    status: Mapped[str] = mapped_column(String(20))
    ms: Mapped[int] = mapped_column(Integer)


class WorkspaceIdentity(Base):
    """The durable identity of this one local Gunther workspace."""

    __tablename__ = "workspace_identity"
    __table_args__ = (CheckConstraint("singleton_key = 'primary'"),)

    singleton_key: Mapped[str] = mapped_column(String(16), primary_key=True)
    workspace_id: Mapped[str] = mapped_column(String(40), unique=True, index=True)
    display_name: Mapped[str] = mapped_column(String(160), default="My Gunther Workspace")
    created_at: Mapped[datetime] = mapped_column(default=utc_now)


class PairedDevice(Base):
    """A revocable device credential; plaintext tokens are never persisted."""

    __tablename__ = "paired_devices"

    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    workspace_id: Mapped[str] = mapped_column(
        ForeignKey("workspace_identity.workspace_id", ondelete="CASCADE"), index=True
    )
    name: Mapped[str] = mapped_column(String(120))
    platform: Mapped[str] = mapped_column(String(40))
    token_hash: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    scopes_json: Mapped[str] = mapped_column(Text, default="[]")
    created_at: Mapped[datetime] = mapped_column(default=utc_now)
    last_used_at: Mapped[datetime | None] = mapped_column(nullable=True, index=True)
    revoked_at: Mapped[datetime | None] = mapped_column(nullable=True, index=True)


class DevicePairingSession(Base):
    """A short-lived, one-use pairing secret stored only as a digest."""

    __tablename__ = "device_pairing_sessions"

    id: Mapped[str] = mapped_column(String(40), primary_key=True)
    workspace_id: Mapped[str] = mapped_column(
        ForeignKey("workspace_identity.workspace_id", ondelete="CASCADE"), index=True
    )
    code_hash: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    scopes_json: Mapped[str] = mapped_column(Text, default="[]")
    created_at: Mapped[datetime] = mapped_column(default=utc_now)
    expires_at: Mapped[datetime] = mapped_column(index=True)
    used_at: Mapped[datetime | None] = mapped_column(nullable=True, index=True)


class KnowledgeBaseRecord(Base):
    __tablename__ = "knowledge_bases"

    id: Mapped[str] = mapped_column(String(160), primary_key=True)
    title: Mapped[str] = mapped_column(String(160))
    eyebrow: Mapped[str] = mapped_column(String(80), default="Personal knowledge")
    subtitle: Mapped[str] = mapped_column(String(240), default="A field worth shaping")
    question: Mapped[str] = mapped_column(Text)
    description: Mapped[str] = mapped_column(Text)
    color: Mapped[str] = mapped_column(String(24), default="green")
    status: Mapped[str] = mapped_column(String(24), default="Outline")
    created_at: Mapped[datetime] = mapped_column(default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(default=utc_now, index=True)
    # Set while in Trash. Everything one "Move to Trash" put there shares a batch,
    # so Restore brings it all back as it was.
    trashed_at: Mapped[datetime | None] = mapped_column(nullable=True, index=True)
    trash_batch_id: Mapped[str | None] = mapped_column(String(40), nullable=True, index=True)


class LibraryOverview(Base):
    """The most recent Analysis result for a library's live sources."""

    __tablename__ = "library_overviews"

    knowledge_base_id: Mapped[str] = mapped_column(
        ForeignKey("knowledge_bases.id", ondelete="CASCADE"), primary_key=True
    )
    summary: Mapped[str] = mapped_column(Text, default="")
    suggested_questions_json: Mapped[str] = mapped_column(Text, default="[]")
    source_fingerprint: Mapped[str] = mapped_column(String(64))
    method: Mapped[str | None] = mapped_column(String(240), nullable=True)
    error: Mapped[str | None] = mapped_column(Text, nullable=True)
    updated_at: Mapped[datetime] = mapped_column(default=utc_now)


class Asset(Base):
    """An immutable original file stored by content hash on the local device."""

    __tablename__ = "assets"

    id: Mapped[str] = mapped_column(String(40), primary_key=True)
    content_hash: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    original_name: Mapped[str] = mapped_column(String(255))
    media_type: Mapped[str] = mapped_column(String(160))
    size_bytes: Mapped[int] = mapped_column(Integer)
    relative_path: Mapped[str] = mapped_column(String(640), unique=True)
    created_at: Mapped[datetime] = mapped_column(default=utc_now)


class Source(Base):
    __tablename__ = "sources"

    id: Mapped[str] = mapped_column(String, primary_key=True)
    title: Mapped[str] = mapped_column(String(160))
    kind: Mapped[str] = mapped_column(String(32))
    content: Mapped[str] = mapped_column(Text)
    content_hash: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    asset_id: Mapped[str | None] = mapped_column(
        ForeignKey("assets.id", ondelete="SET NULL"), nullable=True, index=True
    )
    origin_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(default=utc_now)
    # Set while in Trash. Everything one "Move to Trash" put there shares a batch,
    # so Restore brings it all back as it was.
    trashed_at: Mapped[datetime | None] = mapped_column(nullable=True, index=True)
    trash_batch_id: Mapped[str | None] = mapped_column(String(40), nullable=True, index=True)

    @classmethod
    def origin_field(cls, name: str):
        """Query lineage safely even when an older row contains invalid JSON."""
        origin = case((func.json_valid(cls.origin_json), cls.origin_json), else_="{}")
        return func.json_extract(origin, f"$.{name}")

    fragments: Mapped[list[Fragment]] = relationship(back_populates="source", cascade="all, delete")
    assertions: Mapped[list[Assertion]] = relationship(back_populates="source")
    web_snapshot: Mapped[WebSnapshot | None] = relationship(
        back_populates="source",
        cascade="all, delete-orphan",
        uselist=False,
    )


class SourceTextSnapshot(Base):
    """The exact text and provenance replaced by a single library edit."""

    __tablename__ = "source_text_snapshots"
    __table_args__ = (Index("ix_source_text_snapshots_source_created", "source_id", "created_at"),)

    id: Mapped[str] = mapped_column(String, primary_key=True)
    source_id: Mapped[str] = mapped_column(ForeignKey("sources.id", ondelete="CASCADE"))
    revision_id: Mapped[str | None] = mapped_column(ForeignKey("revisions.id", ondelete="SET NULL"))
    previous_title: Mapped[str] = mapped_column(String(160))
    previous_content: Mapped[str] = mapped_column(Text)
    previous_content_hash: Mapped[str] = mapped_column(String(64))
    previous_head_revision_id: Mapped[str | None] = mapped_column(
        ForeignKey("source_revisions.id", ondelete="SET NULL")
    )
    new_head_revision_id: Mapped[str | None] = mapped_column(
        ForeignKey("source_revisions.id", ondelete="SET NULL")
    )
    created_at: Mapped[datetime] = mapped_column(default=utc_now)


class WebSnapshot(Base):
    """Immutable provenance for a web response captured as a Source and Asset."""

    __tablename__ = "web_snapshots"

    id: Mapped[str] = mapped_column(String(40), primary_key=True)
    source_id: Mapped[str] = mapped_column(
        ForeignKey("sources.id", ondelete="CASCADE"), unique=True, index=True
    )
    asset_id: Mapped[str] = mapped_column(
        ForeignKey("assets.id", ondelete="RESTRICT"), index=True
    )
    client_capture_id: Mapped[str | None] = mapped_column(
        String(128), nullable=True, unique=True, index=True
    )
    request_fingerprint: Mapped[str | None] = mapped_column(
        String(64), nullable=True
    )
    original_url: Mapped[str] = mapped_column(Text, index=True)
    final_url: Mapped[str] = mapped_column(Text, index=True)
    captured_at: Mapped[datetime] = mapped_column(index=True)
    status: Mapped[int] = mapped_column(Integer)
    content_type: Mapped[str] = mapped_column(String(160))
    content_hash: Mapped[str] = mapped_column(String(64), index=True)
    created_at: Mapped[datetime] = mapped_column(default=utc_now)

    source: Mapped[Source] = relationship(back_populates="web_snapshot")


class FeedGroup(Base):
    """User-defined folder for grouping feed subscriptions."""

    __tablename__ = "feed_groups"

    id: Mapped[str] = mapped_column(String(40), primary_key=True)
    name: Mapped[str] = mapped_column(Text)
    name_key: Mapped[str] = mapped_column(Text, unique=True)
    position: Mapped[int] = mapped_column(default=0)
    knowledge_base_id: Mapped[str | None] = mapped_column(
        ForeignKey("knowledge_bases.id", ondelete="SET NULL"), nullable=True
    )
    focus: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(default=utc_now)


class FeedBrief(Base):
    """Cached on-demand group or All Sources brief."""

    __tablename__ = "feed_briefs"

    id: Mapped[str] = mapped_column(String(40), primary_key=True)
    cache_key: Mapped[str] = mapped_column(String(64), unique=True)
    group_id: Mapped[str | None] = mapped_column(
        ForeignKey("feed_groups.id", ondelete="CASCADE"), nullable=True, index=True,
    )
    scope_key: Mapped[str] = mapped_column(String(40), index=True)
    context_hash: Mapped[str] = mapped_column(String(64), default="", server_default="", index=True)
    language: Mapped[str] = mapped_column(String(16))
    model_label: Mapped[str] = mapped_column(Text)
    payload_json: Mapped[str] = mapped_column(Text)
    generated_at: Mapped[datetime] = mapped_column(default=utc_now, index=True)


class FeedSignalScore(Base):
    """Cached per-group signal score for a feed item relative to group focus."""

    __tablename__ = "feed_signal_scores"
    __table_args__ = (CheckConstraint("signal IN ('high', 'normal', 'low')"),)

    id: Mapped[str] = mapped_column(String(40), primary_key=True)
    group_id: Mapped[str] = mapped_column(
        ForeignKey("feed_groups.id", ondelete="CASCADE"), index=True,
    )
    item_id: Mapped[str] = mapped_column(
        ForeignKey("feed_items.id", ondelete="CASCADE"), index=True,
    )
    score_key: Mapped[str] = mapped_column(String(64), unique=True)
    context_hash: Mapped[str] = mapped_column(String(64), default="", server_default="", index=True)
    language: Mapped[str] = mapped_column(String(16), default="", server_default="")
    signal: Mapped[str] = mapped_column(String(16))
    reason: Mapped[str] = mapped_column(Text, default="")
    model_label: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(default=utc_now, index=True)


class FeedSubscription(Base):
    __tablename__ = "feed_subscriptions"
    __table_args__ = (
        CheckConstraint(
            "adapter IN ('rss_atom', 'page_links', 'sitemap', 'rsshub', "
            "'arxiv', 'pubmed', 'web_watch', 'europe_pmc', 'openalex', 'sec_edgar', "
            "'google_news', 'trending')"
        ),
        CheckConstraint("reader_policy IN ('manual', 'on_open')"),
        CheckConstraint(
            "category IN ('articles', 'news', 'papers', 'trending', "
            "'media', 'discussions', 'releases')"
        ),
        CheckConstraint("retry_kind IS NULL OR retry_kind IN ('publisher', 'automatic')"),
        CheckConstraint("last_status IN ('idle', 'ok', 'error')"),
    )

    id: Mapped[str] = mapped_column(String(40), primary_key=True)
    adapter: Mapped[str] = mapped_column(String(24))
    category: Mapped[str] = mapped_column(String(24), default="articles")
    catalog_id: Mapped[str | None] = mapped_column(String(120), nullable=True)
    domain: Mapped[str | None] = mapped_column(String(32), nullable=True)
    group_id: Mapped[str | None] = mapped_column(
        ForeignKey("feed_groups.id", ondelete="SET NULL"), nullable=True, index=True,
    )
    reader_policy: Mapped[str] = mapped_column(
        String(16), default="manual", server_default="manual",
    )
    title: Mapped[str] = mapped_column(Text)
    config_json: Mapped[str] = mapped_column(Text)
    config_fingerprint: Mapped[str] = mapped_column(String(64), unique=True)
    site_url: Mapped[str | None] = mapped_column(Text)
    final_url: Mapped[str | None] = mapped_column(Text)
    knowledge_base_id: Mapped[str | None] = mapped_column(
        ForeignKey("knowledge_bases.id", ondelete="SET NULL")
    )
    refresh_interval_minutes: Mapped[int] = mapped_column(default=240)
    etag: Mapped[str | None] = mapped_column(Text)
    last_modified: Mapped[str | None] = mapped_column(Text)
    last_fetched_at: Mapped[datetime | None]
    retry_after: Mapped[datetime | None] = mapped_column(nullable=True)
    retry_kind: Mapped[str | None] = mapped_column(String(16), nullable=True)
    edit_version: Mapped[int] = mapped_column(default=0, server_default="0")
    config_generation: Mapped[int] = mapped_column(default=0, server_default="0")
    last_status: Mapped[str] = mapped_column(String(16), default="idle")
    last_error: Mapped[str | None] = mapped_column(Text)
    skipped_entries_count: Mapped[int] = mapped_column(default=0)
    enabled: Mapped[bool] = mapped_column(default=True)
    position: Mapped[int] = mapped_column(default=0)
    created_at: Mapped[datetime] = mapped_column(default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(default=utc_now, onupdate=utc_now)


class FeedItem(Base):
    """One listing and its triage state, shared across all feeds that reported it."""

    __tablename__ = "feed_items"

    id: Mapped[str] = mapped_column(String(40), primary_key=True)
    url: Mapped[str] = mapped_column(Text)
    canonical_url: Mapped[str] = mapped_column(Text)
    pdf_url: Mapped[str | None] = mapped_column(Text)
    title: Mapped[str] = mapped_column(Text)
    summary: Mapped[str] = mapped_column(Text, default="")
    language: Mapped[str | None] = mapped_column(String(16), nullable=True)
    depth: Mapped[str] = mapped_column(String(16), default="unknown", server_default="unknown")
    authors_json: Mapped[str] = mapped_column(Text, default="[]")
    venue: Mapped[str | None] = mapped_column(Text)
    identifiers_json: Mapped[str] = mapped_column(Text, default="[]")
    published_at: Mapped[datetime | None]
    published_text: Mapped[str | None] = mapped_column(Text)
    first_seen_at: Mapped[datetime] = mapped_column(default=utc_now)
    last_seen_at: Mapped[datetime] = mapped_column(default=utc_now)
    state: Mapped[str] = mapped_column(String(16), default="unread")
    bookmarked: Mapped[bool] = mapped_column(default=False)
    extra_json: Mapped[str] = mapped_column(Text, default="{}")
    version_digest: Mapped[str] = mapped_column(String(64))

    __table_args__ = (
        CheckConstraint("state IN ('unread', 'read', 'dismissed')"),
        CheckConstraint(
            "depth IN ('unknown', 'link', 'snippet', 'summary', 'abstract', 'body', 'record')"
        ),
        Index("ix_feed_items_stream", "state", first_seen_at.desc()),
        Index("ix_feed_items_bookmarked", "bookmarked", first_seen_at.desc()),
        Index("ix_feed_items_language_stream", "language", "state", first_seen_at.desc()),
    )


class FeedItemTranslation(Base):
    """A translation of one source version, independent of the original listing."""

    __tablename__ = "feed_item_translations"
    __table_args__ = (
        CheckConstraint("scope IN ('card', 'article')"),
        CheckConstraint("target_language IN ('zh', 'en')"),
        Index("ix_feed_item_translations_lookup", "item_id", "scope", "target_language"),
    )

    item_id: Mapped[str] = mapped_column(
        ForeignKey("feed_items.id", ondelete="CASCADE"), primary_key=True
    )
    source_digest: Mapped[str] = mapped_column(String(64), primary_key=True)
    scope: Mapped[str] = mapped_column(String(16), primary_key=True)
    target_language: Mapped[str] = mapped_column(String(8), primary_key=True)
    source_language: Mapped[str | None] = mapped_column(String(8), nullable=True)
    body_json: Mapped[str] = mapped_column(Text)
    model: Mapped[str] = mapped_column(String(120))
    truncated: Mapped[bool] = mapped_column(Boolean, default=False, server_default=text("0"))
    created_at: Mapped[datetime] = mapped_column(default=utc_now)


class FeedEntry(Base):
    __tablename__ = "feed_entries"

    subscription_id: Mapped[str] = mapped_column(
        ForeignKey("feed_subscriptions.id", ondelete="CASCADE"), primary_key=True
    )
    guid: Mapped[str] = mapped_column(Text, primary_key=True)
    item_id: Mapped[str] = mapped_column(
        ForeignKey("feed_items.id", ondelete="CASCADE"), index=True
    )
    first_seen_at: Mapped[datetime] = mapped_column(default=utc_now)
    absent_since: Mapped[datetime | None] = mapped_column(nullable=True)
    trending_json: Mapped[str | None] = mapped_column(Text, nullable=True)


class FeedItemKey(Base):
    __tablename__ = "feed_item_keys"

    key: Mapped[str] = mapped_column(Text, primary_key=True)
    item_id: Mapped[str] = mapped_column(
        ForeignKey("feed_items.id", ondelete="CASCADE"), index=True
    )


class RecordingSession(Base):
    """A durable recording upload that can be resumed after an application restart."""

    __tablename__ = "recording_sessions"

    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    title: Mapped[str] = mapped_column(String(160))
    status: Mapped[str] = mapped_column(String(24), default="capturing", index=True)
    content_type: Mapped[str] = mapped_column(String(120), default="audio/webm")
    file_name: Mapped[str] = mapped_column(String(255), unique=True)
    byte_size: Mapped[int] = mapped_column(Integer, default=0)
    next_sequence: Mapped[int] = mapped_column(Integer, default=0)
    transcript: Mapped[str] = mapped_column(Text, default="")
    duration_seconds: Mapped[int] = mapped_column(Integer, default=0)
    # The original timer estimate stays above; this is measured from the saved audio.
    audio_duration_ms: Mapped[int | None] = mapped_column(Integer, nullable=True)
    moments_json: Mapped[str] = mapped_column(Text, default="[]")
    transcript_segments_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    recording_context: Mapped[str] = mapped_column(String(24), default="lecture")
    knowledge_base_id: Mapped[str | None] = mapped_column(
        String(160), nullable=True, index=True
    )
    checkpoint_revision: Mapped[int] = mapped_column(Integer, default=0)
    checkpoint_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)
    checkpointed_at: Mapped[datetime | None] = mapped_column(nullable=True)
    created_at: Mapped[datetime] = mapped_column(default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(default=utc_now, index=True)
    completed_at: Mapped[datetime | None] = mapped_column(nullable=True)

    @property
    def effective_duration_seconds(self) -> int:
        if self.audio_duration_ms is not None:
            return self.audio_duration_ms // 1_000
        return self.duration_seconds

    chunks: Mapped[list[RecordingChunk]] = relationship(
        back_populates="recording",
        cascade="all, delete-orphan",
        order_by="RecordingChunk.sequence",
    )


class RecordingChunk(Base):
    """The committed checksum for one append operation.

    Keeping this ledger in SQLite makes a retry distinguishable from a new chunk,
    including after the desktop process has restarted.
    """

    __tablename__ = "recording_chunks"
    __table_args__ = (UniqueConstraint("recording_id", "sequence"),)

    id: Mapped[str] = mapped_column(String, primary_key=True)
    recording_id: Mapped[str] = mapped_column(
        ForeignKey("recording_sessions.id", ondelete="CASCADE"), index=True
    )
    sequence: Mapped[int] = mapped_column(Integer)
    checksum: Mapped[str] = mapped_column(String(64))
    size_bytes: Mapped[int] = mapped_column(Integer)
    created_at: Mapped[datetime] = mapped_column(default=utc_now)

    recording: Mapped[RecordingSession] = relationship(back_populates="chunks")


class NotebookNote(Base):
    """A low-friction thought that has not necessarily become structured knowledge yet."""

    __tablename__ = "notebook_notes"

    id: Mapped[str] = mapped_column(String, primary_key=True)
    title: Mapped[str] = mapped_column(String(160), default="Untitled note")
    content: Mapped[str] = mapped_column(Text, default="")
    status: Mapped[str] = mapped_column(String(24), default="inbox", index=True)
    pinned: Mapped[bool] = mapped_column(Boolean, default=False, index=True)
    client_capture_id: Mapped[str | None] = mapped_column(
        String(128), nullable=True, unique=True, index=True
    )
    knowledge_base_id: Mapped[str | None] = mapped_column(String(160), nullable=True, index=True)
    promoted_source_id: Mapped[str | None] = mapped_column(
        ForeignKey("sources.id", ondelete="SET NULL"), nullable=True, index=True
    )
    created_at: Mapped[datetime] = mapped_column(default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(default=utc_now, index=True)
    # Set while in Trash. Everything one "Move to Trash" put there shares a batch,
    # so Restore brings it all back as it was.
    trashed_at: Mapped[datetime | None] = mapped_column(nullable=True, index=True)
    trash_batch_id: Mapped[str | None] = mapped_column(String(40), nullable=True, index=True)


class KnowledgeBaseSource(Base):
    __tablename__ = "knowledge_base_sources"
    __table_args__ = (UniqueConstraint("knowledge_base_id", "source_id"),)

    id: Mapped[str] = mapped_column(String, primary_key=True)
    knowledge_base_id: Mapped[str] = mapped_column(String(160), index=True)
    source_id: Mapped[str] = mapped_column(ForeignKey("sources.id", ondelete="CASCADE"), index=True)
    created_at: Mapped[datetime] = mapped_column(default=utc_now)


class Fragment(Base):
    __tablename__ = "fragments"

    id: Mapped[str] = mapped_column(String, primary_key=True)
    source_id: Mapped[str] = mapped_column(ForeignKey("sources.id", ondelete="CASCADE"), index=True)
    locator: Mapped[str] = mapped_column(String(120))
    content: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(default=utc_now)

    source: Mapped[Source] = relationship(back_populates="fragments")
    evidence_links: Mapped[list[EvidenceLink]] = relationship(
        back_populates="fragment", cascade="all, delete"
    )


class SourceRevision(Base):
    """Immutable parsed representation; reprocessing never changes old citations."""

    __tablename__ = "source_revisions"
    __table_args__ = (UniqueConstraint("source_id", "fingerprint"),)
    id: Mapped[str] = mapped_column(String, primary_key=True)
    source_id: Mapped[str] = mapped_column(ForeignKey("sources.id", ondelete="CASCADE"), index=True)
    fingerprint: Mapped[str] = mapped_column(String(64))
    parser: Mapped[str] = mapped_column(String(120))
    state: Mapped[str] = mapped_column(String(24), default="ready")
    warning: Mapped[str | None] = mapped_column(Text, nullable=True)
    manifest_json: Mapped[str] = mapped_column(Text, default="{}")
    created_at: Mapped[datetime] = mapped_column(default=utc_now)


class SourceIndexHead(Base):
    __tablename__ = "source_index_heads"
    source_id: Mapped[str] = mapped_column(
        ForeignKey("sources.id", ondelete="CASCADE"), primary_key=True
    )
    revision_id: Mapped[str] = mapped_column(
        ForeignKey("source_revisions.id", ondelete="CASCADE"), index=True
    )


class ContentBlock(Base):
    __tablename__ = "content_blocks"
    __table_args__ = (UniqueConstraint("revision_id", "ordinal"),)
    id: Mapped[str] = mapped_column(String, primary_key=True)
    revision_id: Mapped[str] = mapped_column(
        ForeignKey("source_revisions.id", ondelete="CASCADE"), index=True
    )
    parent_id: Mapped[str | None] = mapped_column(
        ForeignKey("content_blocks.id", ondelete="CASCADE"), nullable=True, index=True
    )
    ordinal: Mapped[int] = mapped_column(Integer)
    kind: Mapped[str] = mapped_column(String(24))
    content: Mapped[str] = mapped_column(Text)
    locator: Mapped[str] = mapped_column(String(240))
    heading_path_json: Mapped[str] = mapped_column(Text, default="[]")
    anchor_json: Mapped[str] = mapped_column(Text, default="{}")
    payload_json: Mapped[str] = mapped_column(Text, default="{}")


class DocumentElement(Base):
    """Readable document nodes, independently of retrieval chunk sizes."""

    __tablename__ = "document_elements"
    __table_args__ = (UniqueConstraint("revision_id", "ordinal"),)
    id: Mapped[str] = mapped_column(String, primary_key=True)
    revision_id: Mapped[str] = mapped_column(
        ForeignKey("source_revisions.id", ondelete="CASCADE"), index=True
    )
    parent_id: Mapped[str | None] = mapped_column(
        ForeignKey("document_elements.id", ondelete="CASCADE"), nullable=True
    )
    ordinal: Mapped[int] = mapped_column(Integer)
    kind: Mapped[str] = mapped_column(String(32))
    content: Mapped[str] = mapped_column(Text)
    locator: Mapped[str] = mapped_column(String(240))
    heading_path_json: Mapped[str] = mapped_column(Text, default="[]")
    anchor_json: Mapped[str] = mapped_column(Text, default="{}")
    payload_json: Mapped[str] = mapped_column(Text, default="{}")


class BlockElementMap(Base):
    __tablename__ = "block_element_maps"
    block_id: Mapped[str] = mapped_column(
        ForeignKey("content_blocks.id", ondelete="CASCADE"), primary_key=True
    )
    element_id: Mapped[str] = mapped_column(
        ForeignKey("document_elements.id", ondelete="CASCADE"), primary_key=True
    )
    char_start: Mapped[int] = mapped_column(Integer)
    char_end: Mapped[int] = mapped_column(Integer)


class ElementAsset(Base):
    __tablename__ = "element_assets"
    element_id: Mapped[str] = mapped_column(
        ForeignKey("document_elements.id", ondelete="CASCADE"), primary_key=True
    )
    asset_id: Mapped[str] = mapped_column(
        ForeignKey("assets.id", ondelete="RESTRICT"), primary_key=True
    )
    role: Mapped[str] = mapped_column(String(32), default="figure")


class ProcessingAsset(Base):
    __tablename__ = "processing_assets"
    job_id: Mapped[str] = mapped_column(
        ForeignKey("processing_jobs.id", ondelete="CASCADE"), primary_key=True
    )
    lease_token: Mapped[str] = mapped_column(String(80), primary_key=True)
    asset_id: Mapped[str] = mapped_column(
        ForeignKey("assets.id", ondelete="RESTRICT"), primary_key=True
    )


class ArtifactAsset(Base):
    __tablename__ = "artifact_assets"
    artifact_id: Mapped[str] = mapped_column(
        ForeignKey("artifacts.id", ondelete="CASCADE"), primary_key=True
    )
    asset_id: Mapped[str] = mapped_column(
        ForeignKey("assets.id", ondelete="RESTRICT"), primary_key=True
    )


class ArtifactAudio(Base):
    __tablename__ = "artifact_audio"
    __table_args__ = (ForeignKeyConstraint(
        ["artifact_id", "asset_id"], ["artifact_assets.artifact_id", "artifact_assets.asset_id"],
        ondelete="CASCADE",
    ),)

    artifact_id: Mapped[str] = mapped_column(
        ForeignKey("artifacts.id", ondelete="CASCADE"), primary_key=True,
    )
    content_hash: Mapped[str] = mapped_column(String(64))
    attempt: Mapped[str | None] = mapped_column(String(40))
    status: Mapped[str] = mapped_column(String(20), default="pending")
    asset_id: Mapped[str | None] = mapped_column(String(40))
    voices_json: Mapped[str] = mapped_column(Text, default="null")
    timings_json: Mapped[str] = mapped_column(Text, default="[]")
    error: Mapped[str | None] = mapped_column(Text)


class ReferenceEntry(Base):
    __tablename__ = "reference_entries"
    id: Mapped[str] = mapped_column(String, primary_key=True)
    revision_id: Mapped[str] = mapped_column(
        ForeignKey("source_revisions.id", ondelete="CASCADE"), index=True
    )
    element_id: Mapped[str] = mapped_column(
        ForeignKey("document_elements.id", ondelete="CASCADE"), index=True
    )
    label: Mapped[str] = mapped_column(String(80))
    raw: Mapped[str] = mapped_column(Text)
    metadata_json: Mapped[str] = mapped_column(Text, default="{}")


class CitationMention(Base):
    __tablename__ = "citation_mentions"
    id: Mapped[str] = mapped_column(String, primary_key=True)
    revision_id: Mapped[str] = mapped_column(
        ForeignKey("source_revisions.id", ondelete="CASCADE"), index=True
    )
    element_id: Mapped[str] = mapped_column(
        ForeignKey("document_elements.id", ondelete="CASCADE"), index=True
    )
    char_start: Mapped[int] = mapped_column(Integer)
    char_end: Mapped[int] = mapped_column(Integer)
    raw: Mapped[str] = mapped_column(Text)
    status: Mapped[str] = mapped_column(String(24))
    method: Mapped[str] = mapped_column(String(40))
    targets_json: Mapped[str] = mapped_column(Text, default="[]")


class BlockEmbedding(Base):
    __tablename__ = "block_embeddings"
    __table_args__ = (UniqueConstraint("block_id", "model"),)
    id: Mapped[str] = mapped_column(String, primary_key=True)
    block_id: Mapped[str] = mapped_column(
        ForeignKey("content_blocks.id", ondelete="CASCADE"), index=True
    )
    model: Mapped[str] = mapped_column(String(240), index=True)
    dimensions: Mapped[int] = mapped_column(Integer)
    vector_json: Mapped[str] = mapped_column(Text)


class ProcessingJob(Base):
    __tablename__ = "processing_jobs"
    __table_args__ = (CheckConstraint("(source_id IS NULL) != (knowledge_base_id IS NULL)"),)

    id: Mapped[str] = mapped_column(String, primary_key=True)
    source_id: Mapped[str | None] = mapped_column(
        ForeignKey("sources.id", ondelete="CASCADE"), index=True
    )
    knowledge_base_id: Mapped[str | None] = mapped_column(
        ForeignKey("knowledge_bases.id", ondelete="CASCADE"), index=True
    )
    kind: Mapped[str] = mapped_column(String(32))
    dedupe_key: Mapped[str] = mapped_column(String(240), unique=True)
    revision_id: Mapped[str | None] = mapped_column(
        ForeignKey("source_revisions.id", ondelete="CASCADE"), nullable=True
    )
    model_id: Mapped[str | None] = mapped_column(String(240), nullable=True)
    state: Mapped[str] = mapped_column(String(24), default="queued", index=True)
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    lease_token: Mapped[str | None] = mapped_column(String(64), nullable=True)
    lease_until: Mapped[datetime | None] = mapped_column(nullable=True)
    available_at: Mapped[datetime] = mapped_column(default=utc_now, index=True)
    error: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(default=utc_now)


class TopicNode(Base):
    __tablename__ = "topic_nodes"
    id: Mapped[str] = mapped_column(String, primary_key=True)
    knowledge_base_id: Mapped[str] = mapped_column(
        ForeignKey("knowledge_bases.id", ondelete="CASCADE"), index=True
    )
    parent_id: Mapped[str | None] = mapped_column(
        ForeignKey("topic_nodes.id", ondelete="RESTRICT"), nullable=True, index=True
    )
    title: Mapped[str] = mapped_column(String(160))
    description: Mapped[str] = mapped_column(Text, default="")
    position: Mapped[int] = mapped_column(Integer, default=0)
    version: Mapped[int] = mapped_column(Integer, default=1)
    created_at: Mapped[datetime] = mapped_column(default=utc_now)


class TopicEvidenceLink(Base):
    __tablename__ = "topic_evidence_links"
    __table_args__ = (UniqueConstraint("topic_id", "block_id"),)
    id: Mapped[str] = mapped_column(String, primary_key=True)
    topic_id: Mapped[str] = mapped_column(
        ForeignKey("topic_nodes.id", ondelete="CASCADE"), index=True
    )
    block_id: Mapped[str] = mapped_column(
        ForeignKey("content_blocks.id", ondelete="CASCADE"), index=True
    )


class Entity(Base):
    __tablename__ = "entities"
    __table_args__ = (UniqueConstraint("normalized_label", "type"),)

    id: Mapped[str] = mapped_column(String, primary_key=True)
    label: Mapped[str] = mapped_column(String(200))
    normalized_label: Mapped[str] = mapped_column(String(200), index=True)
    type: Mapped[str] = mapped_column(String(80))
    aliases_json: Mapped[str] = mapped_column(Text, default="[]")
    created_at: Mapped[datetime] = mapped_column(default=utc_now)


class Assertion(Base):
    __tablename__ = "assertions"

    id: Mapped[str] = mapped_column(String, primary_key=True)
    subject_entity_id: Mapped[str] = mapped_column(ForeignKey("entities.id"), index=True)
    predicate: Mapped[str] = mapped_column(String(120))
    object_entity_id: Mapped[str] = mapped_column(ForeignKey("entities.id"), index=True)
    confidence: Mapped[float] = mapped_column(Float)
    status: Mapped[str] = mapped_column(String(24), default="provisional", index=True)
    qualifiers_json: Mapped[str] = mapped_column(Text, default="{}")
    source_id: Mapped[str] = mapped_column(ForeignKey("sources.id", ondelete="CASCADE"))
    created_at: Mapped[datetime] = mapped_column(default=utc_now)

    subject: Mapped[Entity] = relationship(foreign_keys=[subject_entity_id])
    object: Mapped[Entity] = relationship(foreign_keys=[object_entity_id])
    source: Mapped[Source] = relationship(back_populates="assertions")
    evidence_links: Mapped[list[EvidenceLink]] = relationship(
        back_populates="assertion", cascade="all, delete"
    )


class EvidenceLink(Base):
    __tablename__ = "evidence_links"
    __table_args__ = (UniqueConstraint("assertion_id", "fragment_id", "stance"),)

    id: Mapped[str] = mapped_column(String, primary_key=True)
    assertion_id: Mapped[str] = mapped_column(
        ForeignKey("assertions.id", ondelete="CASCADE"), index=True
    )
    fragment_id: Mapped[str] = mapped_column(
        ForeignKey("fragments.id", ondelete="CASCADE"), index=True
    )
    stance: Mapped[str] = mapped_column(String(24), default="supports")
    created_at: Mapped[datetime] = mapped_column(default=utc_now)

    assertion: Mapped[Assertion] = relationship(back_populates="evidence_links")
    fragment: Mapped[Fragment] = relationship(back_populates="evidence_links")


class Revision(Base):
    __tablename__ = "revisions"

    id: Mapped[str] = mapped_column(String, primary_key=True)
    target_type: Mapped[str] = mapped_column(String(40))
    target_id: Mapped[str] = mapped_column(String, index=True)
    action: Mapped[str] = mapped_column(String(80))
    actor: Mapped[str] = mapped_column(String(120))
    reason: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(default=utc_now)


class KnowledgeSession(Base):
    __tablename__ = "knowledge_sessions"

    id: Mapped[str] = mapped_column(String, primary_key=True)
    knowledge_base_id: Mapped[str] = mapped_column(String(160), index=True)
    title: Mapped[str] = mapped_column(String(160), default="New session")
    summary: Mapped[str] = mapped_column(String(300), default="")
    focus_chapter_id: Mapped[str | None] = mapped_column(String(160), nullable=True)
    selected_source_ids_json: Mapped[str] = mapped_column(Text, default="[]")
    brief_json: Mapped[str] = mapped_column(Text, default="{}", server_default="{}")
    pinned: Mapped[bool] = mapped_column(Boolean, default=False, index=True)
    archived: Mapped[bool] = mapped_column(Boolean, default=False, index=True)
    created_at: Mapped[datetime] = mapped_column(default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(default=utc_now, index=True)

    messages: Mapped[list[SessionMessage]] = relationship(
        back_populates="session",
        cascade="all, delete-orphan",
        order_by="SessionMessage.created_at",
    )
    branch: Mapped[SessionBranch | None] = relationship(
        back_populates="session",
        cascade="all, delete-orphan",
        foreign_keys="SessionBranch.session_id",
        uselist=False,
    )


class AskTranscriptEntry(Base):
    """Private, append-only provider replay scoped to a conversation epoch."""

    __tablename__ = "ask_transcript_entries"
    __table_args__ = (
        Index("ux_ask_transcript_epoch_seq", "session_id", "epoch_id", "seq", unique=True),
        Index("ix_ask_transcript_session_turn", "session_id", "turn_message_id"),
    )

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    session_id: Mapped[str] = mapped_column(
        ForeignKey("knowledge_sessions.id", ondelete="CASCADE"), index=True
    )
    branch_head_id: Mapped[str | None] = mapped_column(String(64))
    epoch_id: Mapped[str] = mapped_column(String(64))
    seq: Mapped[int] = mapped_column(Integer)
    turn_message_id: Mapped[str | None] = mapped_column(String(64))
    event_type: Mapped[str] = mapped_column(String(24))
    wire_api: Mapped[str] = mapped_column(String(24))
    profile_digest: Mapped[str] = mapped_column(String(64))
    payload_json: Mapped[str] = mapped_column(Text)
    call_ids_json: Mapped[str] = mapped_column(Text, default="[]", server_default="[]")
    deps_json: Mapped[str] = mapped_column(Text, default="{}", server_default="{}")
    integrity_digest: Mapped[str] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(default=utc_now)


class SessionMessage(Base):
    __tablename__ = "session_messages"

    id: Mapped[str] = mapped_column(String, primary_key=True)
    session_id: Mapped[str] = mapped_column(
        ForeignKey("knowledge_sessions.id", ondelete="CASCADE"), index=True
    )
    role: Mapped[str] = mapped_column(String(24), index=True)
    content: Mapped[str] = mapped_column(Text)
    citations_json: Mapped[str] = mapped_column(Text, default="[]")
    context_json: Mapped[str] = mapped_column(Text, default="{}")
    created_at: Mapped[datetime] = mapped_column(default=utc_now, index=True)

    session: Mapped[KnowledgeSession] = relationship(back_populates="messages")


class MessageTrace(Base):
    """How an answer was made, step by step (see trace); kept while Settings → Developer asks."""

    __tablename__ = "message_traces"

    message_id: Mapped[str] = mapped_column(
        ForeignKey("session_messages.id", ondelete="CASCADE"), primary_key=True
    )
    trace_json: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(default=utc_now, index=True)


class SpeechClip(Base):
    """An answer read aloud, kept so the second listen is only played.

    ``cache_key`` covers the text, the supplier, its model and its options, so a
    changed voice makes a new clip and the old one stays until the cache is cleared.
    """

    __tablename__ = "speech_clips"

    id: Mapped[str] = mapped_column(String, primary_key=True)
    message_id: Mapped[str] = mapped_column(
        ForeignKey("session_messages.id", ondelete="CASCADE"), index=True
    )
    cache_key: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    provider: Mapped[str] = mapped_column(String(40))
    model: Mapped[str] = mapped_column(String(200))
    options_json: Mapped[str] = mapped_column(Text, default="{}")
    # What was actually spoken, and the model that described tables or pictures in it.
    script: Mapped[str] = mapped_column(Text)
    described_by: Mapped[str | None] = mapped_column(String(120), nullable=True)
    audio_file: Mapped[str] = mapped_column(String(200))
    audio_bytes: Mapped[int] = mapped_column(Integer, default=0)
    duration_seconds: Mapped[float] = mapped_column(Float, default=0.0)
    created_at: Mapped[datetime] = mapped_column(default=utc_now, index=True)


class SessionBranch(Base):
    __tablename__ = "session_branches"

    id: Mapped[str] = mapped_column(String, primary_key=True)
    session_id: Mapped[str] = mapped_column(
        ForeignKey("knowledge_sessions.id", ondelete="CASCADE"), unique=True, index=True
    )
    parent_session_id: Mapped[str] = mapped_column(
        ForeignKey("knowledge_sessions.id", ondelete="CASCADE"), index=True
    )
    branched_from_message_id: Mapped[str] = mapped_column(
        ForeignKey("session_messages.id", ondelete="CASCADE"), index=True
    )
    created_at: Mapped[datetime] = mapped_column(default=utc_now)

    session: Mapped[KnowledgeSession] = relationship(
        back_populates="branch", foreign_keys=[session_id]
    )


class KnowledgeProposal(Base):
    __tablename__ = "knowledge_proposals"

    id: Mapped[str] = mapped_column(String, primary_key=True)
    knowledge_base_id: Mapped[str] = mapped_column(String(160), index=True)
    session_id: Mapped[str] = mapped_column(
        ForeignKey("knowledge_sessions.id", ondelete="CASCADE"), index=True
    )
    message_id: Mapped[str] = mapped_column(
        ForeignKey("session_messages.id", ondelete="CASCADE"), unique=True, index=True
    )
    target_chapter_id: Mapped[str | None] = mapped_column(String(160), nullable=True)
    kind: Mapped[str] = mapped_column(String(40), default="knowledge_unit")
    title: Mapped[str] = mapped_column(String(160))
    content: Mapped[str] = mapped_column(Text)
    status: Mapped[str] = mapped_column(String(24), default="pending", index=True)
    decision_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(default=utc_now, index=True)


class KnowledgeUnit(Base):
    __tablename__ = "knowledge_units"

    id: Mapped[str] = mapped_column(String, primary_key=True)
    knowledge_base_id: Mapped[str] = mapped_column(String(160), index=True)
    title: Mapped[str] = mapped_column(String(160))
    kind: Mapped[str] = mapped_column(String(40), default="knowledge_unit")
    status: Mapped[str] = mapped_column(String(24), default="trusted", index=True)
    head_revision_id: Mapped[str | None] = mapped_column(String, nullable=True)
    created_at: Mapped[datetime] = mapped_column(default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(default=utc_now, index=True)

    revisions: Mapped[list[KnowledgeUnitRevision]] = relationship(
        back_populates="unit",
        cascade="all, delete-orphan",
        order_by="KnowledgeUnitRevision.revision_number",
    )


class KnowledgeUnitRevision(Base):
    __tablename__ = "knowledge_unit_revisions"
    __table_args__ = (UniqueConstraint("unit_id", "revision_number"),)

    id: Mapped[str] = mapped_column(String, primary_key=True)
    unit_id: Mapped[str] = mapped_column(
        ForeignKey("knowledge_units.id", ondelete="CASCADE"), index=True
    )
    revision_number: Mapped[int] = mapped_column(Integer)
    content: Mapped[str] = mapped_column(Text)
    source_proposal_id: Mapped[str] = mapped_column(
        ForeignKey("knowledge_proposals.id", ondelete="RESTRICT"), unique=True, index=True
    )
    actor: Mapped[str] = mapped_column(String(120), default="user")
    created_at: Mapped[datetime] = mapped_column(default=utc_now)

    unit: Mapped[KnowledgeUnit] = relationship(back_populates="revisions")


class KeyResult(Base):
    __tablename__ = "key_results"
    __table_args__ = (CheckConstraint("status IN ('kept', 'removed')"),)

    id: Mapped[str] = mapped_column(String, primary_key=True)
    knowledge_base_id: Mapped[str] = mapped_column(
        ForeignKey("knowledge_bases.id", ondelete="CASCADE"), index=True
    )
    text: Mapped[str] = mapped_column(Text)
    status: Mapped[str] = mapped_column(String(24), default="kept")
    created_origin_kind: Mapped[str] = mapped_column(String(24))
    created_origin_id: Mapped[str] = mapped_column(String)
    created_at: Mapped[datetime] = mapped_column(default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(default=utc_now)


class KeyResultEvidence(Base):
    __tablename__ = "key_result_evidence"
    __table_args__ = (Index("ix_key_result_evidence_origin", "origin_kind", "origin_id"),)

    id: Mapped[str] = mapped_column(String, primary_key=True)
    key_result_id: Mapped[str] = mapped_column(
        ForeignKey("key_results.id", ondelete="CASCADE"), index=True
    )
    # Preserve the original anchors through reversible Trash.
    source_id: Mapped[str] = mapped_column(String, index=True)
    revision_id: Mapped[str] = mapped_column(String)
    block_id: Mapped[str] = mapped_column(String)
    region_ids_json: Mapped[str] = mapped_column(Text, default="[]")
    quote: Mapped[str] = mapped_column(Text)
    source_content_hash: Mapped[str] = mapped_column(String(64))
    source_asset_id: Mapped[str | None] = mapped_column(String)
    origin_kind: Mapped[str] = mapped_column(String(24))
    origin_id: Mapped[str] = mapped_column(String)
    created_at: Mapped[datetime] = mapped_column(default=utc_now)


class KeyResultJob(Base):
    __tablename__ = "key_result_jobs"
    __table_args__ = (
        UniqueConstraint("origin_kind", "origin_id"),
        CheckConstraint("origin_kind IN ('answer', 'output', 'saved_answer')"),
        CheckConstraint("state IN ('queued', 'running', 'done', 'needs_model', 'failed')"),
        Index(
            "ux_key_result_jobs_running_library", "knowledge_base_id",
            unique=True, sqlite_where=text("state = 'running'"),
        ),
    )

    id: Mapped[str] = mapped_column(String, primary_key=True)
    knowledge_base_id: Mapped[str] = mapped_column(
        ForeignKey("knowledge_bases.id", ondelete="CASCADE"), index=True
    )
    origin_kind: Mapped[str] = mapped_column(String(24))
    origin_id: Mapped[str] = mapped_column(String)
    state: Mapped[str] = mapped_column(String(24), default="queued", index=True)
    error: Mapped[str | None] = mapped_column(Text)
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    created_at: Mapped[datetime] = mapped_column(default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(default=utc_now)


class Artifact(Base):
    """One immutable, reproducible Output version composed from accepted knowledge."""

    __tablename__ = "artifacts"
    __table_args__ = (
        UniqueConstraint("lineage_id", "version_number", name="uq_artifact_lineage_version"),
        UniqueConstraint(
            "workspace_id",
            "client_request_id",
            name="uq_artifact_workspace_request",
        ),
        CheckConstraint("version_number >= 1", name="ck_artifact_version_positive"),
    )

    id: Mapped[str] = mapped_column(String(40), primary_key=True)
    workspace_id: Mapped[str] = mapped_column(
        ForeignKey("workspace_identity.workspace_id", ondelete="RESTRICT"), index=True
    )
    knowledge_base_id: Mapped[str] = mapped_column(
        ForeignKey("knowledge_bases.id", ondelete="RESTRICT"), index=True
    )
    client_request_id: Mapped[str] = mapped_column(String(128))
    request_fingerprint: Mapped[str] = mapped_column(String(64))
    lineage_id: Mapped[str] = mapped_column(String(40), index=True)
    version_number: Mapped[int] = mapped_column(Integer)
    supersedes_artifact_id: Mapped[str | None] = mapped_column(
        ForeignKey("artifacts.id", ondelete="RESTRICT"), nullable=True, index=True
    )
    format: Mapped[str] = mapped_column(String(40))
    audience: Mapped[str] = mapped_column(String(40))
    title: Mapped[str] = mapped_column(String(160))
    content: Mapped[str] = mapped_column(Text)
    content_hash: Mapped[str] = mapped_column(String(64), index=True)
    manifest_hash: Mapped[str] = mapped_column(String(64), index=True)
    accepted_unit_ids_json: Mapped[str] = mapped_column(Text)
    revision_snapshot_json: Mapped[str] = mapped_column(Text)
    provenance_json: Mapped[str] = mapped_column(Text)
    # Outputs built by agents (schema version 2). Versions from the old builder keep
    # the defaults: a report, with its old format as the style, and no citations.
    kind: Mapped[str] = mapped_column(String(16), default="report", server_default="report")
    style: Mapped[str | None] = mapped_column(String(40), nullable=True)
    brief: Mapped[str] = mapped_column(Text, default="", server_default="")
    # How this version came about: build, rebuild, edit or revise ("legacy" before agents).
    origin: Mapped[str] = mapped_column(String(16), default="legacy", server_default="legacy")
    scope_json: Mapped[str] = mapped_column(Text, default="{}", server_default="{}")
    inputs_json: Mapped[str] = mapped_column(Text, default="{}", server_default="{}")
    outline_json: Mapped[str] = mapped_column(Text, default="[]", server_default="[]")
    citations_json: Mapped[str] = mapped_column(Text, default="[]", server_default="[]")
    created_at: Mapped[datetime] = mapped_column(default=utc_now, index=True)
    trashed_at: Mapped[datetime | None] = mapped_column(index=True)
    trash_batch_id: Mapped[str | None] = mapped_column(String(40), index=True)


class ArtifactCheck(Base):
    """What the Checker found in one Output version. The latest row of a version wins.

    Kept beside the version, never inside it, so checking again changes no version.
    """

    __tablename__ = "artifact_checks"

    id: Mapped[str] = mapped_column(String(40), primary_key=True)
    artifact_id: Mapped[str] = mapped_column(
        ForeignKey("artifacts.id", ondelete="CASCADE"), index=True
    )
    # The version's content when this was written.
    content_hash: Mapped[str] = mapped_column(String(64))
    # {"sections": [{"hash": ..., "issues": [{"claim", "verdict", "note"}]}]}
    checks_json: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(default=utc_now, index=True)


class ArtifactUnitBinding(Base):
    """Queryable immutable backlink from an Artifact version to a pinned Unit revision."""

    __tablename__ = "artifact_unit_bindings"
    __table_args__ = (
        UniqueConstraint("artifact_id", "position", name="uq_artifact_binding_position"),
        UniqueConstraint("artifact_id", "unit_id", name="uq_artifact_binding_unit"),
    )

    id: Mapped[str] = mapped_column(String(40), primary_key=True)
    artifact_id: Mapped[str] = mapped_column(
        ForeignKey("artifacts.id", ondelete="CASCADE"), index=True
    )
    position: Mapped[int] = mapped_column(Integer)
    unit_id: Mapped[str] = mapped_column(
        ForeignKey("knowledge_units.id", ondelete="RESTRICT"), index=True
    )
    revision_id: Mapped[str] = mapped_column(
        ForeignKey("knowledge_unit_revisions.id", ondelete="RESTRICT"), index=True
    )
    content_hash: Mapped[str] = mapped_column(String(64))


# A conversation made from the whole library, as OutputScope.model_dump() writes it.
LIBRARY_SCOPE_JSON = '{"mode":"library","source_ids":[],"unit_ids":[],"session_ids":[]}'


class ArtifactConversation(Base):
    """One conversation of the Artifacts agent, kept on the backend (see artifact_workspace).

    ``brief_json`` is what the user wants, ``state_json`` the workspace: the pool of sources
    (each under a number it keeps for the whole conversation) and one work per artifact.
    The versions it made stay in ``artifacts``, linked by the conversation id in their
    provenance.
    """

    __tablename__ = "artifact_conversations"

    id: Mapped[str] = mapped_column(String(80), primary_key=True)
    workspace_id: Mapped[str] = mapped_column(String(160), index=True)
    knowledge_base_id: Mapped[str] = mapped_column(String(160), index=True)
    title: Mapped[str] = mapped_column(String(160), default="New conversation")
    scope_json: Mapped[str] = mapped_column(Text, default=LIBRARY_SCOPE_JSON)
    brief_json: Mapped[str] = mapped_column(Text, default="{}")
    state_json: Mapped[str] = mapped_column(Text, default="{}")
    archived: Mapped[bool] = mapped_column(Boolean, default=False, index=True)
    created_at: Mapped[datetime] = mapped_column(default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(default=utc_now, index=True)
    trashed_at: Mapped[datetime | None] = mapped_column(index=True)
    trash_batch_id: Mapped[str | None] = mapped_column(String(40), index=True)


class ArtifactMessage(Base):
    """One message of an Artifacts conversation: the user's, or the agent's reply to it."""

    __tablename__ = "artifact_messages"
    __table_args__ = (UniqueConstraint("conversation_id", "client_request_id"),)

    id: Mapped[str] = mapped_column(String, primary_key=True)
    conversation_id: Mapped[str] = mapped_column(
        ForeignKey("artifact_conversations.id", ondelete="CASCADE"), index=True
    )
    # "user" | "assistant"
    role: Mapped[str] = mapped_column(String(16))
    # user: "message" | "answer" | "start" | "continue"
    # assistant: "question" | "answer" | "result" | "reply" | "paused" | "stopped" | "failed"
    kind: Mapped[str] = mapped_column(String(16))
    text: Mapped[str] = mapped_column(Text, default="")
    # user: focus; assistant: options, changes, steps, error
    payload_json: Mapped[str] = mapped_column(Text, default="{}")
    artifact_id: Mapped[str | None] = mapped_column(String(80), nullable=True)
    client_request_id: Mapped[str | None] = mapped_column(String(120), nullable=True)
    created_at: Mapped[datetime] = mapped_column(default=utc_now)


class Work(Base):
    """One paper (or book, or talk), however many copies of it were captured.

    Copies share a work when they carry the same DOI or arXiv id, or failing
    that the same title. ``identifier`` is ``doi:…`` or ``arxiv:…``.
    """

    __tablename__ = "works"

    id: Mapped[str] = mapped_column(String(40), primary_key=True)
    identifier: Mapped[str | None] = mapped_column(String(240), nullable=True, unique=True)
    title_key: Mapped[str] = mapped_column(String(300), index=True)
    title: Mapped[str] = mapped_column(String(300))
    created_at: Mapped[datetime] = mapped_column(default=utc_now)


class SourcePaper(Base):
    """What a source says about itself, read from its current revision.

    Title, authors, year, identifiers, abstract and outline are drawn from the
    text without a model; ``summary_md`` is the readable ``summary.md``.
    """

    __tablename__ = "source_papers"

    source_id: Mapped[str] = mapped_column(
        ForeignKey("sources.id", ondelete="CASCADE"), primary_key=True
    )
    revision_id: Mapped[str] = mapped_column(
        ForeignKey("source_revisions.id", ondelete="CASCADE"), index=True
    )
    work_id: Mapped[str | None] = mapped_column(
        ForeignKey("works.id", ondelete="SET NULL"), nullable=True, index=True
    )
    title: Mapped[str] = mapped_column(String(300))
    authors: Mapped[str] = mapped_column(Text, default="")
    year: Mapped[int | None] = mapped_column(Integer, nullable=True)
    doi: Mapped[str | None] = mapped_column(String(200), nullable=True)
    arxiv_id: Mapped[str | None] = mapped_column(String(40), nullable=True)
    abstract: Mapped[str] = mapped_column(Text, default="")
    abstract_block_ids_json: Mapped[str] = mapped_column(Text, default="[]")
    outline_json: Mapped[str] = mapped_column(Text, default="[]")
    summary_md: Mapped[str] = mapped_column(Text, default="")
    # The embedding model whose paper vector is stored (vector_index), if any.
    vector_model: Mapped[str | None] = mapped_column(String(240), nullable=True)
    updated_at: Mapped[datetime] = mapped_column(default=utc_now)


class SourceDigest(Base):
    """A summary of a source written after it was read (see digest).

    Derived from one revision and never part of the evidence: its key points
    cite the source's own passages. ``method`` names what wrote it.
    """

    __tablename__ = "source_digests"

    source_id: Mapped[str] = mapped_column(
        ForeignKey("sources.id", ondelete="CASCADE"), primary_key=True
    )
    revision_id: Mapped[str] = mapped_column(
        ForeignKey("source_revisions.id", ondelete="CASCADE"), index=True
    )
    profile: Mapped[str] = mapped_column(String(24), default="document")
    method: Mapped[str] = mapped_column(String(240), default="local")
    suggested_title: Mapped[str] = mapped_column(String(160), default="")
    overview: Mapped[str] = mapped_column(Text, default="")
    payload_json: Mapped[str] = mapped_column(Text, default="{}")
    markdown: Mapped[str] = mapped_column(Text, default="")
    updated_at: Mapped[datetime] = mapped_column(default=utc_now)


class TopicSourceLink(Base):
    """A whole source filed under a topic, as opposed to one of its passages."""

    __tablename__ = "topic_sources"
    __table_args__ = (
        UniqueConstraint("topic_id", "source_id"),
        # One place per source in a library, like a book on a shelf.
        Index("ux_topic_sources_base_source", "knowledge_base_id", "source_id", unique=True),
    )

    id: Mapped[str] = mapped_column(String, primary_key=True)
    topic_id: Mapped[str] = mapped_column(
        ForeignKey("topic_nodes.id", ondelete="CASCADE"), index=True
    )
    source_id: Mapped[str] = mapped_column(
        ForeignKey("sources.id", ondelete="CASCADE"), index=True
    )
    knowledge_base_id: Mapped[str] = mapped_column(String(160))
    # Shares one order with the sections inside the same parent.
    position: Mapped[int] = mapped_column(Integer, default=0)
    created_at: Mapped[datetime] = mapped_column(default=utc_now)


class TopicSynthesis(Base):
    """The latest written overview of a topic, with the passages it cites."""

    __tablename__ = "topic_syntheses"

    topic_id: Mapped[str] = mapped_column(
        ForeignKey("topic_nodes.id", ondelete="CASCADE"), primary_key=True
    )
    markdown: Mapped[str] = mapped_column(Text)
    citations_json: Mapped[str] = mapped_column(Text, default="[]")
    method: Mapped[str] = mapped_column(String(120))
    source_count: Mapped[int] = mapped_column(Integer, default=0)
    created_at: Mapped[datetime] = mapped_column(default=utc_now)


class ToolRun(Base):
    __tablename__ = "tool_runs"
    __table_args__ = (
        CheckConstraint(
            "origin_kind IN ('python','web','folder','command','mcp','organize','save')"
        ),
        CheckConstraint(
            "status IN ('running','paused','completed','failed','stopped','uncertain')"
        ),
        Index("ix_tool_runs_session_created", "session_id", "created_at"),
    )

    id: Mapped[str] = mapped_column(String(40), primary_key=True)
    session_id: Mapped[str | None] = mapped_column(
        ForeignKey("knowledge_sessions.id", ondelete="SET NULL")
    )
    message_id: Mapped[str | None] = mapped_column(String)
    knowledge_base_id: Mapped[str | None] = mapped_column(String(160))
    tool_name: Mapped[str] = mapped_column(String(160))
    origin_kind: Mapped[str] = mapped_column(String(24))
    status: Mapped[str] = mapped_column(String(24), default="running")
    input_manifest_json: Mapped[str] = mapped_column(Text, default="[]")
    code_text: Mapped[str | None] = mapped_column(Text)
    code_hash: Mapped[str | None] = mapped_column(String(64))
    lock_hash: Mapped[str | None] = mapped_column(String(64))
    args_json: Mapped[str] = mapped_column(Text, default="{}")
    receipt_json: Mapped[str] = mapped_column(Text, default="{}")
    stdout_excerpt: Mapped[str] = mapped_column(Text, default="")
    stderr_excerpt: Mapped[str] = mapped_column(Text, default="")
    output_manifest_json: Mapped[str] = mapped_column(Text, default="[]")
    wall_ms: Mapped[int] = mapped_column(Integer, default=0)
    parent_run_id: Mapped[str | None] = mapped_column(String(40))
    created_at: Mapped[datetime] = mapped_column(default=utc_now)
    finished_at: Mapped[datetime | None]


class ToolApproval(Base):
    __tablename__ = "tool_approvals"
    __table_args__ = (
        CheckConstraint(
            "kind IN ('packages','packages_lookup','save_library','export_folder','web_url',"
            "'web_search','command','mcp_call','organize')"
        ),
        CheckConstraint("status IN ('pending','approved','rejected','expired','consumed')"),
        Index("ix_tool_approvals_status_session", "status", "session_id"),
    )

    id: Mapped[str] = mapped_column(String(40), primary_key=True)
    session_id: Mapped[str | None] = mapped_column(String)
    knowledge_base_id: Mapped[str | None] = mapped_column(String(160))
    run_id: Mapped[str | None] = mapped_column(String(40))
    kind: Mapped[str] = mapped_column(String(24))
    status: Mapped[str] = mapped_column(String(24), default="pending")
    title: Mapped[str] = mapped_column(String(240))
    summary: Mapped[str] = mapped_column(Text)
    payload_json: Mapped[str] = mapped_column(Text)
    payload_digest: Mapped[str] = mapped_column(String(64))
    batch_id: Mapped[str | None] = mapped_column(String(40), index=True)
    created_at: Mapped[datetime] = mapped_column(default=utc_now)
    resolved_at: Mapped[datetime | None]


class ApprovedPackageLock(Base):
    __tablename__ = "approved_package_locks"
    __table_args__ = (CheckConstraint("source_kind IN ('starter','user')"),)

    id: Mapped[str] = mapped_column(String(40), primary_key=True)
    target_platform: Mapped[str] = mapped_column(String(160))
    python_version: Mapped[str] = mapped_column(String(40))
    packages_json: Mapped[str] = mapped_column(Text)
    lock_text: Mapped[str] = mapped_column(Text)
    lock_hash: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    wheel_hashes_json: Mapped[str] = mapped_column(Text)
    source_kind: Mapped[str] = mapped_column(String(24), default="user")
    approved_at: Mapped[datetime] = mapped_column(default=utc_now)


class AuthorizedFolder(Base):
    __tablename__ = "authorized_folders"

    id: Mapped[str] = mapped_column(String(40), primary_key=True)
    alias: Mapped[str] = mapped_column(String(160), unique=True)
    root_path: Mapped[str] = mapped_column(Text, unique=True)
    read_only: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[datetime] = mapped_column(default=utc_now)


class RegisteredCommand(Base):
    __tablename__ = "registered_commands"

    id: Mapped[str] = mapped_column(String(40), primary_key=True)
    name: Mapped[str] = mapped_column(String(160), unique=True)
    description: Mapped[str] = mapped_column(Text)
    executable_path: Mapped[str] = mapped_column(Text)
    executable_sha256: Mapped[str] = mapped_column(String(64))
    argv_template_json: Mapped[str] = mapped_column(Text)
    allow_write_export: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[datetime] = mapped_column(default=utc_now)


class McpServerConfig(Base):
    __tablename__ = "mcp_servers"
    __table_args__ = (CheckConstraint("transport IN ('stdio','http')"),)

    id: Mapped[str] = mapped_column(String(40), primary_key=True)
    name: Mapped[str] = mapped_column(String(160), unique=True)
    transport: Mapped[str] = mapped_column(String(24))
    command_json: Mapped[str] = mapped_column(Text, default="[]")
    url: Mapped[str | None] = mapped_column(Text)
    env_keys_json: Mapped[str] = mapped_column(Text, default="[]")
    auth_mode: Mapped[str] = mapped_column(String(40), default="none")
    pinned_schema_digest: Mapped[str | None] = mapped_column(String(64))
    enabled: Mapped[bool] = mapped_column(Boolean, default=False)
    policy_json: Mapped[str] = mapped_column(Text, default="{}")
    last_checked_at: Mapped[datetime | None]
    created_at: Mapped[datetime] = mapped_column(default=utc_now)
