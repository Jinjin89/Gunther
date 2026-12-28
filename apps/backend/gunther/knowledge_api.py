from typing import Annotated, Literal

from fastapi import APIRouter, HTTPException, Query, Request
from pydantic import Field, field_validator
from sqlalchemy import func, select, update

from gunther import digest, library_topics, papers, vector_index
from gunther.database import session_scope
from gunther.knowledge_index import current_reading, embeddable, enqueue_asset_parse
from gunther.llm import AnalysisNeedsModel, ModelError
from gunther.models import (
    BlockEmbedding,
    CitationMention,
    ContentBlock,
    DocumentElement,
    KnowledgeBaseRecord,
    ProcessingJob,
    ReferenceEntry,
    Source,
    SourceDigest,
    SourceIndexHead,
    SourcePaper,
    SourceRevision,
    TopicNode,
    TopicSynthesis,
    utc_now,
)
from gunther.schemas import ApiModel
from gunther.settings_api_common import require_desktop_owner
from gunther.topics import TopicConflict, TopicService

router = APIRouter()
_PROCESSING_OWNER_ONLY = "Processing administration is only on the desktop"


class TopicInput(ApiModel):
    title: str = Field(min_length=1, max_length=160)
    description: str = Field(default="", max_length=4000)
    parent_id: str | None = Field(default=None, max_length=160)
    position: int = Field(default=0, ge=0, le=100_000)
    version: int = Field(default=1, ge=1)
    # Whole sources to file under a new topic (an accepted suggestion).
    source_ids: list[str] = Field(default_factory=list, max_length=10_000)

    @field_validator("title")
    @classmethod
    def nonblank(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("Title cannot be blank")
        return value.strip()


class EvidenceInput(ApiModel):
    block_id: str = Field(min_length=1, max_length=160)


class TopicSourcesInput(ApiModel):
    source_ids: list[str] = Field(min_length=1, max_length=10_000)


class ContentsItem(ApiModel):
    kind: Literal["source", "section"]
    id: str = Field(min_length=1, max_length=160)


class ContentsMoveInput(ApiModel):
    items: list[ContentsItem] = Field(min_length=1, max_length=10_000)
    parent_id: str | None = Field(default=None, max_length=160)
    index: int | None = Field(default=None, ge=0, le=100_000)


class ContentsOrderInput(ApiModel):
    parent_id: str | None = Field(default=None, max_length=160)
    children: list[ContentsItem] = Field(max_length=10_000)


def structure_error(error: Exception) -> HTTPException:
    return HTTPException(
        status_code=409
        if isinstance(error, TopicConflict)
        else (404 if isinstance(error, LookupError) else 422),
        detail=str(error),
    )


@router.get("/knowledge-bases/{base_id}/topics")
def list_topics(base_id: str, request: Request):
    try:
        return TopicService(request.app.state.knowledge_service.sessions).list(base_id)
    except LookupError as error:
        raise structure_error(error) from error


@router.post("/knowledge-bases/{base_id}/topics", status_code=201)
def create_topic(base_id: str, payload: TopicInput, request: Request):
    try:
        # An omitted position means "at the end of its parent".
        values = payload.model_dump(exclude={"source_ids"}, exclude_unset=True)
        return TopicService(request.app.state.knowledge_service.sessions).save(
            base_id, values, source_ids=payload.source_ids
        )
    except (LookupError, ValueError) as error:
        raise structure_error(error) from error


@router.patch("/knowledge-bases/{base_id}/topics/{topic_id}")
def update_topic(base_id: str, topic_id: str, payload: TopicInput, request: Request):
    try:
        return TopicService(request.app.state.knowledge_service.sessions).save(
            base_id, payload.model_dump(exclude_unset=True, exclude={"source_ids"}), topic_id
        )
    except (LookupError, ValueError) as error:
        raise structure_error(error) from error


@router.get("/knowledge-bases/{base_id}/contents")
def library_contents(base_id: str, request: Request):
    """The arranged contents of a library: sections, where sources are placed, and the
    details each row shows."""

    try:
        return TopicService(request.app.state.knowledge_service.sessions).contents(base_id)
    except LookupError as error:
        raise structure_error(error) from error


@router.post("/knowledge-bases/{base_id}/contents/move")
def move_contents(base_id: str, payload: ContentsMoveInput, request: Request):
    try:
        return TopicService(request.app.state.knowledge_service.sessions).move(
            base_id,
            [(item.kind, item.id) for item in payload.items],
            payload.parent_id,
            payload.index,
        )
    except (LookupError, ValueError) as error:
        raise structure_error(error) from error


@router.put("/knowledge-bases/{base_id}/contents/order")
def order_contents(base_id: str, payload: ContentsOrderInput, request: Request):
    try:
        return TopicService(request.app.state.knowledge_service.sessions).order(
            base_id, payload.parent_id, [(item.kind, item.id) for item in payload.children]
        )
    except (LookupError, ValueError) as error:
        raise structure_error(error) from error


@router.delete("/knowledge-bases/{base_id}/topics/{topic_id}")
def delete_topic(base_id: str, topic_id: str, request: Request):
    """Delete a section with everything inside it; its sources are kept, not placed."""

    try:
        return TopicService(request.app.state.knowledge_service.sessions).delete(
            base_id, topic_id
        )
    except (LookupError, ValueError) as error:
        raise structure_error(error) from error


@router.post("/knowledge-bases/{base_id}/topics/{topic_id}/evidence")
def link_evidence(base_id: str, topic_id: str, payload: EvidenceInput, request: Request):
    try:
        return TopicService(request.app.state.knowledge_service.sessions).link(
            base_id, topic_id, payload.block_id
        )
    except (LookupError, ValueError) as error:
        raise structure_error(error) from error


@router.post("/knowledge-bases/{base_id}/topics/{topic_id}/sources")
def file_sources(base_id: str, topic_id: str, payload: TopicSourcesInput, request: Request):
    try:
        return TopicService(request.app.state.knowledge_service.sessions).file_sources(
            base_id, topic_id, payload.source_ids
        )
    except (LookupError, ValueError) as error:
        raise structure_error(error) from error


@router.delete("/knowledge-bases/{base_id}/topics/{topic_id}/sources/{source_id}")
def unfile_source(base_id: str, topic_id: str, source_id: str, request: Request):
    try:
        return TopicService(request.app.state.knowledge_service.sessions).unfile_source(
            base_id, topic_id, source_id
        )
    except LookupError as error:
        raise structure_error(error) from error


def _live_library(session, base_id: str) -> None:
    library = session.get(KnowledgeBaseRecord, base_id)
    if library is None or library.trashed_at is not None:
        raise HTTPException(404, "Knowledge base was not found")


@router.get("/knowledge-bases/{base_id}/topic-suggestions")
def topic_suggestions(base_id: str, request: Request):
    index = request.app.state.knowledge_service.index
    with session_scope(index.sessions) as session:
        _live_library(session, base_id)
        return library_topics.suggest(
            session, base_id, index.embedder.model_id if index.embedder else None
        )


@router.get("/knowledge-bases/{base_id}/topics/{topic_id}/overview")
def topic_overview(base_id: str, topic_id: str, request: Request):
    with session_scope(request.app.state.knowledge_service.sessions) as session:
        _live_library(session, base_id)
        topic = session.get(TopicNode, topic_id)
        row = session.get(TopicSynthesis, topic_id)
        if topic is None or topic.knowledge_base_id != base_id or row is None:
            raise HTTPException(404, "This topic has no overview yet")
        return library_topics.overview_out(row)


@router.post("/knowledge-bases/{base_id}/topics/{topic_id}/overview")
def write_topic_overview(base_id: str, topic_id: str, request: Request):
    index = request.app.state.knowledge_service.index
    try:
        row = library_topics.write_overview(
            index.sessions,
            base_id,
            topic_id,
            request.app.state.topic_writer,
            index.embedder.model_id if index.embedder else None,
        )
    except AnalysisNeedsModel as error:
        raise HTTPException(409, str(error)) from error
    except ModelError as error:
        raise HTTPException(
            502, "Analysis could not write this overview. Try again."
        ) from error
    except (LookupError, ValueError) as error:
        raise structure_error(error) from error
    return library_topics.overview_out(row)


@router.get("/sources/{source_id}/paper")
def source_paper(source_id: str, request: Request):
    import json

    with session_scope(request.app.state.knowledge_service.sessions) as session:
        source = session.get(Source, source_id)
        row = session.scalar(
            select(SourcePaper).join(SourceIndexHead, current_reading(SourcePaper))
            .where(SourcePaper.source_id == source_id)
        )
        if source is None or row is None:
            raise HTTPException(404, "This source has not been read yet")
        return {
            "sourceId": source_id,
            "revisionId": row.revision_id,
            "title": row.title,
            "authors": row.authors,
            "year": row.year,
            "doi": row.doi,
            "arxivId": row.arxiv_id,
            "abstract": row.abstract,
            "abstractBlockIds": json.loads(row.abstract_block_ids_json or "[]"),
            "outline": json.loads(row.outline_json or "[]"),
            "summaryMarkdown": row.summary_md,
            "copies": [
                {"id": copy.id, "title": copy.title} for copy in papers.copies(session, source_id)
            ],
        }


def _digest_state(session, source_id: str, index) -> dict[str, object]:
    head = session.get(SourceIndexHead, source_id)
    job = session.scalar(
        select(ProcessingJob)
        .where(
            ProcessingJob.source_id == source_id,
            ProcessingJob.kind == "digest",
            ProcessingJob.revision_id == head.revision_id,
        )
        .order_by(
            ProcessingJob.state.in_(("queued", "running")).desc(),
            ProcessingJob.updated_at.desc(),
        )
        .limit(1)
    ) if head else None
    row = session.get(SourceDigest, source_id)
    if job is not None and job.state in {"queued", "running"}:
        state = "writing"
    elif row is not None:
        state = "ready"
    elif index.digest_method is None:
        state = "off"
    elif job is not None and job.state == "failed":
        state = "failed"
    elif head is None or session.scalar(
        select(ProcessingJob.id).where(
            ProcessingJob.source_id == source_id,
            ProcessingJob.kind == "parse_asset",
            ProcessingJob.state.in_(("queued", "running")),
        )
    ):
        state = "reading"  # It is still being read; its summary comes after.
    else:
        state = "none"
    return {
        "sourceId": source_id,
        "state": state,
        # The summary describes an earlier version of the source.
        "stale": bool(row and head and row.revision_id != head.revision_id),
        "method": index.digest_method,
        # "no_key": summaries need an OpenAI or DeepSeek key; "setting": turned off.
        "offReason": index.digest_off_reason,
        # Why the last attempt failed; shown with a retry.
        "error": job.error if job is not None and job.state == "failed" else None,
        "digest": digest.digest_out(row) if row else None,
    }


@router.get("/sources/{source_id}/digest")
def source_digest(source_id: str, request: Request):
    index = request.app.state.knowledge_service.index
    with session_scope(index.sessions) as session:
        if session.get(Source, source_id) is None:
            raise HTTPException(404, "Source was not found")
        return _digest_state(session, source_id, index)


@router.post("/sources/{source_id}/digest", status_code=202)
def write_source_digest(source_id: str, request: Request):
    """Write the summary again, from the source's current version."""

    index = request.app.state.knowledge_service.index
    with session_scope(index.sessions) as session:
        session.connection().exec_driver_sql("BEGIN IMMEDIATE")
        source = session.get(Source, source_id)
        if source is None or source.trashed_at is not None:
            raise HTTPException(404, "Source was not found")
        if index.digest_method is None:
            raise HTTPException(
                409,
                "Summaries are turned off in Settings"
                if index.digest_off_reason == "setting"
                else "Summaries need a model with an API key. Set one up in Settings, under Models",
            )
        if index.request_digest(session, source_id) is None:
            raise HTTPException(409, "This source is still being read. Try again shortly.")
        session.flush()
        return _digest_state(session, source_id, index)


@router.get("/sources/{source_id}/structure")
def source_structure(
    source_id: str,
    request: Request,
    revision_id: str | None = None,
    block_id: str | None = None,
    offset: Annotated[int, Query(ge=0)] = 0,
    limit: Annotated[int, Query(ge=1, le=500)] = 100,
):
    import json

    index = request.app.state.knowledge_service.index
    with session_scope(index.sessions) as session:
        if session.get(Source, source_id) is None:
            raise HTTPException(404, "Source was not found")
        head = session.get(SourceIndexHead, source_id)
        revision_id = revision_id or (head.revision_id if head else None)
        revision = session.get(SourceRevision, revision_id) if revision_id else None
        if revision_id and (not revision or revision.source_id != source_id):
            raise HTTPException(404, "Source revision was not found")
        statement = select(ContentBlock).where(ContentBlock.revision_id == revision_id)
        if block_id:
            statement = statement.where(ContentBlock.id == block_id)
        blocks = (
            list(
                session.scalars(
                    statement.order_by(ContentBlock.ordinal).offset(offset).limit(limit + 1)
                )
            )
            if revision
            else []
        )
        if block_id and not blocks:
            raise HTTPException(404, "Evidence block was not found in this revision")
        return {
            "sourceId": source_id,
            "revisionId": revision_id,
            "processing": index.processing(session, source_id),
            "parser": revision.parser if revision else None,
            "nextOffset": offset + limit if len(blocks) > limit else None,
            "blocks": [
                {
                    "id": b.id,
                    "parentId": b.parent_id,
                    "kind": b.kind,
                    "content": b.content,
                    "locator": b.locator,
                    "headings": json.loads(b.heading_path_json),
                    "anchor": json.loads(b.anchor_json),
                    "payload": json.loads(b.payload_json),
                }
                for b in blocks[:limit]
            ],
        }


@router.get("/sources/{source_id}/document")
def source_document(
    source_id: str,
    request: Request,
    revision_id: str | None = None,
    offset: Annotated[int, Query(ge=0)] = 0,
    limit: Annotated[int, Query(ge=1, le=500)] = 100,
    reading: bool = False,
):
    import json

    index = request.app.state.knowledge_service.index
    with session_scope(index.sessions) as session:
        if session.get(Source, source_id) is None:
            raise HTTPException(404, "Source was not found")
        head = session.get(SourceIndexHead, source_id)
        revision_id = revision_id or (head.revision_id if head else None)
        revision = session.get(SourceRevision, revision_id) if revision_id else None
        if revision_id and (not revision or revision.source_id != source_id):
            raise HTTPException(404, "Source revision was not found")
        query = select(DocumentElement).where(DocumentElement.revision_id == revision_id)
        if reading:
            # The reader shows visuals as images; their extracted labels stay
            # available to search and to the structure view.
            query = query.where(DocumentElement.kind.not_in(("figure_text", "figure_panel")))
        elements = (
            list(
                session.scalars(
                    query
                    .order_by(DocumentElement.ordinal)
                    .offset(offset)
                    .limit(limit + 1)
                )
            )
            if revision
            else []
        )
        shown = elements[:limit]
        mentions: dict[str, list[dict]] = {}
        for mention in session.scalars(
            select(CitationMention).where(
                CitationMention.revision_id == revision_id,
                CitationMention.element_id.in_([e.id for e in shown]),
            )
        ):
            mentions.setdefault(mention.element_id, []).append(
                {
                    "id": mention.id,
                    "start": mention.char_start,
                    "end": mention.char_end,
                    "raw": mention.raw,
                    "status": mention.status,
                    "targets": json.loads(mention.targets_json),
                }
            )
        references = (
            list(
                session.scalars(
                    select(ReferenceEntry)
                    .join(DocumentElement)
                    .where(ReferenceEntry.revision_id == revision_id)
                    .order_by(DocumentElement.ordinal)
                )
            )
            if revision
            else []
        )
        return {
            "sourceId": source_id,
            "revisionId": revision_id,
            "processing": index.processing(session, source_id),
            "parser": revision.parser if revision else None,
            "manifest": json.loads(revision.manifest_json) if revision else {},
            "nextOffset": offset + limit if len(elements) > limit else None,
            "elements": [
                {
                    "id": e.id,
                    "parentId": e.parent_id,
                    "kind": e.kind,
                    "content": e.content,
                    "locator": e.locator,
                    "headings": json.loads(e.heading_path_json),
                    "anchor": json.loads(e.anchor_json),
                    "payload": json.loads(e.payload_json),
                    "mentions": mentions.get(e.id, []),
                }
                for e in shown
            ],
            "references": [
                {
                    "id": r.id,
                    "elementId": r.element_id,
                    "label": r.label,
                    "raw": r.raw,
                    "metadata": json.loads(r.metadata_json),
                }
                for r in references
            ],
        }


@router.get("/sources/{source_id}/processing")
def processing_status(source_id: str, request: Request):
    service = request.app.state.knowledge_service
    with session_scope(service.sessions) as session:
        if session.get(Source, source_id) is None:
            raise HTTPException(404, "Source was not found")
        return service.index.processing(session, source_id)


@router.post("/sources/{source_id}/reprocess", status_code=202)
def reprocess(source_id: str, request: Request):
    require_desktop_owner(request, _PROCESSING_OWNER_ONLY)
    service = request.app.state.knowledge_service
    with session_scope(service.sessions) as session:
        session.connection().exec_driver_sql("BEGIN IMMEDIATE")
        source = session.get(Source, source_id)
        if not source or source.trashed_at is not None:
            raise HTTPException(404, "Source was not found")
        if not source.asset_id:
            service.index.add_source(session, source)
        else:
            enqueue_asset_parse(session, source.id, retry=True)
        if service.index.embedder:
            session.execute(
                update(ProcessingJob)
                .where(
                    ProcessingJob.source_id == source_id,
                    ProcessingJob.kind == "embed",
                    ProcessingJob.model_id == service.index.embedder.model_id,
                    ProcessingJob.state.in_(["failed", "cancelled"]),
                )
                .values(state="queued", attempts=0, error=None, available_at=utc_now())
            )
        return service.index.processing(session, source_id)


@router.post("/sources/{source_id}/processing/cancel")
def cancel_processing(source_id: str, request: Request):
    require_desktop_owner(request, _PROCESSING_OWNER_ONLY)
    service = request.app.state.knowledge_service
    with session_scope(service.sessions) as session:
        if session.get(Source, source_id) is None:
            raise HTTPException(404, "Source was not found")
        session.execute(
            update(ProcessingJob)
            .where(
                ProcessingJob.source_id == source_id,
                ProcessingJob.state.in_(["queued", "running"]),
            )
            .values(state="cancelled", lease_token=None, lease_until=None, updated_at=utc_now())
        )
        return service.index.processing(session, source_id)


@router.get("/retrieval/status")
def retrieval_status(request: Request):
    require_desktop_owner(request, _PROCESSING_OWNER_ONLY)
    index = request.app.state.knowledge_service.index
    model = index.embedder.model_id if index.embedder else None
    with session_scope(index.sessions) as session:
        jobs = dict(
            session.execute(
                select(ProcessingJob.state, func.count(ProcessingJob.id)).group_by(
                    ProcessingJob.state
                )
            ).all()
        )
        indexed = session.scalar(select(func.count()).select_from(SourceIndexHead))
        # Passages of current revisions: what search reads, and what gets embedded.
        current = (
            select(ContentBlock.id)
            .join(SourceIndexHead, SourceIndexHead.revision_id == ContentBlock.revision_id)
            .where(*embeddable())
        )
        passages = session.scalar(select(func.count()).select_from(current.subquery()))
        embedded = session.scalar(
            select(func.count())
            .select_from(BlockEmbedding)
            .where(BlockEmbedding.model == (model or ""), BlockEmbedding.block_id.in_(current))
        )
        embedding_jobs = session.scalar(
            select(func.count(ProcessingJob.id)).where(
                ProcessingJob.kind == "embed",
                ProcessingJob.model_id == (model or ""),
                ProcessingJob.state.in_(["queued", "running"]),
            )
        )
        extension = vector_index.extension_version(session)
    return {
        "keyword": "fts5-bm25-cjk-bigrams-v1",
        "semanticConfigured": index.embedder is not None,
        "semanticOffReason": index.semantic_off_reason,
        "model": model,
        "warning": index.semantic_error,
        "vectorSearch": "sqlite-vec-exact" if index.embedder else "disabled",
        "vectorExtension": f"sqlite-vec {extension}" if extension else None,
        "indexedSources": indexed,
        "passages": passages,
        "embeddedBlocks": embedded,
        "embeddingJobs": embedding_jobs,
        "jobs": jobs,
    }
