"""Leased, restart-safe processing. Publication and job completion commit together.

Summaries and assertion extraction run in a lane of their own, so a slow model
never holds up reading and indexing what was just captured.
"""

from __future__ import annotations

import asyncio
import json
import logging
import math
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import timedelta
from difflib import SequenceMatcher
from pathlib import Path
from threading import Event, Thread
from typing import TYPE_CHECKING

from sqlalchemy import and_, func, or_, select, update
from sqlalchemy.orm import Session

from gunther import (
    digest,
    key_result_index,
    key_result_worker,
    key_results,
    library_overview,
    papers,
    vector_index,
)
from gunther.activity import Activity
from gunther.asset_service import AssetService, read_initial_asset
from gunther.audio_decode import audio_duration_ms
from gunther.content import ParsedBlock
from gunther.database import session_scope
from gunther.document_parser import DoclingError, DoclingParser
from gunther.document_structure import organize_document
from gunther.documents import ParsedDocument
from gunther.extraction import analysis_job_key
from gunther.knowledge_index import ASSET_PARSER, KnowledgeIndex, embeddable, new_id
from gunther.llm import AnalysisNeedsModel
from gunther.models import (
    Asset,
    BlockEmbedding,
    ContentBlock,
    KeyResultJob,
    KnowledgeBaseRecord,
    ProcessingJob,
    RecordingSession,
    Source,
    SourceIndexHead,
    SourceRevision,
    utc_now,
)
from gunther.recording_service import RecordingService

if TYPE_CHECKING:
    from gunther.structure_model import StructureReviser

logger = logging.getLogger(__name__)

IDLE_POLL_SECONDS = 1.0
POLL_STEP_SECONDS = 0.5
MAX_RETRY_SECONDS = 60.0
FAILURE_LOG_EVERY = 30
HEARTBEAT_SECONDS = 10
JOB_LEASE = timedelta(seconds=120)
# Jobs that may wait on a model over the network.
AI_KINDS = ("digest", "extract_assertions", library_overview.KIND)


def retry_delay_seconds(failures: int) -> float:
    """Exponential backoff for an unavailable worker: 2, 4, 8 … capped at a minute."""
    return min(MAX_RETRY_SECONDS, 2.0 * 2 ** max(0, min(failures - 1, 6)))


def reconcile_fallback(structured: ParsedDocument, fallback: ParsedDocument) -> list:
    """Recover missing text even on partially covered pages; never invent geometry."""

    def normalize(text: str) -> tuple[str, list[int]]:
        chars, offsets = [], []
        for index, char in enumerate(text):
            if char.isspace():
                continue
            for folded in char.casefold():
                chars.append(folded)
                offsets.append(index)
        return "".join(chars), offsets

    pages: dict[object, str] = {}
    for element in structured.elements:
        if element.kind != "figure":
            page = element.anchor.get("page")
            pages[page] = pages.get(page, "") + element.text
    normalized = {page: normalize(text)[0] for page, text in pages.items()}
    recovered = []
    layout_pages = set(structured.manifest.get("layoutPages") or ()) or {
        span.get("page")
        for element in structured.elements
        if element.kind not in {"page_header", "page_footer", "metadata"}
        for span in element.anchor.get("spans", [{"page": element.anchor.get("page")}])
    }
    for element in fallback.elements:
        # Native text has no geometry. Appending unmatched strings on a recognized
        # layout page reintroduces intentionally separated headers and chart labels.
        if (
            structured.manifest.get("layout") == "structured"
            and element.anchor.get("page") in layout_pages
        ):
            continue
        text, offsets = normalize(element.text)
        held = normalized.get(element.anchor.get("page"), "")
        if not text or text in held:
            continue
        # Bound alignment cost, and only use long matches to remove duplicated text.
        matches = (
            SequenceMatcher(None, text, held, autojunk=False).get_matching_blocks()
            if len(text) <= 10_000 and len(held) <= 50_000
            else []
        )
        substantial = [match for match in matches if match.size >= 20]
        if sum(match.size for match in substantial) / len(text) >= 0.92:
            continue
        spans = []
        start = 0
        for match in substantial:
            if match.a - start >= 24:
                spans.append((start, match.a))
            start = match.a + match.size
        if len(text) - start >= 24:
            spans.append((start, len(text)))
        if not substantial:
            spans = [(0, len(text))]
        for start, stop in spans:
            left, right = offsets[start], offsets[stop - 1] + 1
            anchor = {**element.anchor, "fallbackCharStart": left, "fallbackCharEnd": right}
            if isinstance(anchor.get("charStart"), int):
                anchor.update(
                    charStart=anchor["charStart"] + left, charEnd=anchor["charStart"] + right
                )
            recovered.append(
                replace(
                    element,
                    text=element.text[left:right],
                    parent=None,
                    anchor=anchor,
                    payload={**element.payload, "extraction": "fallback-gap"},
                )
            )
    if recovered:
        structured.manifest.update(
            fallbackElements=len(recovered),
            fallbackOrder="page; position within partial pages uncertain",
        )
    return recovered


