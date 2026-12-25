"""Derived Home fields. Passage and checked-sentence indexes retain their existing owners."""

from __future__ import annotations

import json
import logging
import re
import unicodedata
from array import array
from collections import Counter, defaultdict
from collections.abc import Iterator, Sequence
from dataclasses import dataclass
from itertools import batched, count

from markdown_it import MarkdownIt
from sqlalchemy import and_, func, select, text
from sqlalchemy.orm import Session, aliased

from gunther import artifact_workspace as studio
from gunther.artifact_conversations import ArtifactConversations
from gunther.artifact_plans import project_studio_work_summary
from gunther.artifact_read import (
    ArtifactIntegrityError,
    _creation_provenance,
    _verified_payload,
    live_artifact_message,
)
from gunther.content import search_tokens
from gunther.database import Base
from gunther.migrations import (
    HOME_CONVERSATION,
    HOME_LINEAGE,
    _create_home_search_index,
    home_search_purge_sql,
    home_search_schema_complete,
)
from gunther.models import (
    Artifact,
    ArtifactConversation,
    ArtifactMessage,
    KeyResultJob,
    KnowledgeBaseRecord,
    KnowledgeProposal,
    KnowledgeSession,
    KnowledgeUnit,
    KnowledgeUnitRevision,
    NotebookNote,
    SessionMessage,
    Source,
)
from gunther.outputs import document_units, layout_of
from gunther.schemas import HomeMatchSegmentOut, OutputProvenanceOut
from gunther.service_records import _timestamp
from gunther.slide_scene import visible_markdown

logger = logging.getLogger(__name__)

# Use the same batch size as the Key Results migration. A chat may have many more
# fields than there are entities in a batch, so stream and batch its fields too.
BATCH = 100
# Keep an interactive search to a few normal batches even on a cold upgrade.
SYNC_PER_SEARCH = 256
VISIBLE_ROLES = ("user", "assistant")


def ensure_schema(session: Session) -> None:
    """Bare metadata.create_all databases lack migrations. Reuse the same installer."""
    connection = session.connection()
    if home_search_schema_complete(connection):
        return
    # SQLite's legacy driver may otherwise autocommit the first DDL, or commit a
    # standalone SAVEPOINT on release. Keep installation inside the caller's rollback.
    if not connection.connection.driver_connection.in_transaction:
        connection.exec_driver_sql("BEGIN IMMEDIATE")
    with connection.begin_nested():
        if not home_search_schema_complete(connection):
            _create_home_search_index(connection, Base.metadata)


def fold(value: str | None) -> str:
    """One Unicode comparison key for titles, lexical tokens and original-text excerpts."""
    if not isinstance(value, str) or not value:
        return ""
    if value.isascii():
        return value.casefold()
    return "".join(
        char for char in unicodedata.normalize("NFKD", value).casefold()
        if not unicodedata.combining(char)
    )


def saved_answers():
    """The head of each trusted answer still awaiting migration to Key Results."""
    migrated = select(KeyResultJob.id).where(
        KeyResultJob.origin_kind == "saved_answer",
        KeyResultJob.origin_id == KnowledgeUnit.id,
        KeyResultJob.knowledge_base_id == KnowledgeUnit.knowledge_base_id,
        KeyResultJob.state == "done",
    ).exists()
    revision = aliased(KnowledgeUnitRevision)
    revisions = select(revision.id).where(
        revision.unit_id == KnowledgeUnit.id,
    ).correlate(KnowledgeUnit)
    head = revisions.where(revision.id == KnowledgeUnit.head_revision_id).scalar_subquery()
    latest = revisions.order_by(revision.revision_number.desc()).limit(1).scalar_subquery()
    return (
        select(KnowledgeUnit, KnowledgeUnitRevision, KnowledgeProposal)
        .select_from(KnowledgeUnit)
        .join(KnowledgeUnitRevision, KnowledgeUnitRevision.id == func.coalesce(head, latest))
        .join(KnowledgeProposal, and_(
            KnowledgeProposal.id == KnowledgeUnitRevision.source_proposal_id,
            KnowledgeProposal.knowledge_base_id == KnowledgeUnit.knowledge_base_id,
        ))
        .where(KnowledgeUnit.status == "trusted", ~migrated)
    )


