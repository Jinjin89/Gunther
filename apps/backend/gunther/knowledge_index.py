"""Transactional structured evidence and scoped hybrid retrieval.

FTS is the always-available baseline. Semantic retrieval adds a local model
(see embedding) and vectors in sqlite-vec (see vector_index); when either is
unavailable, retrieval falls back to keywords and never blocks originals.
"""

from __future__ import annotations

import hashlib
import json
import math
from collections import Counter
from dataclasses import asdict, dataclass
from itertools import islice
from typing import Any, Protocol
from uuid import uuid4

from sqlalchemy import Select, bindparam, func, select, text
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.sql.elements import ColumnElement

from gunther import digest, vector_index
from gunther.content import MIN_EMBED_CHARS, ParsedBlock, asset_reading_text, search_tokens
from gunther.database import session_scope
from gunther.document_store import publish_document
from gunther.document_structure import evidence_eligible
from gunther.documents import ParsedDocument, text_document
from gunther.models import (
    ContentBlock,
    ProcessingJob,
    RecordingSession,
    Source,
    SourceDigest,
    SourceIndexHead,
    SourcePaper,
    SourceRevision,
    utc_now,
)
from gunther.recording_metadata import recording_measurement_eligible, source_recording_id

# Parser versions are part of a revision's fingerprint. v2 reflows PDF lines into
# paragraphs and makes passage-sized blocks; v1 revisions are parsed again.
TEXT_PARSER = "gunther-text-v3"
ASSET_PARSER = "gunther-asset-v4"
LEGACY_ASSET_PARSER = "gunther-asset-v1"


def embeddable() -> list[Any]:
    """SQL conditions for passages that get a vector (see content.passage_flags)."""

    return [
        evidence_eligible(ContentBlock.kind, ContentBlock.payload_json),
        func.length(ContentBlock.content) >= MIN_EMBED_CHARS,
        func.coalesce(func.json_extract(ContentBlock.payload_json, "$.noEmbed"), 0) == 0,
    ]


def current_reading(row: type[SourceDigest] | type[SourcePaper]) -> ColumnElement[bool]:
    """Join a derived row to the exact source reading that produced it."""
    return (SourceIndexHead.source_id == row.source_id) & (
        SourceIndexHead.revision_id == row.revision_id
    )


def live_block_ids() -> Select[tuple[str]]:
    """Only the current, untrashed reading can contribute to new retrieval."""
    return (
        select(ContentBlock.id)
        .join(SourceIndexHead, SourceIndexHead.revision_id == ContentBlock.revision_id)
        .join(Source, Source.id == SourceIndexHead.source_id)
        .where(Source.trashed_at.is_(None))
    )


def new_id(prefix: str) -> str:
    return f"{prefix}_{uuid4().hex}"


class Embedder(Protocol):
    model_id: str

    def encode(self, texts: list[str], *, query: bool = False) -> list[list[float]]: ...


@dataclass
class RetrievalHit:
    block: ContentBlock
    source: Source
    score: float
    method: str


def enqueue(
    session: Session,
    source_id: str,
    kind: str,
    key: str,
    *,
    revision_id: str | None = None,
    model_id: str | None = None,
    requeue_if_terminal: bool = False,
) -> ProcessingJob:
    if kind == "digest":
        # Manual rewrites have their own keys. A revert must still share any active writer.
        active = session.scalar(select(ProcessingJob).where(
            ProcessingJob.source_id == source_id,
            ProcessingJob.revision_id == revision_id,
            ProcessingJob.kind == kind,
            ProcessingJob.state.in_(("queued", "running")),
        ))
        if active is not None:
            return active
    existing = session.scalar(select(ProcessingJob).where(ProcessingJob.dedupe_key == key))
    if existing:
        if requeue_if_terminal and existing.state not in {"queued", "running"}:
            # A previous reading can become current again after its results were replaced.
            now = utc_now()
            existing.state, existing.attempts, existing.error = "queued", 0, None
            existing.lease_token, existing.lease_until = None, None
            existing.available_at = existing.updated_at = now
        return existing
    job = ProcessingJob(
        id=new_id("job"),
        source_id=source_id,
        kind=kind,
        dedupe_key=key,
        revision_id=revision_id,
        model_id=model_id,
    )
    session.add(job)
    return job