@dataclass(frozen=True)
class AssetRevisionDraft:
    document: ParsedDocument
    blocks: list[ParsedBlock]
    parser: str
    warning: str | None


def _finish_job(job: ProcessingJob, state: str = "completed", error: str | None = None) -> None:
    job.state, job.error = state, error
    job.lease_token, job.lease_until = None, None
    job.updated_at = utc_now()


def _finish_skipped(job: ProcessingJob, *, current: bool) -> None:
    """A revert could have reused our lease for a reading we skipped before publication."""
    _finish_job(job, "queued" if current else "cancelled")
    if current:
        job.attempts = 0
        job.available_at = job.updated_at


@contextmanager
def _keep_lease(renew: Callable[[], bool]) -> Iterator[Event]:
    finished, lease_lost = Event(), Event()

    def heartbeat() -> None:
        while not finished.wait(HEARTBEAT_SECONDS):
            try:
                if not renew():
                    lease_lost.set()
                    return
            except Exception as error:
                logger.warning("Processing heartbeat failed (%s)", type(error).__name__)

    thread = Thread(target=heartbeat, daemon=True)
    thread.start()
    try:
        yield lease_lost
    finally:
        finished.set()
        thread.join()


class ProcessingWorker:
    def __init__(
        self,
        index: KnowledgeIndex,
        assets: AssetService,
        document_parser: DoclingParser | None = None,
        digest_writer: digest.DigestWriter | None = None,
        recordings_dir: Path | None = None,
        structure_reviser: StructureReviser | None = None,
    ):
        self.index = index
        self.sessions = index.sessions
        self.assets = assets
        self.document_parser = document_parser
        self.digest_writer = digest_writer
        # The Analysis model that checks a document's structure while it is read.
        self.structure_reviser = structure_reviser
        self.recordings_dir = recordings_dir
        self.stopping = Event()
        self.activity = Activity()

    def claim(self, ai: bool | None = None) -> tuple[str, str] | None:
        """The oldest eligible job: any job, or only (``ai``) or never model-bound ones."""

        now = utc_now()
        with session_scope(self.sessions) as session:
            eligible = or_(
                and_(ProcessingJob.state == "queued", ProcessingJob.available_at <= now),
                and_(ProcessingJob.state == "running", ProcessingJob.lease_until < now),
            )
            if ai is not None:
                in_lane = ProcessingJob.kind.in_(AI_KINDS)
                eligible = and_(eligible, in_lane if ai else ~in_lane)
            candidate = (
                select(ProcessingJob.id)
                .where(eligible, ProcessingJob.attempts < 3)
                .order_by(ProcessingJob.created_at)
                .limit(1)
                .scalar_subquery()
            )
            token = new_id("lease")
            claimed = session.execute(
                update(ProcessingJob)
                .where(ProcessingJob.id == candidate, eligible)
                .values(
                    state="running",
                    attempts=ProcessingJob.attempts + 1,
                    lease_token=token,
                    lease_until=now + JOB_LEASE,
                    updated_at=now,
                    error=None,
                )
                .returning(ProcessingJob.id)
            ).scalar_one_or_none()
            # Exhausted jobs from repeated process crashes must become visible failures.
            session.execute(
                update(ProcessingJob)
                .where(
                    ProcessingJob.state == "running",
                    ProcessingJob.lease_until < now,
                    ProcessingJob.attempts >= 3,
                )
                .values(
                    state="failed", error="Processing was interrupted repeatedly. Retry to resume.",
                    lease_token=None, lease_until=None, updated_at=now,
                )
            )
        self.assets.release_abandoned()
        return (claimed, token) if claimed else None

    def heartbeat(self, job_id: str, token: str) -> bool:
        with session_scope(self.sessions) as session:
            owned = session.execute(
                update(ProcessingJob)
                .where(
                    ProcessingJob.id == job_id,
                    ProcessingJob.lease_token == token,
                    ProcessingJob.state == "running",
                )
                .values(lease_until=utc_now() + JOB_LEASE, updated_at=utc_now())
            ).rowcount
        return bool(owned)

    def process(self, job_id: str, token: str) -> None:
        # Both the background lanes and synchronous harnesses renew long-running jobs.
        with _keep_lease(lambda: self.heartbeat(job_id, token)) as lease_lost:
            with session_scope(self.sessions) as session:
                job = session.get(ProcessingJob, job_id)
            if job is None or job.lease_token != token or job.state != "running":
                return
            if job.knowledge_base_id is not None:
                self._process_library_overview(job, job.knowledge_base_id, token, lease_lost)
            else:
                self._process(job, token, lease_lost)

    def _process_library_overview(
        self, claimed: ProcessingJob, library_id: str, token: str, lease_lost: Event,
    ) -> None:
        with session_scope(self.sessions) as session:
            library = library_overview.live_library(session, library_id)
            inputs = library_overview.material(session, library_id) if library else None
            if library is None or inputs is None:
                job = self._publication_job(session, claimed.id, token)
                if job:
                    _finish_job(job, "cancelled")
                return

            # Count interrupted attempts against the material this call will read.
            key = library_overview.job_key(library_id, inputs.fingerprint)
            if claimed.dedupe_key != key:
                job = self._publication_job(session, claimed.id, token)
                if job is None or lease_lost.is_set():
                    return
                job.dedupe_key, job.attempts = key, 1

        with self.activity.track(
            claimed.id, "overview", "Writing library overview", library.title,
            open={"view": "library", "libraryId": library_id, "tab": "ask"}, stop=None,
        ) as tracked:
            written = library_overview.write(
                self.assets.knowledge_service.models, library_id, inputs,
            )
            error = None
            published = False
            with session_scope(self.sessions) as session:
                job = self._publication_job(session, claimed.id, token)
                if job is not None and not lease_lost.is_set():
                    live = library_overview.live_library(session, library_id)
                    current = library_overview.material(session, library_id) if live else None
                    if current is None:
                        _finish_job(job, "cancelled")
                    elif current.fingerprint != inputs.fingerprint:
                        _finish_job(job, "queued")
                        job.attempts = 0
                        job.dedupe_key = library_overview.job_key(library_id, current.fingerprint)
                    elif written is None:
                        _finish_job(job, "needs_model")
                    else:
                        result, method, error = written
                        library_overview.publish(session, library_id, inputs, result, method, error)
                        _finish_job(job, "failed" if error else "completed", error)
                        published = True
            if error:
                tracked.failed("Library overview failed", error)
            elif published:
                tracked.done("Library overview ready")
            else:
                tracked.stopped()

    def _stage_reading(
        self, document: ParsedDocument, job_id: str, token: str, *,
        parser: str, warning: str | None,
    ) -> AssetRevisionDraft:
        for image in document.assets:
            retained = asyncio.run(
                self.assets.preserve_bytes(
                    image.data, file_name=image.name, media_type=image.media_type,
                    staging=(job_id, token),
                )
            )
            for element in document.elements:
                if element.payload.get("imageKey") == image.key:
                    element.payload["imageAssetId"] = retained.id
        document.manifest.update(parser=parser, warning=warning)
        return AssetRevisionDraft(document, document.chunks(), parser, warning)

    def _publication_job(self, session: Session, job_id: str, token: str) -> ProcessingJob | None:
        now = utc_now()
        job = session.scalars(
            update(ProcessingJob)
            .where(
                ProcessingJob.id == job_id, ProcessingJob.lease_token == token,
                ProcessingJob.state == "running", ProcessingJob.lease_until > now,
            )
            .values(updated_at=now)
            .returning(ProcessingJob)
        ).one_or_none()
        return None if self.stopping.is_set() else job

    def _publish_reading(
        self, session: Session, job: ProcessingJob, draft: AssetRevisionDraft, *,
        asset_id: str, expected_head: str | None, initial: bool = False,
    ) -> str | None:
        source = session.get(Source, job.source_id)
        head = session.get(SourceIndexHead, job.source_id)
        current_head = head.revision_id if head else None
        if source is None or source.asset_id != asset_id or current_head != expected_head:
            _finish_job(job, "cancelled")
            return None
        # Reprocessing never replaces an existing head with a temporary reading.
        if initial and current_head is not None:
            return current_head
        previous = session.get(SourceRevision, current_head) if current_head else None
        structure = draft.document.manifest.get("structure") or {}
        if not initial and structure.get("state") != "checked" and session.scalar(
            select(SourceRevision.id)
            .where(
                SourceRevision.source_id == source.id,
                func.json_extract(SourceRevision.manifest_json, "$.structure.state") == "checked",
            )
            .limit(1)
        ) is not None:
            _finish_job(
                job, "failed",
                "Structure review did not succeed; the previous document revision was retained.",
            )
            return None
        if (
            previous and json.loads(previous.manifest_json).get("method") == "docling"
            and draft.document.manifest.get("method") != "docling"
        ):
            _finish_job(
                job, "failed",
                "Structured parsing failed; the previous document revision was retained.",
            )
            return None
        if previous and not draft.blocks and session.scalar(
            select(ContentBlock.id).where(ContentBlock.revision_id == previous.id).limit(1)
        ) is not None:
            warning = draft.warning or "No readable content was extracted."
            _finish_job(job, "failed", f"{warning} The previous document revision was retained.")
            return None
        return self.index.publish(
            session, source, draft.blocks, parser=draft.parser,
            warning=draft.warning, document=draft.document,
        ).id

    def _process(self, job: ProcessingJob, token: str, lease_lost: Event) -> None:
        job_id = job.id
        layout_started = False
        try:
            with session_scope(self.sessions) as session:
                source = session.get(Source, job.source_id)
                if source is None:
                    return
                kind, source_id = job.kind, source.id
                asset = session.get(Asset, source.asset_id) if source.asset_id else None
                if kind == "parse_asset":
                    if not asset:
                        raise ValueError("Original file is unavailable")
                    path, media_type, file_name = self.assets.download(asset.id)
                    asset_id = asset.id
                    head = session.get(SourceIndexHead, source_id)
                    asset_head = head.revision_id if head else None
                elif kind == "digest":
                    if not digest.is_current(session, source, job.revision_id):
                        if stale := self._publication_job(session, job_id, token):
                            live = session.get(Source, source_id, populate_existing=True)
                            current = live is not None and digest.is_current(
                                session, live, stale.revision_id,
                            )
                            _finish_skipped(stale, current=current)
                        return
                    image_path = (
                        self.assets.download(asset.id)[0]
                        if asset and asset.media_type in digest.VISION_TYPES
                        else None
                    )
                    request = digest.prepare(
                        session, source, job.revision_id, asset_path=image_path
                    )
                elif kind == "extract_assertions":
                    source_title, source_content = source.title, source.content
                    source_hash = source.content_hash
                    current_analysis = (
                        source.trashed_at is None
                        and job.dedupe_key == analysis_job_key(source.id, source_hash)
                    )
                elif kind == "measure_recording":
                    recording_id = job.dedupe_key.split(":")[1]
                    recording = session.get(RecordingSession, recording_id)
                    if recording is None or recording.status != "completed":
                        raise ValueError("Completed recording is unavailable")
                    recording_file, recording_size = recording.file_name, recording.byte_size
                elif kind == "summarize":
                    revision_id = job.revision_id
                    model_id = job.model_id
                    source_title = source.title
                    file_name = asset.original_name if asset else None
                    pdf_path = (
                        self.assets.download(asset.id)[0]
                        if asset and asset.media_type == "application/pdf"
                        else None
                    )
                    blocks = list(
                        session.scalars(
                            select(ContentBlock)
                            .where(ContentBlock.revision_id == revision_id)
                            .order_by(ContentBlock.ordinal)
                        )
                    )
                    revision = session.get(SourceRevision, revision_id) if revision_id else None
                    manifest = json.loads(revision.manifest_json) if revision else {}
                else:
                    head = session.get(SourceIndexHead, source_id)
                    revision_id = job.revision_id or (head.revision_id if head else None)
                    model_id = job.model_id
                    blocks = list(
                        session.scalars(
                            select(ContentBlock)
                            .where(ContentBlock.revision_id == revision_id, *embeddable())
                            .order_by(ContentBlock.ordinal)
                        )
                    )
            if kind == "parse_asset":
                # Metadata and user context are retained, but not indexed as file evidence.
                initial = read_initial_asset(
                    path, media_type, self.assets.ocr_provider, file_name=file_name,
                )
                document, warning = initial.document, initial.warning
                parser = ASSET_PARSER
                if initial.asset_format == "pdf":
                    draft = self._stage_reading(
                        document, job_id, token, parser=parser, warning=warning,
                    )
                    with session_scope(self.sessions) as session:
                        job = self._publication_job(session, job_id, token)
                        if job is None:
                            return
                        asset_head = self._publish_reading(
                            session, job, draft, asset_id=asset_id, expected_head=asset_head,
                            initial=True,
                        )
                        if asset_head is None:
                            return
                    layout_started = True
                    if not self.document_parser:
                        raise DoclingError("The offline layout parser is unavailable")
                    result = (
                        self.document_parser.parse(
                            path,
                            stopping=lambda: self.stopping.is_set() or lease_lost.is_set(),
                            reviser=self.structure_reviser,
                            source_id=source_id,
                        )
                        if isinstance(self.document_parser, DoclingParser)
                        else self.document_parser.parse(path)
                    )
                    structured = (
                        result if isinstance(result, ParsedDocument) else ParsedDocument(result)
                    )
                    if structured.manifest.get("conversionStatus") in {"failure", "skipped"}:
                        raise DoclingError("The offline layout parser could not convert this PDF")
                    if not any(
                        b.kind not in {"heading", "figure"} for b in structured.elements
                    ):
                        raise DoclingError("The offline layout parser returned no readable content")
                    extras = reconcile_fallback(structured, document)
                    for block in extras:
                        block.parent = None
                    # Retain page order and rebase parents after inserting fallback pages.
                    indexed = list(enumerate(structured.elements + extras))
                    if extras:
                        indexed.sort(
                            key=lambda pair: (pair[1].anchor.get("page") or 0, pair[0])
                        )
                    positions = {old: new for new, (old, _) in enumerate(indexed)}
                    for new, (_, block) in enumerate(indexed):
                        parent = (
                            positions.get(block.parent) if block.parent is not None else None
                        )
                        block.parent = parent if parent is not None and parent < new else None
                    structured.elements = [block for _, block in indexed]
                    document = structured
                    parser = self.document_parser.version
                    limitations = []
                    if structured.manifest.get("conversionStatus") not in {
                        None,
                        "unknown",
                        "success",
                    }:
                        limitations.append("Some PDF regions could not be parsed.")
                    extraction = structured.manifest.get("extraction") or {}
                    for problem in extraction.get("warnings") or []:
                        # Faithfulness problems, apart from how the structure was checked.
                        limitations.append(str(problem.get("message") or ""))
                    if structured.manifest.get("missingImages") and not extraction:
                        limitations.append("Some figure images could not be rendered.")
                    if structured.manifest.get("metadataWarning"):
                        limitations.append(str(structured.manifest["metadataWarning"]))
                    if structured.manifest.get("structureWarning"):
                        limitations.append(str(structured.manifest["structureWarning"]))
                    if extras:
                        limitations.append(
                            "Missing pages were retained using text extraction; "
                            "their layout is uncertain."
                        )
                    warning = " ".join(limitations) or None
                if document.manifest.get("schema") != 2:
                    # A schema-2 document was organized by its plan; nothing re-decides it.
                    organize_document(document)
                draft = self._stage_reading(document, job_id, token, parser=parser, warning=warning)
            elif kind == "embed" and self.index.embedder:
                if model_id != self.index.embedder.model_id:
                    raise ValueError("Embedding model changed; job must retain its model identity")
                vectors = []
                for offset in range(0, len(blocks), 16):
                    if self.stopping.is_set():
                        raise RuntimeError("Worker is stopping")
                    batch = blocks[offset : offset + 16]
                    encoded = self.index.embedder.encode(
                        [
                            " / ".join(json.loads(b.heading_path_json)) + "\n" + b.content
                            for b in batch
                        ]
                    )
                    if len(encoded) != len(batch):
                        raise ValueError("Embedding provider returned an invalid batch")
                    for block, vector in zip(batch, encoded, strict=True):
                        if (
                            not vector
                            or len(vector) > 4096
                            or not all(math.isfinite(v) for v in vector)
                        ):
                            raise ValueError("Embedding provider returned an invalid vector")
                        vectors.append((block.id, vector))
            elif kind == "summarize":
                facts = papers.read_paper(
                    source_title, blocks, papers.pdf_facts(pdf_path) if pdf_path else None,
                    manifest=manifest,
                )
                paper_vector = None
                embedder = self.index.embedder
                if embedder and model_id == embedder.model_id and papers.paper_text(facts):
                    paper_vector = embedder.encode([papers.paper_text(facts)])[0]
                    if not paper_vector or not all(math.isfinite(v) for v in paper_vector):
                        raise ValueError("Embedding provider returned an invalid vector")
            elif kind == "digest":
                result = self.digest_writer.write(request) if self.digest_writer else None
            elif kind == "extract_assertions":
                extraction = None
                if current_analysis:
                    extractor = self.assets.knowledge_service.extractor
                    if extractor is None:
                        raise AnalysisNeedsModel()
                    extraction = extractor.extract(source_title, source_content)
            elif kind == "measure_recording":
                if self.recordings_dir is None:
                    raise ValueError("Recording storage is unavailable")
                path, _, _ = RecordingService(
                    self.sessions, self.recordings_dir, self.assets.storage_budget
                ).download(recording_id)
                measured_ms = audio_duration_ms(path, stopping=self.stopping.is_set)
            else:
                raise ValueError("Processing provider is not configured")

            with session_scope(self.sessions) as session:
                job = self._publication_job(session, job_id, token)
                if job is None:
                    return
                source = session.get(Source, source_id, populate_existing=True)
                if kind == "parse_asset":
                    if self._publish_reading(
                        session, job, draft, asset_id=asset_id, expected_head=asset_head,
                    ) is None:
                        return
                elif kind == "digest":
                    # The head can move while the model writes. Recheck under the lease.
                    summary = digest.publish(session, source, request, result)
                    if result is not None and summary is None:
                        _finish_job(job, "cancelled")
                        return
                elif kind == "extract_assertions":
                    if not current_analysis:
                        current = (
                            source is not None and source.trashed_at is None
                            and job.dedupe_key == analysis_job_key(source_id, source.content_hash)
                        )
                        _finish_skipped(job, current=current)
                        return
                    if (
                        extraction is None or source.trashed_at is not None
                        or source.content_hash != source_hash
                    ):
                        _finish_job(job, "cancelled")
                        return
                    self.assets.knowledge_service.replace_source_analysis(
                        session, source, extraction
                    )
                elif kind == "measure_recording":
                    recording = session.get(RecordingSession, recording_id)
                    if (
                        recording is not None and recording.status == "completed"
                        and recording.file_name == recording_file
                        and recording.byte_size == recording_size
                    ):
                        recording.audio_duration_ms = measured_ms
                        recording.updated_at = utc_now()
                elif kind == "summarize":
                    head = session.get(SourceIndexHead, source_id)
                    if (
                        source.trashed_at is not None
                        or head is None or head.revision_id != revision_id
                    ):
                        # Read again since: the card describes the revision the reader shows.
                        _finish_job(job)
                        return
                    papers.publish(
                        session,
                        source,
                        revision_id,
                        facts,
                        file_name=file_name,
                        model=model_id if paper_vector is not None else None,
                        vector=paper_vector,
                    )
                else:
                    vector_index.store(
                        session,
                        source_id=source_id,
                        revision_id=revision_id,
                        model=model_id,
                        vectors=vectors,
                    )
                    for block_id, vector in vectors:
                        existing = session.scalar(
                            select(BlockEmbedding).where(
                                BlockEmbedding.block_id == block_id,
                                BlockEmbedding.model == self.index.embedder.model_id,
                            )
                        )
                        if existing is None:
                            session.add(
                                BlockEmbedding(
                                    id=new_id("emb"),
                                    block_id=block_id,
                                    model=self.index.embedder.model_id,
                                    dimensions=len(vector),
                                    # The vector itself lives in vector_index.
                                    vector_json="",
                                )
                            )
                _finish_job(job)
        except Exception as error:
            if layout_started and self.stopping.is_set():
                # Shutdown is resumable: the next worker reclaims this lease on expiry.
                return
            # Do not return model errors, local paths, or credentials to API clients.
            logger.warning("Knowledge job %s failed (%s)", job_id, type(error).__name__)
            with session_scope(self.sessions) as session:
                job = session.get(ProcessingJob, job_id)
                if job and job.state == "running" and job.lease_token == token:
                    job.state = "failed" if layout_started or job.attempts >= 3 else "queued"
                    job.error = (
                        # The gateway's own words: which provider, and what to do about it.
                        f"The model could not write the summary: {error}"
                        if isinstance(error, digest.DigestError)
                        else f"The model could not write the summary ({type(error).__name__})."
                        if job.kind == "digest"
                        else f"Processing failed ({type(error).__name__}). Original preserved."
                    )
                    if job.kind == "extract_assertions":
                        if isinstance(error, AnalysisNeedsModel):
                            job.state, job.error = "needs_model", str(error)
                        else:
                            job.state, job.error = "failed", "Analysis could not extract claims."
                    if layout_started:
                        reason = (
                            str(error) if isinstance(error, DoclingError)
                            else "the time budget was exceeded" if isinstance(error, TimeoutError)
                            else type(error).__name__
                        )
                        job.error = (
                            f"Layout parsing failed: {reason}. "
                            "The previous document revision was retained. "
                            "Try again to retry layout."
                        )
                    job.available_at = utc_now() + timedelta(seconds=5 * 2**job.attempts)
                    job.lease_token, job.lease_until = None, None
                    job.updated_at = utc_now()

        finally:
            self.assets.release_staged(job_id, token)

    def run_once(self, ai: bool | None = None) -> bool:
        claimed = self.claim(ai)
        if claimed:
            self.process(*claimed)
            return True
        if ai is not False and self._distill_key_results():
            return True
        return ai is not True and key_result_index.backfill_vectors(
            self.sessions, self.index.embedder,
        )

    def _distill_key_results(self) -> bool:
        gateway = self.assets.knowledge_service.models
        with session_scope(self.sessions) as session:
            job, interrupted = key_results.claim(
                session, configured=bool(gateway and gateway.for_role("analysis")), lease=JOB_LEASE,
            )
            timed_out = [
                (expired, session.get(KnowledgeBaseRecord, expired.knowledge_base_id).title)
                for expired in interrupted
            ]
        for expired, title in timed_out:
            key_result_worker.report_interrupted(self.activity, expired, title)
        if job is None:
            return False

        def renew() -> bool:
            with session_scope(self.sessions) as session:
                now = utc_now()
                return bool(session.execute(
                    update(KeyResultJob).where(key_results.owned(job, now, JOB_LEASE))
                    .values(updated_at=now)
                ).rowcount)

        with _keep_lease(renew) as lease_lost:
            key_result_worker.process(
                self.sessions, self.activity, job, gateway, JOB_LEASE,
                lambda: self.stopping.is_set() or lease_lost.is_set(),
                self.index.embedder,
            )
        return True

    async def _pause(self, seconds: float) -> None:
        """Sleep, but wake promptly when the worker is asked to stop."""
        remaining = seconds
        while remaining > 0 and not self.stopping.is_set():
            step = min(POLL_STEP_SECONDS, remaining)
            await asyncio.sleep(step)
            remaining -= step

    async def run(self) -> None:
        await asyncio.gather(self._lane(ai=False), self._lane(ai=True))

    async def _lane(self, *, ai: bool) -> None:
        failures = 0
        while not self.stopping.is_set():
            try:
                if not ai:
                    await asyncio.to_thread(self.index.backfill, 10)
                processed = await asyncio.to_thread(self.run_once, ai)
                if failures:
                    logger.warning("Knowledge worker recovered after %d failed attempts", failures)
                    failures = 0
                if not processed:
                    await self._pause(IDLE_POLL_SECONDS)
            except asyncio.CancelledError:
                raise
            except Exception as error:
                # A locked or unavailable database must not become a hot loop or
                # flood backend.log: back off exponentially and log sparingly.
                failures += 1
                if failures == 1 or failures % FAILURE_LOG_EVERY == 0:
                    logger.warning(
                        "Knowledge worker unavailable (%s); attempt %d, retrying",
                        type(error).__name__,
                        failures,
                    )
                await self._pause(retry_delay_seconds(failures))
