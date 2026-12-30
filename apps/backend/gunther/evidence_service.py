"""Scope library evidence and provide the retrieval tools used by Ask and Outputs."""

from __future__ import annotations

import json
import re
from collections.abc import Callable, Collection, Sequence
from dataclasses import dataclass, field, replace
from typing import Any
from urllib.parse import urlsplit

from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from gunther import feed_search, key_results
from gunther.answer_runs import Stopped, check_stop
from gunther.ask_transcript import TranscriptDeps
from gunther.config import Settings
from gunther.content import includes_quote
from gunther.document_structure import evidence_eligible
from gunther.evidence import (
    CONTEXT_CHARS,
    EVIDENCE_CHARS,
    Evidence,
    KeyResultMatch,
    ReadResult,
    Tool,
    ToolFailure,
)
from gunther.evidence_reader import (
    OutlineResult,
    ResolvedFigure,
    nearby_figures,
    read_figure,
    read_passage,
    read_snapshot,
    read_targeted,
    source_outline,
)
from gunther.knowledge_index import current_reading, live_block_ids
from gunther.models import (
    Assertion,
    BlockElementMap,
    ContentBlock,
    DocumentElement,
    KnowledgeBaseRecord,
    KnowledgeBaseSource,
    Source,
    SourceIndexHead,
    SourcePaper,
    SourceRevision,
)
from gunther.schemas import ConversationCitationOut
from gunther.service_records import _id
from gunther.tools.registry import ToolContext

# Libraries at least this large also get paper-level answers (abstracts).
PAPER_OVERVIEW_MIN_SOURCES = 12


PAPER_OVERVIEWS = 4


# How much of a web page Ask reads when it reads further.
READ_PAGE_CHARS = 8000

# A search card is a short window. Targeted reads keep the complete passage.
SEARCH_WINDOW_CHARS = 600
# Keep the scope catalog within one page of context even for a large library.
SCOPE_MAP_CHARS = READ_PAGE_CHARS


@dataclass(frozen=True)
class _LibraryScope:
    """What one search of a library may read: sources, their claims, a topic's passages."""

    source_ids: list[str]
    assertions: list[Assertion]
    # Set when the question is about one topic: only these passages may be quoted.
    block_scope: list[str] | None
    topic_evidence: dict
    live: Callable[[Session], tuple[list[str], list[str] | None]] | None = None
    pins: dict[str, tuple[str | None, str | None]] = field(default_factory=dict)
    web_context: ToolContext | None = None

    def read_scope(self, session: Session) -> tuple[list[str], list[str] | None]:
        """A read may only narrow the selection the turn started with."""
        if self.live is None and not self.pins:
            return self.source_ids, self.block_scope
        sources, blocks = self.live(session) if self.live else (self.source_ids, self.block_scope)
        live_set = set(sources)
        permitted = [key for key in self.source_ids if key in live_set]
        if self.pins and permitted:
            # An eligibility check at turn open cannot bless a changed reading later in the turn.
            matched = {
                key for key, revision, digest in session.execute(
                    select(Source.id, SourceIndexHead.revision_id, Source.content_hash)
                    .outerjoin(SourceIndexHead, SourceIndexHead.source_id == Source.id)
                    .where(Source.id.in_(permitted), Source.trashed_at.is_(None))
                )
                if self.pins.get(key) == (revision, digest)
            }
            permitted = [key for key in permitted if key in matched]
        allowed = self.block_scope
        if blocks is not None:
            if allowed is None:
                allowed = list(blocks)
            else:
                block_set = set(blocks)
                allowed = [key for key in allowed if key in block_set]
        return permitted, allowed