def enqueue_asset_parse(
    session: Session, source_id: str, *, version: str = "v1", retry: bool = False,
) -> ProcessingJob:
    job = enqueue(session, source_id, "parse_asset", f"parse_asset:{source_id}:{version}")
    if retry:
        session.flush()
        if job.state not in {"queued", "running"}:
            job.state, job.attempts, job.error = "queued", 0, None
            job.available_at = utc_now()
    return job


class KnowledgeIndex:
    def __init__(self, sessions: sessionmaker[Session], embedder: Embedder | None = None):
        self.sessions = sessions
        self.embedder = embedder
        self.semantic_error: str | None = None
        # Why semantic search is off, when it is; shown in Settings.
        self.semantic_off_reason: str | None = None
        # What writes each source's summary (see digest); None writes none.
        self.digest_method: str | None = None
        self.digest_vision = False
        # Why there are no summaries: "setting" (turned off) or "no_key".
        self.digest_off_reason: str | None = None

    def publish(
        self,
        session: Session,
        source: Source,
        blocks: list[ParsedBlock],
        *,
        parser: str = TEXT_PARSER,
        warning: str | None = None,
        document: ParsedDocument | None = None,
    ) -> SourceRevision:
        fingerprint = hashlib.sha256(
            json.dumps(
                {
                    "blocks": [asdict(b) for b in blocks],
                    "parser": parser,
                    "warning": warning,
                    **(
                        {
                            "elements": [asdict(e) for e in document.elements],
                            "manifest": document.manifest,
                        }
                        if document
                        else {}
                    ),
                },
                ensure_ascii=False,
                sort_keys=True,
            ).encode()
        ).hexdigest()
        revision = session.scalar(
            select(SourceRevision).where(
                SourceRevision.source_id == source.id, SourceRevision.fingerprint == fingerprint
            )
        )
        if revision is None:
            revision = SourceRevision(
                id=new_id("srev"),
                source_id=source.id,
                fingerprint=fingerprint,
                parser=parser,
                state="partial" if warning or not blocks else "ready",
                warning=warning or ("No readable content was extracted." if not blocks else None),
                manifest_json=json.dumps(document.manifest if document else {}),
            )
            session.add(revision)
            session.flush()
            ids = [new_id("blk") for _ in blocks]
            for ordinal, parsed in enumerate(blocks):
                if parsed.parent is not None and not 0 <= parsed.parent < ordinal:
                    raise ValueError("A content block parent must precede its child")
                block = ContentBlock(
                    id=ids[ordinal],
                    revision_id=revision.id,
                    parent_id=ids[parsed.parent] if parsed.parent is not None else None,
                    ordinal=ordinal,
                    kind=parsed.kind,
                    content=parsed.text,
                    locator=parsed.locator[:240],
                    heading_path_json=json.dumps(parsed.headings),
                    anchor_json=json.dumps(parsed.anchor),
                    payload_json=json.dumps(parsed.payload, ensure_ascii=False),
                )
                session.add(block)
                # Flush parents before children for the self-referential foreign key.
                session.flush()
                if evidence_eligible(parsed.kind, parsed.payload):
                    session.execute(
                        text(
                            "INSERT INTO knowledge_fts(block_id,source_id,revision_id,tokens) "
                            "VALUES (:block,:source,:revision,:tokens)"
                        ),
                        {
                            "block": block.id,
                            "source": source.id,
                            "revision": revision.id,
                            "tokens": " ".join(search_tokens(parsed.text)),
                        },
                    )
            if document:
                publish_document(session, revision.id, document, ids, blocks)
        head = session.get(SourceIndexHead, source.id)
        moved = head is not None and head.revision_id != revision.id
        if head:
            head.revision_id = revision.id
        else:
            session.add(SourceIndexHead(source_id=source.id, revision_id=revision.id))
        if self.embedder and blocks:
            enqueue(
                session,
                source.id,
                "embed",
                f"embed:{revision.id}:{self.embedder.model_id}",
                revision_id=revision.id,
                model_id=self.embedder.model_id,
            )
        if blocks:
            self.enqueue_summary(session, source.id, revision.id, requeue_if_terminal=moved)
        text_chars = sum(len(b.text) for b in blocks if evidence_eligible(b.kind, b.payload))
        if self.digest_method and digest.worth_digesting(source, text_chars, self.digest_vision):
            enqueue(
                session,
                source.id,
                "digest",
                f"digest:{revision.id}:{self.digest_method}",
                revision_id=revision.id,
                requeue_if_terminal=moved,
            )
        session.flush()
        return revision

    def request_digest(self, session: Session, source_id: str) -> ProcessingJob | None:
        """Write a source's summary again, unless one is already being written."""

        if not self.digest_method:
            return None
        head = session.get(SourceIndexHead, source_id)
        if head is None:
            return None
        return enqueue(
            session,
            source_id,
            "digest",
            f"digest:{head.revision_id}:{self.digest_method}:{uuid4().hex[:12]}",
            revision_id=head.revision_id,
        )

    def summary_key(self, revision_id: str) -> str:
        return f"summarize:{revision_id}:{self.embedder.model_id if self.embedder else 'text'}"

    def enqueue_summary(
        self, session: Session, source_id: str, revision_id: str, *,
        requeue_if_terminal: bool = False,
    ) -> None:
        """Read the paper's facts (and, with a model, its vector) in the background."""

        enqueue(
            session,
            source_id,
            "summarize",
            self.summary_key(revision_id),
            revision_id=revision_id,
            model_id=self.embedder.model_id if self.embedder else None,
            requeue_if_terminal=requeue_if_terminal,
        )

    def add_source(self, session: Session, source: Source) -> SourceRevision:
        text = asset_reading_text(source.content) if source.asset_id else source.content
        document = text_document(text)
        # Parser normalization can hide a Markdown-only change from revision identity.
        document.manifest["textSha256"] = hashlib.sha256(source.content.encode()).hexdigest()
        revision = self.publish(session, source, document.chunks(), document=document)
        self.queue_recording_duration(session, source)
        return revision

    @staticmethod
    def queue_recording_duration(session: Session, source: Source) -> None:
        recording_id = source_recording_id(source.content)
        if recording_id is None:
            return
        eligible = session.scalar(
            select(recording_measurement_eligible())
            .select_from(Source)
            .join(RecordingSession, RecordingSession.id == recording_id)
            .where(Source.id == source.id)
        )
        if eligible:
            enqueue(
                session, source.id, "measure_recording",
                f"measure_recording:{recording_id}:v1",
            )

    def backfill(self, limit: int = 50) -> int:
        """Bounded startup batches; every commit is independently restartable."""
        with session_scope(self.sessions) as session:
            sources = session.scalars(
                select(Source)
                .where(
                    Source.trashed_at.is_(None),
                    ~Source.id.in_(select(SourceIndexHead.source_id)),
                    ~Source.id.in_(
                        select(ProcessingJob.source_id).where(ProcessingJob.kind == "parse_asset")
                    ),
                )
                .limit(limit)
            ).all()
            for source in sources:
                self.add_source(session, source)
            # Previously saved timer estimates can be wrong. Measure existing audio
            # once, through the same durable jobs as newly filed recordings.
            recordings = session.execute(
                select(Source, RecordingSession.id)
                .join(RecordingSession, func.instr(Source.content, RecordingSession.id) > 0)
                .where(
                    recording_measurement_eligible(),
                    ("measure_recording:" + RecordingSession.id + ":v1").not_in(
                        select(ProcessingJob.dedupe_key)
                    ),
                )
                .execution_options(yield_per=limit)
            )
            matching = (
                source for source, recording_id in recordings
                if source_recording_id(source.content) == recording_id
            )
            pending = list(islice(matching, limit))
            recordings.close()
            for source in pending:
                self.queue_recording_duration(session, source)
            # Files parsed before passages existed are parsed again, once.
            for source_id in session.scalars(
                select(SourceIndexHead.source_id)
                .join(SourceRevision, SourceRevision.id == SourceIndexHead.revision_id)
                .join(Source, Source.id == SourceIndexHead.source_id)
                .where(
                    SourceRevision.parser == LEGACY_ASSET_PARSER,
                    Source.asset_id.is_not(None),
                    Source.trashed_at.is_(None),
                    ~SourceIndexHead.source_id.in_(
                        select(ProcessingJob.source_id).where(
                            ProcessingJob.dedupe_key.like("parse_asset:%:v2")
                        )
                    ),
                )
                .limit(limit)
            ).all():
                enqueue_asset_parse(session, source_id, version="v2")
            if self.embedder:
                heads = session.scalars(
                    select(SourceIndexHead)
                    .where(
                        ~SourceIndexHead.revision_id.in_(
                            select(ProcessingJob.revision_id).where(
                                ProcessingJob.kind == "embed",
                                ProcessingJob.model_id == self.embedder.model_id,
                                ProcessingJob.revision_id.is_not(None),
                            )
                        )
                    )
                    .limit(limit)
                )
                for head in heads:
                    enqueue(
                        session,
                        head.source_id,
                        "embed",
                        f"embed:{head.revision_id}:{self.embedder.model_id}",
                        revision_id=head.revision_id,
                        model_id=self.embedder.model_id,
                    )
            # Sources indexed before papers were read, or before the model was on.
            summarized = select(ProcessingJob.dedupe_key).where(ProcessingJob.kind == "summarize")
            heads = session.scalars(
                select(SourceIndexHead)
                .join(Source, Source.id == SourceIndexHead.source_id)
                .where(
                    Source.trashed_at.is_(None),
                    (
                        "summarize:"
                        + SourceIndexHead.revision_id
                        + (":" + (self.embedder.model_id if self.embedder else "text"))
                    ).not_in(summarized),
                )
                .limit(limit)
            ).all()
            for head in heads:
                self.enqueue_summary(session, head.source_id, head.revision_id)
            return len(sources)

    def retrieve(
        self,
        session: Session,
        source_ids: list[str],
        question: str,
        *,
        limit: int = 8,
        block_ids: list[str] | None = None,
    ) -> list[RetrievalHit]:
        if not source_ids or block_ids == []:
            return []
        terms = list(dict.fromkeys(search_tokens(question)))[:32]
        if not terms:
            return []
        if block_ids is not None:
            block_ids = list(session.scalars(live_block_ids().where(
                SourceIndexHead.source_id.in_(source_ids), ContentBlock.id.in_(block_ids),
            )))
            if not block_ids:
                return []
        clause = " AND f.block_id IN :blocks" if block_ids is not None else ""
        statement = text(
            "SELECT f.block_id, bm25(knowledge_fts) AS rank FROM knowledge_fts AS f "
            "JOIN source_index_heads h ON h.source_id=f.source_id AND h.revision_id=f.revision_id "
            "WHERE knowledge_fts MATCH :query "
            "AND f.source_id IN :sources" + clause + " ORDER BY rank LIMIT 64"
        ).bindparams(bindparam("sources", expanding=True))
        params: dict[str, object] = {
            "query": " OR ".join('"' + term.replace('"', '""') + '"' for term in terms),
            "sources": source_ids,
        }
        if block_ids is not None:
            statement = statement.bindparams(bindparam("blocks", expanding=True))
            params["blocks"] = block_ids
        rows = session.execute(statement, params).all()
        ranked: dict[str, float] = {}
        methods: dict[str, str] = {}
        for rank, (block_id, _) in enumerate(rows):
            block = session.get(ContentBlock, block_id)
            if block is None or not evidence_eligible(block.kind, block.payload_json):
                continue
            matched = set(terms).intersection(search_tokens(block.content))
            if len(matched) < min(2, len(terms)):
                continue
            ranked[block_id] = 1 / (60 + rank)
            methods[block_id] = "keyword"
        if self.embedder:
            try:
                query = self.embedder.encode([question], query=True)[0]
                if not query or not all(math.isfinite(value) for value in query):
                    raise ValueError("Invalid query embedding")
                if block_ids is not None:
                    nearest = vector_index.nearest_among(
                        session,
                        model=self.embedder.model_id,
                        query=query,
                        block_ids=block_ids,
                        source_ids=source_ids,
                        k=32,
                    )
                else:
                    heads = session.scalars(
                        select(SourceIndexHead.revision_id).where(
                            SourceIndexHead.source_id.in_(source_ids)
                        )
                    ).all()
                    nearest = vector_index.nearest(
                        session,
                        model=self.embedder.model_id,
                        query=query,
                        revision_ids=heads,
                        k=32,
                    )
                # Each model scores unrelated text differently; E5 rarely goes below 0.7.
                floor = getattr(self.embedder, "min_similarity", 0.75)
                for rank, (block_id, similarity) in enumerate(nearest):
                    if similarity < floor:
                        continue
                    ranked[block_id] = ranked.get(block_id, 0) + 1 / (60 + rank)
                    methods[block_id] = "hybrid" if block_id in methods else "semantic"
                self.semantic_error = None
            except Exception as error:
                self.semantic_error = f"Semantic retrieval unavailable ({type(error).__name__})."
        hits: list[RetrievalHit] = []
        counts: Counter[str] = Counter()
        for block_id, score in sorted(ranked.items(), key=lambda item: item[1], reverse=True):
            block = session.get(ContentBlock, block_id)
            # Older revisions can still have furniture in FTS or vector storage.
            if block is None or not evidence_eligible(block.kind, block.payload_json):
                continue
            revision = session.get(SourceRevision, block.revision_id)
            source = session.get(Source, revision.source_id)
            if counts[source.id] >= 3:
                continue
            hits.append(RetrievalHit(block, source, score, methods[block_id]))
            counts[source.id] += 1
            if len(hits) >= limit:
                break
        return hits

    def nearest_papers(
        self,
        session: Session,
        source_ids: list[str],
        question: str,
        *,
        limit: int,
        exclude: set[str] | None = None,
    ) -> list[tuple[SourcePaper, ContentBlock | None]]:
        """Papers whose title and abstract are closest to the question (semantic only).

        The vector query ranks citable abstracts from the requested scope.
        ``exclude`` contains sources already cited.
        """

        if not self.embedder or not source_ids:
            return []
        try:
            abstract_ids = func.json_each(
                func.coalesce(func.nullif(SourcePaper.abstract_block_ids_json, ""), "[]")
            ).table_valued("value")
            invalid_block = (
                select(1)
                .select_from(abstract_ids)
                .outerjoin(ContentBlock, ContentBlock.id == abstract_ids.c.value)
                .where(
                    ContentBlock.id.is_(None)
                    | (ContentBlock.revision_id != SourcePaper.revision_id)
                    | ~evidence_eligible(ContentBlock.kind, ContentBlock.payload_json)
                )
                .correlate(SourcePaper)
                .exists()
            )
            scope = set(source_ids).difference(exclude or ())
            scoped_ids = func.json_each(json.dumps(list(scope))).table_valued("value")
            candidates = select(SourcePaper.source_id, SourcePaper.revision_id).join(
                SourceIndexHead, current_reading(SourcePaper),
            ).where(
                SourcePaper.source_id.in_(select(scoped_ids.c.value)),
                SourcePaper.abstract != "",
                ~invalid_block,
            )
            eligible = dict(session.execute(candidates).all())
            if not eligible:
                return []
            query = self.embedder.encode([question], query=True)[0]
            found = vector_index.nearest_papers(
                session,
                model=self.embedder.model_id,
                query=query,
                source_ids=list(eligible),
                k=limit * 3,
            )
        except Exception as error:
            self.semantic_error = f"Semantic retrieval unavailable ({type(error).__name__})."
            return []
        floor = getattr(self.embedder, "min_similarity", 0.75)
        results: list[tuple[SourcePaper, ContentBlock | None]] = []
        works: set[str] = set()
        for source_id, similarity in found:
            if similarity < floor:
                continue
            # A summary job can replace the abstract on the same revision during ranking.
            paper = session.scalar(
                select(SourcePaper).join(SourceIndexHead, current_reading(SourcePaper))
                .where(SourcePaper.source_id == source_id)
                .execution_options(populate_existing=True)
            )
            if paper is None or not paper.abstract or paper.revision_id != eligible.get(source_id):
                continue
            if paper.work_id and paper.work_id in works:
                continue  # one copy of a paper is enough
            block_ids = json.loads(paper.abstract_block_ids_json or "[]")
            blocks = [
                session.get(ContentBlock, block_id, populate_existing=True)
                for block_id in block_ids
            ]
            if any(
                block is None or block.revision_id != paper.revision_id
                or not evidence_eligible(block.kind, block.payload_json)
                for block in blocks
            ):
                continue
            works.add(paper.work_id or source_id)
            results.append((paper, blocks[0] if blocks else None))
            if len(results) >= limit:
                break
        return results

    def processing(self, session: Session, source_id: str) -> dict[str, object]:
        job = session.scalar(
            select(ProcessingJob)
            .where(ProcessingJob.source_id == source_id, ProcessingJob.kind == "parse_asset")
            .order_by(ProcessingJob.created_at.desc())
        )
        head = session.get(SourceIndexHead, source_id)
        revision = session.get(SourceRevision, head.revision_id) if head else None
        return {
            "state": job.state
            if job and job.state != "completed"
            else (revision.state if revision else "pending"),
            "jobId": job.id if job else None,
            "revisionId": revision.id if revision else None,
            "warning": (job.error if job else None) or (revision.warning if revision else None),
        }