def artifact_heads():
    """Select the live head before filtering on its title, integrity or creation date."""
    newer = aliased(Artifact)
    return select(Artifact).where(
        Artifact.trashed_at.is_(None),
        ~select(newer.id).where(
            newer.workspace_id == Artifact.workspace_id,
            newer.knowledge_base_id == Artifact.knowledge_base_id,
            newer.lineage_id == Artifact.lineage_id,
            newer.trashed_at.is_(None),
            newer.version_number > Artifact.version_number,
        ).exists(),
    )


def conversations():
    return select(ArtifactConversation).where(
        ArtifactConversation.trashed_at.is_(None), ArtifactConversation.archived.is_(False),
    )


@dataclass(frozen=True)
class Plan:
    id: str
    type_id: str
    title: str
    brief: str
    at: str
    status: str

    @property
    def text(self) -> str:
        return f"{self.title}\n{self.brief}".strip()


def unsaved_plans(session: Session, row: ArtifactConversation) -> Iterator[Plan]:
    # Reconcile on the decoded copy only. Never settle an attempt or recover a conversation.
    workspace, brief = ArtifactConversations._load_workspace(row)
    ArtifactConversations._reconcile_plan_publications(session, row, workspace)
    for work in workspace.works:
        if work.version_id:
            continue
        summary = project_studio_work_summary(work, brief, updated_at=_timestamp(row.updated_at))
        description = studio.render_brief(brief, work)
        if work.plan and work.plan.proposal:
            description = f"{description}\n{work.plan.proposal.summary}".strip()
        yield Plan(
            summary.plan_id or work.key, summary.type, summary.title, description,
            summary.updated_at, summary.status,
        )


_MARKDOWN = MarkdownIt().enable("table")


def _readable_content(artifact: Artifact) -> str:
    """Output formats store Markdown with hidden layout, design and scene records."""
    content = artifact.content
    if artifact.kind == "slides":
        content = "\n\n".join(
            visible_markdown(layout_of(unit.text)[1])
            for unit in document_units(content, artifact.kind)
        )
    lines = []
    for token in _MARKDOWN.parse(content):
        if token.type == "inline":
            lines.append("".join(
                " " if child.type in {"softbreak", "hardbreak"} else child.content
                for child in token.children or () if child.type != "html_inline"
            ))
        elif token.type in {"code_block", "fence"}:
            lines.append(token.content)
    return "\n".join(lines).strip()


def verified_output(session: Session, artifact: Artifact) -> tuple[str, str | None, str | None]:
    _, provenance, saved = _verified_payload(session, artifact)
    plan_id = None
    if isinstance(provenance, OutputProvenanceOut):
        provenance = _creation_provenance(session, artifact, provenance, saved)
        if provenance.creation_plan:
            plan_id = provenance.creation_plan.plan_id
    return _readable_content(artifact), saved.get("conversation_id"), plan_id


def _output_fields(session: Session, ids: list[str]) -> Iterator[tuple[str, str, str, str]]:
    lineages = [key.removeprefix(HOME_LINEAGE) for key in ids if key.startswith(HOME_LINEAGE)]
    conversation_ids = [
        key.removeprefix(HOME_CONVERSATION) for key in ids if key.startswith(HOME_CONVERSATION)
    ]
    versions = artifact_heads().where(Artifact.lineage_id.in_(lineages))
    for artifact in session.scalars(versions.execution_options(yield_per=1)):
        try:
            body, _, _ = verified_output(session, artifact)
        except (ArtifactIntegrityError, ValueError):
            logger.warning("Skipping unverifiable output %s", artifact.id, exc_info=True)
            continue
        yield HOME_LINEAGE + artifact.lineage_id, artifact.id, "title", artifact.title
        yield HOME_LINEAGE + artifact.lineage_id, artifact.id, "body", body
    active = conversations().where(ArtifactConversation.id.in_(conversation_ids))
    for row in session.scalars(active.execution_options(yield_per=1)):
        yield HOME_CONVERSATION + row.id, "", "title", row.title
        try:
            for plan in unsaved_plans(session, row):
                yield HOME_CONVERSATION + row.id, plan.id, "plan", plan.text
        except (ArtifactIntegrityError, ValueError):
            logger.warning("Skipping unreadable plans for %s", row.id, exc_info=True)
    for owner, message_id, body in session.execute(
        select(ArtifactMessage.conversation_id, ArtifactMessage.id, ArtifactMessage.text)
        .where(
            ArtifactMessage.conversation_id.in_(active.with_only_columns(ArtifactConversation.id)),
            ArtifactMessage.role.in_(VISIBLE_ROLES), live_artifact_message(),
        ).execution_options(yield_per=BATCH)
    ):
        yield HOME_CONVERSATION + owner, message_id, "body", body