def _around(text: str, snippet: str, limit: int = READ_PAGE_CHARS) -> str:
    """At most ``limit`` characters of a page, centred on where the search result's
    snippet is when it can be found, else from the start."""

    if len(text) <= limit:
        return text
    at = text.find(snippet[:60]) if snippet[:60].strip() else -1
    start = 0 if at < 0 else max(0, min(at - limit // 2, len(text) - limit))
    return text[start : start + limit]


class EvidenceService:
    def preload_scope_evidence(
        self, session: Session, source_ids: Sequence[str], block_ids: Sequence[str] | None,
        *, max_chars: int = 80_000,
    ) -> tuple[list[Evidence], tuple[str, TranscriptDeps] | None]:
        """Offer a whole reading or a catalog. Never advertise a partial preload as complete."""
        if not source_ids or block_ids == []:
            return [], None
        eligible = (
            select(Source.id, Source.title, Source.kind, SourcePaper.year)
            .select_from(Source)
            .join(SourceIndexHead, SourceIndexHead.source_id == Source.id)
            .join(SourceRevision, SourceRevision.id == SourceIndexHead.revision_id)
            .join(ContentBlock, ContentBlock.revision_id == SourceRevision.id)
            .outerjoin(SourcePaper, current_reading(SourcePaper))
            .where(
                Source.id.in_(source_ids), Source.trashed_at.is_(None),
                SourceRevision.source_id == Source.id, SourceRevision.state == "ready",
                func.length(func.trim(ContentBlock.content)) > 0,
                evidence_eligible(
                    ContentBlock.kind, ContentBlock.payload_json, include_headings=True,
                ),
            )
        )
        if block_ids is not None:
            eligible = eligible.where(ContentBlock.id.in_(block_ids))
        catalog = session.execute(
            eligible.add_columns(SourceRevision.id, func.sum(func.length(ContentBlock.content)))
            .group_by(Source.id, Source.title, Source.kind, SourcePaper.year, SourceRevision.id)
            .order_by(Source.id)
        ).all()
        if not catalog:
            return [], None
        # Bound the map independently of library size, even for oversized readings.
        labels = []
        room = SCOPE_MAP_CHARS
        revisions = {}
        for source_id, title, kind, year, revision_id, _ in catalog:
            label = f"{title} ({kind}{', ' + str(year) if year else ''})"
            room -= len(label) + 2
            if room < 0:
                break
            labels.append(label)
            revisions[source_id] = revision_id
        titles = ", ".join(labels)
        extra = len(catalog) - len(labels)
        if extra > 0:
            titles += f" and {extra} more"
        # Even a catalog-only opening exposes titles from these specific revisions.
        summary = f"{len(catalog)} readable sources: {titles}", TranscriptDeps(
            source_ids=frozenset(revisions), revisions=revisions, private_seen=True, uncited=True,
        )
        if sum(item[-1] for item in catalog) > max_chars:
            return [], summary
        passages = eligible.add_columns(ContentBlock).order_by(
            Source.id, ContentBlock.revision_id, ContentBlock.ordinal,
        )
        items = []
        remaining = max_chars
        for source_id, title, _, _, block in session.execute(passages):
            reading = read_snapshot([block], limit=remaining + 1)
            remaining -= len(reading.text)
            if (
                remaining < 0 or not reading.spans
                or reading.spans[-1]["end"] < len(block.content)
            ):
                return [], summary
            citation = ConversationCitationOut(
                id=_id("cit"), source_id=source_id, source_title=title,
                quote=block.content, locator=block.locator, status="provisional", confidence=0,
                source_revision_id=block.revision_id, block_id=block.id,
                anchor=json.loads(block.anchor_json), support_text=reading.text,
                support_spans=reading.spans,
            )
            citation.figures = nearby_figures(session, citation, allowed_block_ids=block_ids)
            items.append(Evidence(
                kind="library", title=title, text=reading.text, context=reading.text,
                locator=block.locator, status=citation.status, payload=(citation, None),
                table_rows=reading.table_rows,
            ))
        return items, summary

    @staticmethod
    def _query_terms(question: str) -> set[str]:
        stopwords = {
            "after",
            "and",
            "are",
            "about",
            "before",
            "can",
            "check",
            "checking",
            "could",
            "does",
            "evidence",
            "for",
            "from",
            "have",
            "how",
            "into",
            "most",
            "not",
            "should",
            "support",
            "supported",
            "supporting",
            "supports",
            "that",
            "the",
            "their",
            "there",
            "these",
            "them",
            "this",
            "what",
            "when",
            "where",
            "which",
            "with",
            "would",
            "why",
        }
        terms: set[str] = set()
        for token in re.findall(r"[\w]+(?:[-–—][\w]+)*", question.casefold()):
            # Keep a hyphenated concept together: “T-cell” should match “T cell”,
            # while “cell-type” must not degrade into the overly broad “cell”.
            normalized = re.sub(r"[-–—]+", " ", token).strip()
            if " " in normalized or (len(normalized) > 2 and normalized not in stopwords):
                terms.add(normalized)
        return terms

    def _rank_assertions(
        self, assertions: list[Assertion], question: str, limit: int = 5
    ) -> list[Assertion]:
        terms = self._query_terms(question)

        def assertion_text(assertion: Assertion) -> str:
            raw = " ".join(
                (
                    assertion.subject.label,
                    assertion.predicate,
                    assertion.object.label,
                    assertion.source.title,
                    *(link.fragment.content for link in assertion.evidence_links),
                )
            ).casefold()
            return re.sub(r"[^\w]+", " ", raw).strip()

        def score(assertion: Assertion) -> float:
            haystack = assertion_text(assertion)
            matches = sum(term in haystack for term in terms)
            return (
                matches * 3 + (1.2 if assertion.status == "verified" else 0) + assertion.confidence
            )

        ranked = sorted(assertions, key=score, reverse=True)
        matched = [item for item in ranked if any(term in assertion_text(item) for term in terms)]
        return matched[:limit]

    def _web_tool(self, wanted: bool) -> tuple[Tool | None, str | None]:
        """The web as a tool for one question, or why it is not offered."""

        if not self.web_search.available:
            return None, "web search is not set up (Settings → Web search)"
        if not wanted:
            return None, "the Web toggle is off for this message"

        def search_web(query: str) -> list[Evidence]:
            (_, found, error), = self.web_search_batch([query])
            if error:
                raise ToolFailure(error)
            return found

        return Tool(
            "search_web",
            "the public web, for facts outside the library",
            search_web,
            "the web",
        ), None

    def web_search_batch(
        self, queries: Sequence[str],
    ) -> list[tuple[str, list[Evidence], str | None]]:
        """Keep the reviewed order and return a result for each attempted query."""
        batch: list[tuple[str, list[Evidence], str | None]] = []
        for query in queries:
            check_stop()
            try:
                result = self.web_search.search(query)
                if result.mode in {"failed", "not_configured"}:
                    raise ToolFailure(result.message or "Web search failed.")
                found = []
                for source in result.sources:
                    host = urlsplit(source.url).netloc.removeprefix("www.")
                    text = source.snippet or source.title
                    citation = ConversationCitationOut(
                        id=_id("cit"), kind="web", url=source.url, source_id="",
                        source_title=source.title, quote=text, locator=host,
                        status="provisional", confidence=0.0,
                    )
                    found.append(Evidence(
                        kind="web", title=source.title, text=text, locator=host, url=source.url,
                        payload=(citation, None),
                    ))
                batch.append((query, found, None))
            except Stopped:
                raise
            except Exception as error:
                # A provider exception can include credentials or the full request body.
                detail = str(error) if isinstance(error, ToolFailure) else "Web search failed."
                batch.append((query, [], detail))
        return batch

    def _home_source_ids(
        self,
        session: Session,
        selected_source_ids: list[str],
        library_ids: list[str] | None,
    ) -> list[str]:
        """What a Home question may read: every live library's sources and unfiled
        captures, or only the libraries the person pointed at with ``@``."""

        live = select(KnowledgeBaseRecord.id).where(KnowledgeBaseRecord.trashed_at.is_(None))
        alive = select(Source.id).where(Source.trashed_at.is_(None))
        if library_ids:
            query = select(KnowledgeBaseSource.source_id).where(
                KnowledgeBaseSource.knowledge_base_id.in_(library_ids),
                KnowledgeBaseSource.knowledge_base_id.in_(live),
                KnowledgeBaseSource.source_id.in_(alive),
            )
        else:
            filed = select(KnowledgeBaseSource.source_id).where(
                KnowledgeBaseSource.knowledge_base_id.in_(live)
            )
            anywhere = select(KnowledgeBaseSource.source_id)
            query = select(Source.id).where(
                Source.trashed_at.is_(None),
                or_(Source.id.in_(filed), Source.id.not_in(anywhere)),
            )
        found = list(dict.fromkeys(session.scalars(query)))
        if selected_source_ids:
            chosen = set(selected_source_ids)
            return [item for item in found if item in chosen]
        return found

    def _library_scope(
        self, session: Session, source_ids: list[str], block_scope: list[str] | None = None
    ) -> _LibraryScope:
        """The claims and passages a search over these sources may use.

        ``block_scope`` limits it to the passages of one topic (see topics).
        """

        assertions = list(
            session.scalars(
                self._assertion_query()
                .order_by(Assertion.status.asc(), Assertion.confidence.desc())
                .where(Assertion.source_id.in_(source_ids))
            ).all()
        )
        topic_evidence = {}
        if block_scope is not None:
            topic_evidence = {
                (revision.source_id, block.content): block
                for block, revision in session.execute(
                    select(ContentBlock, SourceRevision)
                    .join(SourceRevision, SourceRevision.id == ContentBlock.revision_id)
                    .where(
                        ContentBlock.id.in_(block_scope),
                        ContentBlock.id.in_(live_block_ids()),
                    )
                    .order_by(ContentBlock.id)
                )
            }
        return _LibraryScope(source_ids, assertions, block_scope, topic_evidence)

    def _library_tool(
        self, scope: _LibraryScope, about: str, *, base_id: str | None = None,
    ) -> Tool:
        """Searching the library as a tool. Whoever uses it numbers what it finds."""

        def search_library(query: str) -> list[Evidence]:
            """The library's passages and claims for one search, numbered by the agent."""

            with self.sessions() as session:
                sources, blocks = scope.read_scope(session)
                if not sources or blocks == []:
                    return []
                found: list[Evidence] = []
                ranked_assertions = self._rank_assertions(scope.assertions, query)
                citations: list[ConversationCitationOut] = []
                notes: dict[str, str] = {}
                for assertion in ranked_assertions:
                    if assertion.source_id not in sources:
                        continue
                    source = assertion.source
                    if source.kind == "note" and not source.asset_id and source.id not in notes:
                        notes[source.id] = " ".join(source.content.split())
                    evidence = next(
                        (
                            item
                            for item in assertion.evidence_links
                            if item.fragment.source_id == assertion.source_id
                            and (
                                source.id not in notes
                                or includes_quote(notes[source.id], item.fragment.content)
                            )
                            and (
                                blocks is None
                                or (assertion.source_id, item.fragment.content)
                                in scope.topic_evidence
                            )
                        ),
                        None,
                    )
                    if evidence is None:
                        continue
                    if blocks is not None:
                        evidence_block = scope.topic_evidence[
                            (assertion.source_id, evidence.fragment.content)
                        ]
                        if evidence_block.id not in blocks:
                            continue
                    else:
                        evidence_block = session.scalar(
                            select(ContentBlock)
                            .join(
                                SourceIndexHead,
                                SourceIndexHead.revision_id == ContentBlock.revision_id,
                            )
                            .where(
                                SourceIndexHead.source_id == assertion.source.id,
                                ContentBlock.content == evidence.fragment.content,
                            )
                            .limit(1)
                        )
                    citation = ConversationCitationOut(
                        id=_id("cit"),
                        source_id=assertion.source.id,
                        source_title=assertion.source.title,
                        assertion_id=assertion.id,
                        quote=evidence.fragment.content,
                        locator=evidence.fragment.locator,
                        status=assertion.status,
                        confidence=assertion.confidence,
                        source_revision_id=evidence_block.revision_id if evidence_block else None,
                        block_id=evidence_block.id if evidence_block else None,
                        anchor=json.loads(evidence_block.anchor_json) if evidence_block else {},
                    )
                    citations.append(citation)

                # Original passages participate even when an extracted claim matched.
                # Competing evidence must not disappear behind an assertion-only fallback.
                seen_quotes = {(c.source_id, c.quote) for c in citations}
                for hit in self.index.retrieve(
                    session,
                    sources,
                    query,
                    block_ids=blocks,
                ):
                    if (hit.source.id, hit.block.content) in seen_quotes:
                        continue
                    seen_quotes.add((hit.source.id, hit.block.content))
                    citations.append(
                        ConversationCitationOut(
                            id=_id("cit"),
                            source_id=hit.source.id,
                            source_title=hit.source.title,
                            quote=hit.block.content,
                            locator=hit.block.locator,
                            status="provisional",
                            confidence=0.0,
                            source_revision_id=hit.block.revision_id,
                            block_id=hit.block.id,
                            anchor=json.loads(hit.block.anchor_json),
                        )
                    )

                # In a large library a broad question needs the papers, not only the few
                # passages that match best: add the abstracts of the closest papers.
                if (
                    blocks is None
                    and len(sources) >= PAPER_OVERVIEW_MIN_SOURCES
                ):
                    for paper, block in self.index.nearest_papers(
                        session,
                        sources,
                        query,
                        limit=PAPER_OVERVIEWS,
                        exclude={c.source_id for c in citations},
                    ):
                        source = session.get(Source, paper.source_id)
                        citations.append(
                            ConversationCitationOut(
                                id=_id("cit"),
                                source_id=source.id,
                                source_title=source.title,
                                quote=paper.abstract[:900],
                                locator="Abstract",
                                status="provisional",
                                confidence=0.0,
                                source_revision_id=paper.revision_id,
                                block_id=block.id if block else None,
                                anchor=json.loads(block.anchor_json) if block else {},
                            )
                        )

                by_id = {
                    block.id: block for block in session.scalars(
                        select(ContentBlock).where(
                            ContentBlock.id.in_([c.block_id for c in citations if c.block_id])
                        )
                    )
                }
                papers = {
                    (row.source_id, row.revision_id): row for row in session.scalars(
                        select(SourcePaper).join(SourceIndexHead, current_reading(SourcePaper))
                        .where(SourcePaper.source_id.in_({c.source_id for c in citations}))
                    )
                }
                for citation in citations:
                    if blocks is not None and citation.block_id not in blocks:
                        continue
                    paper = papers.get((citation.source_id, citation.source_revision_id))
                    if paper and (paper.doi or paper.arxiv_id):
                        citation.work_identifier = (
                            f"doi:{paper.doi.casefold()}"
                            if paper.doi else f"arxiv:{paper.arxiv_id}"
                        )
                    citation.figures = nearby_figures(session, citation, allowed_block_ids=blocks)
                    block = by_id.get(citation.block_id)
                    locator = citation.locator
                    if block is not None:
                        path = " / ".join(json.loads(block.heading_path_json or "[]"))
                        locator = " · ".join(filter(None, (path, block.kind, locator)))
                    found.append(
                        Evidence(
                            kind="library",
                            title=citation.source_title,
                            text=citation.quote[:SEARCH_WINDOW_CHARS],
                            locator=locator,
                            confidence=citation.confidence,
                            status=citation.status,
                            payload=(citation, None),
                        )
                    )
                return found

        def find_key_results(query: str) -> list[KeyResultMatch]:
            assert base_id is not None
            with self.sessions() as session:
                sources, blocks = scope.read_scope(session)
                return key_results.retrieve(
                    session, base_id, sorted(sources), query,
                    block_ids=blocks, embedder=self.index.embedder,
                )

        return Tool(
            "search_library",
            f"the user's library ({about}), {len(scope.source_ids)} sources. "
            "Use outline(ref) for sections and read_source(ref) for the original passage.",
            search_library,
            "your library",
            grade=True,
            key_results=find_key_results if base_id is not None else None,
        )

    def _output_search_tool(
        self, session: Session, source_ids: list[str], about: str
    ) -> Tool:
        tool = self._library_tool(self._library_scope(session, source_ids), about)

        def search(query: str) -> list[Evidence]:
            found = []
            for item in tool.run(query):
                citation, claim = item.payload
                found.append(
                    replace(
                        item,
                        payload=(citation.model_copy(update={"source_origin": "selected"}), claim),
                    )
                )
            return found

        return replace(tool, run=search)

    def _ask_inspector(self, scope: _LibraryScope) -> Callable[[Evidence], OutlineResult]:
        def inspect(item: Evidence) -> OutlineResult:
            with self.sessions() as session:
                sources, blocks = scope.read_scope(session)
                return source_outline(session, item, source_ids=sources, block_ids=blocks)

        return inspect

    def _ask_targeted_reader(self, scope: _LibraryScope) -> Callable[[Evidence, str], ReadResult]:
        def read(item: Evidence, focus: str) -> ReadResult:
            with self.sessions() as session:
                sources, blocks = scope.read_scope(session)
                return read_targeted(session, item, focus, source_ids=sources, block_ids=blocks)

        return read

    def _ask_figure_reader(self, scope: _LibraryScope):
        def look(ref: str | dict[str, Any] | Evidence) -> ResolvedFigure:
            with self.sessions() as session:
                sources, blocks = scope.read_scope(session)
                if blocks is not None:
                    # Topic access covers only figures linked to one of its allowed blocks.
                    if isinstance(ref, Evidence):
                        figures = getattr(ref.citation, "figures", ())
                        ref = figures[0] if len(figures) == 1 else ""
                    if hasattr(ref, "model_dump"):
                        ref = ref.model_dump(by_alias=True)
                    element_id = ref.get("elementId") if isinstance(ref, dict) else ref
                    visible = session.scalar(
                        select(BlockElementMap.block_id)
                        .join(ContentBlock, ContentBlock.id == BlockElementMap.block_id)
                        .join(DocumentElement, DocumentElement.id == BlockElementMap.element_id)
                        .where(
                            BlockElementMap.element_id == element_id,
                            ContentBlock.revision_id == DocumentElement.revision_id,
                            ContentBlock.id.in_(blocks),
                        ).limit(1)
                    )
                    if not visible:
                        raise ToolFailure("That figure is outside the selected passages.")
                assets = getattr(self, "asset_reader", None)
                root = getattr(self, "assets_dir", None) or getattr(
                    getattr(assets, "__self__", None), "assets_dir", None,
                )
                return read_figure(session, ref, sources, scope.pins, assets_dir=root)

        return look

    def _feed_session(self, settings: Callable[[], Settings] | None) -> Session:
        # The shared privacy projection needs live workspace settings, including saved keys.
        return self.sessions(info={"feed_settings": settings}) if settings else self.sessions()

    def _ask_reader(
        self, web_on: bool, scope: _LibraryScope | None = None,
        *, feed_group_ids: Sequence[str] | None = None, is_paired_device: bool = False,
        feed_settings: Callable[[], Settings] | None = None,
    ) -> Callable[[Evidence], str | ReadResult]:
        """An empty feed scope disables reads of prior cards. None permits all eligible feeds."""

        def read(item: Evidence) -> str | ReadResult:
            if item.kind == "feed":
                if feed_group_ids is not None and not feed_group_ids:
                    raise ToolFailure("Feeds are off for this message.")
                item_id = getattr(item.citation, "feed_item_id", None)
                if not item_id:
                    raise ToolFailure("The feed item is unavailable.")
                try:
                    with self._feed_session(feed_settings) as session:
                        result = feed_search.read_feed_item(
                            session, item_id, group_ids=feed_group_ids,
                            paired_device=is_paired_device, max_chars=CONTEXT_CHARS,
                            expected_version=item.feed_version,
                        )
                except (LookupError, ValueError, PermissionError) as exc:
                    raise ToolFailure(str(exc)) from exc
                guidance = {
                    "contentDepth": result.content_depth,
                    "truncated": result.truncated or len(result.text) > CONTEXT_CHARS,
                }
                if result.translation_note:
                    guidance["translationNote"] = result.translation_note[:EVIDENCE_CHARS]
                return ReadResult(
                    text=result.text[:CONTEXT_CHARS], locator=result.locator, guidance=guidance,
                )
            if item.kind == "library":
                with self.sessions() as session:
                    sources, blocks = scope.read_scope(session) if scope else (None, None)
                    _, snapshot = read_passage(
                        session, item, window="section", source_ids=sources, block_ids=blocks,
                    )
                return snapshot
            if item.kind == "web" and item.url:
                if not web_on:
                    raise ToolFailure("The web is off for this message")
                ctx = scope.web_context if scope else None
                if not ctx or not ctx.may_fetch_directly(item.url):
                    raise ToolFailure("Use web_fetch to request approval for this URL.")
                if self.page_reader is None:
                    raise ToolFailure("This source cannot be read further")
                from gunther.web_capture import WebCaptureError

                try:
                    text, _ = self.page_reader(item.url)
                except WebCaptureError as error:
                    raise ToolFailure(str(error)) from error
                if not text.strip():
                    raise ToolFailure("The page has no readable text")
                return _around(text, item.text)
            raise ToolFailure("This source cannot be read further")

        return read

    def _source_reader(
        self, source_ids: Collection[str] | None = None, *,
        pinned_keys: Collection[tuple[str, str, str]] = (),
    ) -> Callable[[Evidence], Evidence | None]:
        """Offer the neighboring blocks as a new Artifacts passage."""

        def read(item: Evidence) -> Evidence | None:
            with self.sessions() as session:
                citation, snapshot = read_passage(
                    session, item, window="adjacent", source_ids=source_ids, pinned_keys=pinned_keys
                )
            text = snapshot.text
            if text.strip() == citation.quote.strip():
                return None
            locator = f"{citation.locator} (with context)" if citation.locator else "with context"
            fresh = citation.model_copy(
                update={
                    "id": _id("cit"),
                    "quote": text,
                    "locator": locator,
                    "ref": None,
                    "support_text": text,
                    "support_spans": snapshot.spans,
                }
            )
            return Evidence(
                kind="library",
                title=item.title,
                text=text,
                locator=locator,
                status=item.status,
                confidence=item.confidence,
                payload=(fresh, None),
            )

        return read