def _fields(
    session: Session, kind: str, ids: list[str],
) -> Iterator[tuple[str, str, str, str]]:
    if kind == "library":
        for base in session.scalars(select(KnowledgeBaseRecord).where(
            KnowledgeBaseRecord.id.in_(ids), KnowledgeBaseRecord.trashed_at.is_(None),
        )):
            yield base.id, "", "title", base.title
            yield base.id, "", "summary", library_text(base)
    elif kind == "source":
        for source_id, title in session.execute(
            select(Source.id, Source.title).where(Source.id.in_(ids), Source.trashed_at.is_(None))
        ):
            yield source_id, "", "title", title
    elif kind == "note":
        for note in session.scalars(select(NotebookNote).where(
            NotebookNote.id.in_(ids), NotebookNote.trashed_at.is_(None),
            NotebookNote.status != "archived",
        )):
            yield note.id, "", "title", note.title
            yield note.id, "", "body", note.content
    elif kind == "chat":
        chats = select(KnowledgeSession).where(
            KnowledgeSession.id.in_(ids), KnowledgeSession.archived.is_(False),
        )
        for chat in session.scalars(chats):
            yield chat.id, "", "title", chat.title
            # Paired-device searches can read this summary but never the turn index.
            yield chat.id, "", "summary", chat.summary
        for owner, message_id, body in session.execute(
            select(SessionMessage.session_id, SessionMessage.id, SessionMessage.content).where(
                SessionMessage.session_id.in_(chats.with_only_columns(KnowledgeSession.id)),
                SessionMessage.role.in_(VISIBLE_ROLES),
            ).execution_options(yield_per=BATCH)
        ):
            yield owner, message_id, "body", body
    elif kind == "output":
        yield from _output_fields(session, ids)
    elif kind == "saved_answer":
        for unit, revision, _ in session.execute(saved_answers().where(KnowledgeUnit.id.in_(ids))):
            yield unit.id, "", "title", unit.title
            yield unit.id, revision.id, "body", revision.content


def library_text(base: KnowledgeBaseRecord) -> str:
    return "\n".join(filter(None, (base.description, base.question)))


def sync_dirty(session: Session, max_entities: int | None = None) -> int:
    """Replace fields and acknowledge their markers in the caller's transaction."""
    session.flush()
    ensure_schema(session)
    processed = 0
    while max_entities is None or processed < max_entities:
        size = BATCH if max_entities is None else min(BATCH, max_entities - processed)
        dirty = session.execute(text(
            "SELECT kind, entity_id FROM home_search_dirty ORDER BY rowid LIMIT :size"
        ), {"size": size}).all()
        if not dirty:
            break
        groups = defaultdict(list)
        for kind, entity_id in dirty:
            groups[kind].append(entity_id)
        for kind, ids in groups.items():
            params = {"kind": kind, "ids": json.dumps(ids)}
            predicate = "kind=:kind AND entity_id IN (SELECT value FROM json_each(:ids))"
            # The first delete holds SQLite's writer lock through tokenization, rowid
            # allocation in both tables and marker acknowledgement.
            for statement in home_search_purge_sql(predicate):
                session.execute(text(statement), params)
            rowids = count(session.scalar(text(
                "SELECT coalesce(max(fts_rowid), 0) + 1 FROM home_search_rows"
            )))
            fields = (
                dict(
                    rowid=next(rowids), kind=kind, owner=owner, sub=sub, field=field, tokens=tokens,
                )
                for owner, sub, field, value in _fields(session, kind, ids)
                if (tokens := " ".join(search_tokens(fold(value))))
            )
            for batch in batched(fields, BATCH):
                session.execute(text(
                    "INSERT INTO home_search_rows(fts_rowid,kind,entity_id,sub_id,field) "
                    "VALUES (:rowid,:kind,:owner,:sub,:field)"
                ), list(batch))
                session.execute(text(
                    "INSERT INTO home_search_fts(rowid,kind,entity_id,sub_id,field,tokens) "
                    "VALUES (:rowid,:kind,:owner,:sub,:field,:tokens)"
                ), list(batch))
            session.execute(text(f"DELETE FROM home_search_dirty WHERE {predicate}"), params)
        processed += len(dirty)
    return processed


def _term_spans(value: str, terms: Sequence[str]) -> Iterator[tuple[int, int, str]]:
    """Map tokens back into the folded text, including joined hyphens."""
    wanted = set(terms)
    for word in re.finditer(r"\w+(?:[-–—]\w+)*", value):
        matched = wanted.intersection(search_tokens(word[0]))
        if not matched:
            continue
        offsets = [
            word.start() + index
            for index, char in enumerate(word[0]) if char not in "-–—"
        ]
        folded = word[0].translate(str.maketrans("", "", "-–—"))
        for term in matched:
            pos = folded.find(term)
            while pos != -1:
                yield offsets[pos], offsets[pos + len(term) - 1] + 1, term
                pos = folded.find(term, pos + 1)


def build_match_segments(
    text: str, query: str, terms: Sequence[str], *, semantic_only: bool, max_chars: int = 220,
) -> list[HomeMatchSegmentOut]:
    """Window the original text around a literal phrase or the most distinct query terms."""
    value = text.strip()
    phrase = fold(query.strip())
    if not value or max_chars <= 0:
        return []
    spans = []
    if not semantic_only:
        folded = fold(value)
        if phrase:
            spans = [(m.start(), m.end(), phrase)
                     for m in re.finditer(re.escape(phrase), folded)]
        if not spans and terms:
            spans = sorted(_term_spans(folded, [fold(term) for term in terms]))
        if spans and not value.isascii():
            # A single glyph may expand to several letters. Include any combining
            # marks following the last matched letter in the highlighted original.
            offsets = array("I", (i for i, char in enumerate(value) for _ in fold(char)))
            offsets.append(len(value))
            spans = [
                (offsets[a], max(offsets[b], offsets[b - 1] + 1), term)
                for a, b, term in spans
            ]

    # Omission marks count against the display budget. Reserve both while centering
    # the window, then give the space back at either end of the original text.
    elide = len(value) > max_chars and max_chars > 2
    width = max_chars - 2 if elide else max_chars
    start = 0
    if spans and len(value) > width:
        counts = Counter()
        left = 0
        best = (0, 0)
        for right, (_, end, term) in enumerate(spans):
            counts[term] += 1
            while left < right and end - spans[left][0] > width:
                old = spans[left][2]
                counts[old] -= 1
                if not counts[old]:
                    del counts[old]
                left += 1
            score = (len(counts), right - left + 1)
            if score > best:
                best = score
                centered = (spans[left][0] + end - width) // 2
                start = min(len(value) - width, max(0, centered))
    stop = min(start + width, len(value))
    if elide and not start:
        stop += 1
    elif elide and stop == len(value):
        start -= 1
    segments: list[HomeMatchSegmentOut] = []

    def append(chunk: str, match: bool = False):
        if chunk:
            if segments and segments[-1].match == match:
                segments[-1].text += chunk
            else:
                segments.append(HomeMatchSegmentOut(text=chunk, match=match))

    cursor = start
    if elide and start:
        append("…")
    for left, right, _ in spans:
        if left >= stop:
            break
        if right <= cursor:
            continue
        append(value[cursor:left])
        append(value[max(left, cursor):min(right, stop)], True)
        cursor = min(right, stop)
    append(value[cursor:stop])
    if elide and stop < len(value):
        append("…")
    return segments
