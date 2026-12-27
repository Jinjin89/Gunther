"""Read the Home desk and search the same live workspace objects."""

from __future__ import annotations

import json
import logging
from collections import Counter, defaultdict
from collections.abc import Callable, Collection, Sequence
from contextlib import suppress
from dataclasses import dataclass
from typing import TYPE_CHECKING

from pydantic import ValidationError
from sqlalchemy import (
    and_,
    case,
    column,
    func,
    inspect,
    literal,
    or_,
    select,
    table,
    text,
    union_all,
)
from sqlalchemy.exc import DataError, IntegrityError, OperationalError
from sqlalchemy.orm import Session, load_only

from gunther import home_search_index as index
from gunther import key_result_index, vector_index
from gunther.artifact_read import ArtifactIntegrityError, live_artifact_message
from gunther.content import search_tokens
from gunther.document_structure import evidence_eligible
from gunther.feeds import feeds_home_counts
from gunther.key_results import usable_links
from gunther.library_service import inbox_queries
from gunther.models import (
    Artifact,
    ArtifactMessage,
    ContentBlock,
    KeyResult,
    KeyResultEvidence,
    KnowledgeProposal,
    KnowledgeSession,
    KnowledgeUnit,
    NotebookNote,
    ProcessingJob,
    SessionMessage,
    Source,
    SourceDigest,
    SourceIndexHead,
    SourcePaper,
    SourceRevision,
    WorkspaceIdentity,
    utc_now,
)
from gunther.models import (
    ArtifactConversation as Conversation,
)
from gunther.models import (
    KnowledgeBaseRecord as Library,
)
from gunther.models import (
    KnowledgeBaseSource as Membership,
)
from gunther.output_types import OUTPUT_TYPES, output_type_for, output_type_label
from gunther.schemas import (
    HomeChatTargetOut,
    HomeFacet,
    HomeInboxSummaryOut,
    HomeItemTargetOut,
    HomeKeyResultTargetOut,
    HomeLibraryChatTargetOut,
    HomeLibraryRefOut,
    HomeLibraryTargetOut,
    HomeOutputTargetOut,
    HomeRowOut,
    HomeSavedAnswerTargetOut,
    HomeSearchHitOut,
    HomeSearchKind,
    HomeSearchMatchOut,
    HomeSearchResponseOut,
    HomeSectionIssueOut,
    HomeSummaryOut,
    KnowledgeSearchResultOut,
)
from gunther.service_records import HOME_SCOPE, _timestamp

if TYPE_CHECKING:
    from gunther.service import KnowledgeService

logger = logging.getLogger(__name__)
SECTION_LIMIT = 6
PREVIEW_CHARS = 220


def _preview(value: str) -> str:
    compact = " ".join(value.split())
    return compact if len(compact) <= PREVIEW_CHARS else compact[:PREVIEW_CHARS - 1] + "…"


def _refs(base_id: str | None, title: str | None) -> list[HomeLibraryRefOut]:
    return [HomeLibraryRefOut(id=base_id, title=title)] if base_id and title is not None else []


def _ids(values: Collection[str]):
    """Avoid a SQLite variable per candidate when computing full facet counts."""
    return select(func.json_each(json.dumps(list(values))).table_valued("value").c.value)


def _live_libraries(scope: Sequence[str] | None):
    live = select(Library.id).where(Library.trashed_at.is_(None), Library.id != HOME_SCOPE)
    return live.where(Library.id.in_(scope)) if scope is not None else live


def _source_query(scope: Sequence[str] | None):
    filed = select(Membership.source_id).where(
        Membership.knowledge_base_id.in_(_live_libraries(scope))
    )
    eligible = Source.id.in_(filed)
    if scope is None:
        eligible = or_(eligible, Source.id.not_in(select(Membership.source_id)))
    return select(Source).options(
        load_only(Source.id, Source.kind, Source.title, Source.created_at)
    ).where(Source.trashed_at.is_(None), eligible)


def _memberships(
    session: Session, source_ids: Collection[str], scope: Sequence[str] | None,
) -> dict[str, list[HomeLibraryRefOut]]:
    result = defaultdict(list)
    if source_ids:
        for source_id, base_id, title in session.execute(
            select(Membership.source_id, Library.id, Library.title)
            .join(Library, Library.id == Membership.knowledge_base_id)
            .where(
                Membership.source_id.in_(_ids(source_ids)),
                Library.id.in_(_live_libraries(scope)),
            )
            .order_by(Membership.created_at, Library.id)
        ):
            result[source_id].append(HomeLibraryRefOut(id=base_id, title=title))
    return result


def _notes(scope: Sequence[str] | None):
    visible = NotebookNote.knowledge_base_id.in_(_live_libraries(scope))
    if scope is None:
        visible = or_(visible, NotebookNote.knowledge_base_id.is_(None))
    return (
        select(NotebookNote, Library.title)
        .outerjoin(Library, Library.id == NotebookNote.knowledge_base_id)
        .where(NotebookNote.trashed_at.is_(None), NotebookNote.status != "archived", visible)
    )


def _note_row(note: NotebookNote, library: str | None) -> HomeRowOut:
    return HomeRowOut(
        kind="capture", id=note.id, title=note.title, at=_timestamp(note.updated_at),
        preview=_preview(note.content), preview_kind="excerpt", source_kind="note",
        libraries=_refs(note.knowledge_base_id, library), detail="Note",
        target=HomeItemTargetOut(item_type="note", id=note.id),
    )


def _source_previews(
    session: Session, source_ids: Collection[str],
) -> dict[str, tuple[str, str]]:
    """Read just the display page's current digests, abstracts and first body passages."""
    if not source_ids:
        return {}
    head = SourceIndexHead
    first = (
        select(ContentBlock.content).where(
            ContentBlock.revision_id == head.revision_id,
            evidence_eligible(ContentBlock.kind, ContentBlock.payload_json),
            func.trim(ContentBlock.content) != "",
        ).order_by(ContentBlock.ordinal).limit(1).scalar_subquery()
    )
    query = (
        select(head.source_id, SourceDigest.overview, SourcePaper.abstract, first)
        .join(SourceRevision, and_(
            SourceRevision.id == head.revision_id, SourceRevision.source_id == head.source_id,
        ))
        .outerjoin(SourceDigest, and_(
            SourceDigest.source_id == head.source_id, SourceDigest.revision_id == head.revision_id,
        ))
        .outerjoin(SourcePaper, and_(
            SourcePaper.source_id == head.source_id, SourcePaper.revision_id == head.revision_id,
        ))
        .where(head.source_id.in_(source_ids))
    )
    previews = {source_id: ("Processing…", "status") for source_id in source_ids}
    for source_id, overview, abstract, passage in session.execute(query):
        if overview and overview.strip():
            previews[source_id] = _preview(overview), "summary"
        elif excerpt := (abstract or "").strip() or passage:
            previews[source_id] = _preview(excerpt), "excerpt"
        else:
            previews[source_id] = "No readable passages", "status"
    return previews


def _source_row(
    source: Source, libraries: list[HomeLibraryRefOut], preview: tuple[str, str],
) -> HomeRowOut:
    return HomeRowOut(
        kind="capture", id=source.id, title=source.title, at=_timestamp(source.created_at),
        preview=preview[0], preview_kind=preview[1], source_kind=source.kind,
        libraries=libraries, detail=source.kind.capitalize(),
        target=HomeItemTargetOut(item_type="source", id=source.id),
    )


def _recent(rows: list[HomeRowOut]) -> list[HomeRowOut]:
    return sorted(rows, key=lambda r: (r.at, r.id), reverse=True)[:SECTION_LIMIT]


def _captures(session: Session) -> list[HomeRowOut]:
    sources = session.scalars(_source_query(None).order_by(
        Source.created_at.desc(), Source.id.desc(),
    ).limit(SECTION_LIMIT)).all()
    ids = [s.id for s in sources]
    libraries = _memberships(session, ids, None)
    previews = _source_previews(session, ids)
    rows = [_source_row(s, libraries[s.id], previews[s.id]) for s in sources]
    notes = _notes(None).where(NotebookNote.promoted_source_id.is_(None)).order_by(
        NotebookNote.updated_at.desc(), NotebookNote.id.desc(),
    ).limit(SECTION_LIMIT)
    rows.extend(_note_row(note, title) for note, title in session.execute(notes))
    return _recent(rows)


def _chat_query(scope: Sequence[str] | None, *, paired: bool = False):
    visible = KnowledgeSession.knowledge_base_id.in_(_live_libraries(scope))
    if scope is None and not paired:
        visible = or_(visible, KnowledgeSession.knowledge_base_id == HOME_SCOPE)
    return (
        select(KnowledgeSession, Library.title)
        .outerjoin(Library, Library.id == KnowledgeSession.knowledge_base_id)
        .where(KnowledgeSession.archived.is_(False), visible)
    )


def _chat_row(
    chat: KnowledgeSession, library: str | None, message: SessionMessage | None = None,
) -> HomeRowOut:
    home = chat.knowledge_base_id == HOME_SCOPE
    return HomeRowOut(
        kind="chat", id=chat.id, title=chat.title, detail="Chat", meta="Unfiled" if home else None,
        preview=_preview(message.content if message else chat.summary),
        preview_kind="excerpt" if message else "summary",
        at=_timestamp(message.created_at if message else chat.updated_at),
        libraries=_refs(chat.knowledge_base_id, library),
        target=(
            HomeChatTargetOut(session_id=chat.id, message_id=message.id if message else None)
            if home else HomeLibraryChatTargetOut(
                library_id=chat.knowledge_base_id, session_id=chat.id,
                answer_id=message.id if message and message.role == "assistant" else None,
            )
        ),
    )


def _optional_json(raw: str, expected: type):
    try:
        value = json.loads(raw)
    except (ValueError, TypeError, RecursionError):
        return expected()
    return value if isinstance(value, expected) else expected()


def _annotate_chat(row: HomeRowOut, context_json: str, citations_json: str) -> None:
    context = _optional_json(context_json, dict)
    if context.get("interrupted") or context.get("model_error") or context.get("modelError"):
        row.state, row.meta = "interrupted", "Needs retry"
    elif row.libraries and (count := len(_optional_json(citations_json, list))):
        row.meta = f"{count} citation" + ("s" if count != 1 else "")


def _chats(session: Session) -> list[HomeRowOut]:
    latest = select(
        SessionMessage.id,
        SessionMessage.session_id,
        func.row_number().over(
            partition_by=SessionMessage.session_id,
            order_by=(SessionMessage.created_at.desc(), SessionMessage.id.desc()),
        ).label("position"),
    ).where(
        SessionMessage.role.in_(index.VISIBLE_ROLES),
        func.length(SessionMessage.content) > 0,
    ).subquery()
    query = (
        _chat_query(None).add_columns(SessionMessage)
        .join(latest, latest.c.session_id == KnowledgeSession.id)
        .join(SessionMessage, SessionMessage.id == latest.c.id)
        .where(latest.c.position == 1)
        .order_by(SessionMessage.created_at.desc(), KnowledgeSession.id.desc()).limit(SECTION_LIMIT)
    )
    rows = []
    for chat, title, message in session.execute(query):
        row = _chat_row(chat, title, message)
        _annotate_chat(row, message.context_json, message.citations_json)
        rows.append(row)
    return rows


def _checked(scope: Sequence[str] | None):
    links = usable_links(
        KeyResult.status == "kept", KeyResult.knowledge_base_id.in_(_live_libraries(scope)),
    )
    return (
        select(KeyResult, Library.title, func.count(func.distinct(KeyResultEvidence.block_id)))
        .join(Library, Library.id == KeyResult.knowledge_base_id)
        .join(links, links.c.key_result_id == KeyResult.id)
        .join(KeyResultEvidence, KeyResultEvidence.id == links.c.id)
        .group_by(KeyResult.id)
    )


def _result_row(result: KeyResult, library: str, count: int) -> HomeRowOut:
    return HomeRowOut(
        kind="key_result", id=result.id, title=result.text, at=_timestamp(result.created_at),
        detail="Key result", preview="", preview_kind="excerpt",
        libraries=_refs(result.knowledge_base_id, library),
        meta=f"{count} supporting passage" + ("s" if count != 1 else ""),
        target=HomeKeyResultTargetOut(library_id=result.knowledge_base_id, result_id=result.id),
    )


def _key_results(session: Session) -> list[HomeRowOut]:
    rows = session.execute(_checked(None).order_by(
        KeyResult.created_at.desc(), KeyResult.id.desc(),
    ).limit(SECTION_LIMIT))
    return [_result_row(*row) for row in rows]


def _inbox(session: Session) -> HomeInboxSummaryOut:
    unfiled, review, notes = inbox_queries()
    items = union_all(
        unfiled.with_only_columns(Source.title, Source.created_at, literal(0).label("review")),
        review.with_only_columns(Source.title, Source.created_at, literal(1)),
        notes.with_only_columns(NotebookNote.title, NotebookNote.updated_at, literal(0)),
    ).subquery()
    latest = session.execute(select(
        items.c.title, func.count().over(), func.sum(items.c.review).over(),
    ).order_by(items.c.created_at.desc()).limit(1)).first()
    if latest is None:
        return HomeInboxSummaryOut()
    title, total, needs_review = latest
    return HomeInboxSummaryOut(
        unfiled=total - needs_review, needs_review=needs_review, total=total, latest_title=title,
    )


def _versions(workspace_id: str, scope: Sequence[str] | None):
    return index.artifact_heads().add_columns(Library.title).join(
        Library, Library.id == Artifact.knowledge_base_id
    ).where(Artifact.workspace_id == workspace_id, Library.id.in_(_live_libraries(scope)))


def _conversations(workspace_id: str, scope: Sequence[str] | None):
    return index.conversations().add_columns(Library.title).join(
        Library, Library.id == Conversation.knowledge_base_id
    ).where(Conversation.workspace_id == workspace_id, Library.id.in_(_live_libraries(scope)))


def _has_draft(prefix: str | None = None):
    # Limit the number of potentially large workspaces we decode. Studio's own projection
    # below has the final say on visibility, including a publication racing a saved draft.
    state = case(
        (func.json_valid(Conversation.state_json), Conversation.state_json), else_="{}",
    )
    works = func.json_each(state, "$.works").table_valued("value", "type")
    draft = select(works.c.value).where(
        works.c.type == "object",
        func.json_extract(works.c.value, "$.version_id").is_(None)
    )
    if prefix is not None:
        draft = draft.where(or_(
            _title_prefix(func.json_extract(works.c.value, "$.title"), prefix),
            _title_prefix(func.json_extract(works.c.value, "$.spec.requested_title"), prefix),
        ))
    return draft.exists()


def _version_row(session: Session, version: Artifact, library: str) -> tuple[HomeRowOut, str]:
    body, conversation_id, plan_id = index.verified_output(session, version)
    return HomeRowOut(
        kind="output", id=index.HOME_LINEAGE + version.lineage_id, title=version.title,
        preview=_preview(body or version.brief), preview_kind="excerpt",
        at=_timestamp(version.created_at), libraries=_refs(version.knowledge_base_id, library),
        detail=output_type_label(version.kind, version.style), state="saved",
        meta=f"Version {version.version_number}",
        target=HomeOutputTargetOut(
            library_id=version.knowledge_base_id, conversation_id=conversation_id,
            type_id=output_type_for(version.kind, version.style).id, lineage_id=version.lineage_id,
            artifact_id=version.id, plan_id=plan_id,
        ),
    ), body


def _plan_row(row: Conversation, library: str, plan: index.Plan) -> HomeRowOut:
    # Plan IDs are client-assigned and are only unique within their conversation.
    plan_key = "plan:" + json.dumps([row.id, plan.id], separators=(",", ":"))
    return HomeRowOut(
        kind="output", id=plan_key, title=plan.title, preview=_preview(plan.brief or row.title),
        preview_kind="excerpt", at=plan.at, libraries=_refs(row.knowledge_base_id, library),
        detail=OUTPUT_TYPES[plan.type_id].label, state=plan.status, meta="Unsaved plan",
        target=HomeOutputTargetOut(
            library_id=row.knowledge_base_id, conversation_id=row.id,
            type_id=plan.type_id, plan_id=plan.id,
        ),
    )


def _outputs(
    session: Session, workspace_id: str, issues: list[HomeSectionIssueOut],
) -> list[HomeRowOut]:
    rows = []
    skipped = False
    versions = _versions(workspace_id, None).order_by(
        Artifact.created_at.desc(), Artifact.id.desc(),
    ).execution_options(yield_per=SECTION_LIMIT)
    for version, library in session.execute(versions):
        try:
            rows.append(_version_row(session, version, library)[0])
        except (ArtifactIntegrityError, ValueError):
            skipped = True
            continue
        if len(rows) == SECTION_LIMIT:
            break
    drafts = _conversations(workspace_id, None).where(_has_draft()).order_by(
        Conversation.updated_at.desc(), Conversation.id.desc(),
    ).execution_options(yield_per=SECTION_LIMIT)
    for conversation, library in session.execute(drafts):
        if len(rows) == SECTION_LIMIT and _timestamp(conversation.updated_at) < rows[-1].at:
            break
        try:
            rows.extend(
                _plan_row(conversation, library, plan)
                for plan in index.unsaved_plans(session, conversation)
            )
        except (ArtifactIntegrityError, ValueError):
            skipped = True
        rows = _recent(rows)
    if skipped:
        issues.append(HomeSectionIssueOut(
            section="outputs", message="Some outputs could not be verified and were skipped.",
        ))
    return rows


def _workspace(session: Session) -> str:
    workspace = session.get(WorkspaceIdentity, "primary")
    if workspace is None:
        raise LookupError("The verified workspace identity was not found")
    return workspace.workspace_id


def home_summary(service: KnowledgeService, workspace_id: str) -> HomeSummaryOut:
    """One read-only snapshot. In particular, do not run Studio recovery or search sync."""
    with service.sessions() as session:
        session.connection().exec_driver_sql("BEGIN")
        if _workspace(session) != workspace_id:
            raise LookupError("The verified workspace identity was not found")
        issues = []

        def section(name, read, empty):
            try:
                return read(session)
            except (ArtifactIntegrityError, ValueError, TypeError, IntegrityError, DataError,
                    OperationalError):
                logger.warning("Home could not read %s", name, exc_info=True)
                # A section can ship before its issue label is in the shared
                # contract. A diagnostic must never break the fallback.
                with suppress(ValidationError):
                    issues.append(HomeSectionIssueOut(
                        section=name, message=f"Could not read {name.replace('_', ' ')}.",
                    ))
                return empty

        unread, subscribed = section("feeds", feeds_home_counts, (0, 0))
        return HomeSummaryOut(
            workspace_id=workspace_id, as_of=_timestamp(utc_now()),
            feeds_unread=unread, feeds_subscribed=subscribed,
            chats=section("chats", _chats, []),
            outputs=section("outputs", lambda s: _outputs(s, workspace_id, issues), []),
            captures=section("captures", _captures, []),
            key_results=section("key_results", _key_results, []),
            inbox=section("inbox", _inbox, HomeInboxSummaryOut()), issues=issues,
        )


@dataclass(frozen=True)
class _Part:
    field: str
    cost: float  # Lower BM25, or higher cosine similarity (negated), is better.
    sub_id: str = ""
    passage: str = ""
    locator: str | None = None


def _title_prefix(title, folded: str):
    return func.instr(func.home_fold(title), folded) == 1


# A document casts at most one vote per ranking, regardless of how many turns or
# passages matched. Each unsaved Studio plan has its own address within a conversation.
class _Matches:
    def __init__(self, query: str):
        self.query = query
        self.parts = defaultdict(dict)
        self.ids = defaultdict(set)

    def add(self, kind: str, owner: str, channel: str, part: _Part):
        key = (kind, owner, part.sub_id if part.field == "plan" else "")
        votes = self.parts[key]
        previous = votes.get(channel)
        if previous is None or (part.cost, part.sub_id) < (previous.cost, previous.sub_id):
            votes[channel] = part
        self.ids[kind].add(owner)

    def candidates(self, kind: str, key, title):
        return or_(key.in_(_ids(self.ids[kind])), _title_prefix(title, self.query))


def _heads(scope: Sequence[str] | None):
    return select(SourceIndexHead).join(SourceRevision, and_(
        SourceRevision.id == SourceIndexHead.revision_id,
        SourceRevision.source_id == SourceIndexHead.source_id,
    )).where(SourceIndexHead.source_id.in_(_source_query(scope).with_only_columns(Source.id)))


def _passages(scope: Sequence[str] | None, *, lexical: bool = False):
    heads = _heads(scope).subquery()
    passages = select(
        heads.c.source_id, ContentBlock.id, ContentBlock.content, ContentBlock.locator,
    ).select_from(heads).join(
        ContentBlock, ContentBlock.revision_id == heads.c.revision_id
    ).where(evidence_eligible(ContentBlock.kind, ContentBlock.payload_json))
    if not lexical:
        return passages
    fts = table("knowledge_fts", column("block_id"), column("source_id"), column("revision_id"))
    return (
        passages.add_columns(text("bm25(knowledge_fts)"))
        .join(fts, and_(
            fts.c.block_id == ContentBlock.id,
            fts.c.revision_id == heads.c.revision_id,
            fts.c.source_id == heads.c.source_id,
        ))
        .where(text("knowledge_fts MATCH :query"))
    )


def _keywords(
    session: Session, matches: _Matches, terms: Sequence[str], scope: Sequence[str] | None,
    paired: bool,
):
    if not terms:
        return
    params = {"query": " OR ".join('"' + term.replace('"', '""') + '"' for term in terms)}
    audience = (
        "AND (kind IN ('source','note','saved_answer') OR "
        "(kind='chat' AND field IN ('title','summary')))"
        if paired else "AND NOT (kind='chat' AND field='summary')"
    )
    for kind, owner, sub_id, field, cost in session.execute(text(
        "SELECT kind,entity_id,sub_id,field,bm25(home_search_fts) FROM home_search_fts "
        f"WHERE home_search_fts MATCH :query {audience} "
        "AND NOT EXISTS (SELECT 1 FROM home_search_dirty d "
        "WHERE d.kind=home_search_fts.kind AND d.entity_id=home_search_fts.entity_id)"
    ), params):
        matches.add(kind, owner, "home", _Part(field, cost, sub_id))

    # A metadata-only database has no derived passage or sentence tables yet.
    db = inspect(session.connection())
    if db.has_table("knowledge_fts"):
        query = _passages(scope, lexical=True).execution_options(yield_per=index.BATCH)
        for owner, block_id, body, locator, cost in session.execute(query, params):
            matches.add("source", owner, "passage", _Part("passage", cost, block_id, body, locator))
    if not paired and db.has_table("key_results_fts"):
        for result_id, cost in session.execute(text(
            "SELECT result_id,bm25(key_results_fts) FROM key_results_fts "
            "WHERE key_results_fts MATCH :query"
        ), params):
            matches.add("key_result", result_id, "sentence", _Part("sentence", cost))


def _neighbors(
    keys: Sequence[str], minimum: float,
    lookup: Callable[[Sequence[str], int], list[tuple[str, float]]],
) -> dict[str, float]:
    """Follow the similarity floor instead of clipping facet counts to one KNN page."""
    if not keys:
        return {}
    # sqlite-vec bounds k at 4096. If all those neighbors qualify, partition by
    # revision or result ID. A single remaining revision belongs to just one source.
    max_k = 4096
    k = key_result_index.RANK_DEPTH
    while True:
        rows = lookup(keys, k)
        if len(rows) < k or rows[-1][1] < minimum or (k == max_k and len(keys) == 1):
            return {key: score for key, score in rows if score >= minimum}
        if k == max_k:
            mid = len(keys) // 2
            return (
                _neighbors(keys[:mid], minimum, lookup)
                | _neighbors(keys[mid:], minimum, lookup)
            )
        k = min(max_k, k * 2)


def _vectors(
    session: Session, matches: _Matches, query: key_result_index.Query,
    scope: Sequence[str] | None, paired: bool,
) -> str:
    pending = select(ProcessingJob.id).where(
        ProcessingJob.state.in_(("queued", "running")),
        ProcessingJob.source_id.in_(_source_query(scope).with_only_columns(Source.id)),
    )
    parsing = session.scalar(pending.where(ProcessingJob.kind == "parse_asset").limit(1))
    if not query.model or not query.vector or not vector_index.extension_version(session):
        return "indexing" if parsing else "lexical_only"
    heads = list(session.scalars(_heads(scope).with_only_columns(SourceIndexHead.revision_id)))
    checked = [] if paired else list(
        session.scalars(_checked(scope).with_only_columns(KeyResult.id))
    )
    try:
        scores = _neighbors(
            heads, query.min_similarity,
            lambda ids, k: vector_index.nearest(
                session, model=query.model, query=query.vector, revision_ids=ids, k=k,
            ),
        )
        results = _neighbors(
            checked, query.min_similarity,
            lambda ids, k: vector_index.nearest_key_results(
                session, model=query.model, query=query.vector, ids=ids, k=k,
            ),
        )
        indexed = vector_index.indexed_key_results(session, query.model) if checked else None
        missing = checked and (
            indexed is None or session.scalar(
                select(KeyResult.id).where(
                    KeyResult.id.in_(_ids(checked)), KeyResult.id.not_in(indexed),
                ).limit(1)
            )
        )
    except Exception:
        logger.info("Home vector retrieval is unavailable", exc_info=True)
        return "lexical_only"
    if scores:
        for owner, block_id, body, locator in session.execute(
            _passages(scope).where(ContentBlock.id.in_(_ids(scores)))
            .execution_options(yield_per=index.BATCH)
        ):
            matches.add(
                "source", owner, "vector",
                _Part("passage", -scores[block_id], block_id, body, locator),
            )
    for result_id, score in results.items():
        matches.add("key_result", result_id, "vector", _Part("sentence", -score))
    jobs = select(ProcessingJob.state).where(
        ProcessingJob.kind == "embed", ProcessingJob.model_id == query.model,
        ProcessingJob.revision_id.in_(_ids(heads)),
    ).distinct()
    states = set(session.scalars(jobs))
    if parsing or missing or states.intersection({"queued", "running"}):
        return "indexing"
    if states == {"failed"} and not scores and not results:
        return "lexical_only"
    return "ready"


@dataclass
class _Entry:
    kind: HomeFacet
    row: HomeRowOut
    votes: dict[str, _Part]
    part: _Part
    content: str
    score: float = 0.0


def _entries(
    session: Session, matches: _Matches, scope: Sequence[str] | None, paired: bool,
) -> list[_Entry]:
    """Rejoin every candidate to live data, including title-only and semantic matches."""
    entries = []
    query = matches.query

    def add(kind: HomeFacet, row: HomeRowOut, body: str, *, owner=None, plan_id=""):
        votes = matches.parts[kind, owner or row.id, plan_id]
        if isinstance(row.target, HomeOutputTargetOut) and row.target.artifact_id:
            vote = votes.get("home")
            if vote is not None and vote.sub_id != row.target.artifact_id:
                del votes["home"]
        title = index.fold(row.title)
        if title.startswith(query):
            field = "sentence" if kind == "key_result" else "plan" if plan_id else "title"
            votes["literal"] = _Part(field, 0 if title == query else 1)
        if not votes:
            return
        # Prefer the literal title, then the winning lexical field. A vector over another
        # part of the same source must never cause a fabricated highlight in that part.
        part = next(votes[k] for k in ("literal", "home", "passage", "sentence", "vector")
                    if k in votes)
        content = row.title if part.field in ("title", "sentence") else part.passage or body
        entries.append(_Entry(kind, row, votes, part, content))

    sources = session.scalars(_source_query(scope).where(
        matches.candidates("source", Source.id, Source.title)
    )).all()
    memberships = _memberships(session, [s.id for s in sources], scope)
    for source in sources:
        add("source", _source_row(source, memberships[source.id], ("", "excerpt")), "")

    notes = _notes(scope).where(matches.candidates("note", NotebookNote.id, NotebookNote.title))
    if not paired:
        notes = notes.where(NotebookNote.promoted_source_id.is_(None))
    for note, title in session.execute(notes):
        add("note", _note_row(note, title), note.content)

    chats = _chat_query(scope, paired=paired).where(
        matches.candidates("chat", KnowledgeSession.id, KnowledgeSession.title)
    )
    messages = {}
    if not paired:
        ids = [part.sub_id for chat_id in matches.ids["chat"]
               if (part := matches.parts["chat", chat_id, ""].get("home")) and part.sub_id]
        if ids:
            messages = {
                message.session_id: message for message in session.scalars(
                    select(SessionMessage).options(load_only(
                        SessionMessage.id, SessionMessage.session_id, SessionMessage.role,
                        SessionMessage.content, SessionMessage.created_at,
                    )).where(
                        SessionMessage.id.in_(_ids(ids)),
                        SessionMessage.session_id.in_(chats.with_only_columns(KnowledgeSession.id)),
                        SessionMessage.role.in_(index.VISIBLE_ROLES),
                    )
                )
            }
    for chat, title in session.execute(chats):
        message = messages.get(chat.id)
        add("chat", _chat_row(chat, title, message), message.content if message else chat.summary)

    answers = index.saved_answers().add_columns(Library.title, KnowledgeSession.id).join(
        Library, Library.id == KnowledgeUnit.knowledge_base_id
    ).outerjoin(KnowledgeSession, and_(
        KnowledgeSession.id == KnowledgeProposal.session_id,
        KnowledgeSession.knowledge_base_id == KnowledgeUnit.knowledge_base_id,
        KnowledgeSession.archived.is_(False),
    )).where(
        Library.id.in_(_live_libraries(scope)),
        matches.candidates("saved_answer", KnowledgeUnit.id, KnowledgeUnit.title),
    )
    for unit, revision, proposal, library, session_id in session.execute(answers):
        add("saved_answer", HomeRowOut(
            kind="saved_answer", id=unit.id, title=unit.title, at=_timestamp(unit.updated_at),
            detail="Saved answer", preview=_preview(revision.content), preview_kind="excerpt",
            libraries=_refs(unit.knowledge_base_id, library),
            target=HomeSavedAnswerTargetOut(
                library_id=unit.knowledge_base_id, unit_id=unit.id, session_id=session_id,
                answer_id=proposal.message_id if session_id else None,
            ),
        ), revision.content)
    if paired:
        return entries

    for base in session.scalars(select(Library).where(
        Library.id.in_(_live_libraries(scope)),
        matches.candidates("library", Library.id, Library.title),
    )):
        description = index.library_text(base)
        add("library", HomeRowOut(
            kind="library", id=base.id, title=base.title, at=_timestamp(base.updated_at),
            detail="Library", preview=_preview(description), preview_kind="summary",
            libraries=_refs(base.id, base.title), target=HomeLibraryTargetOut(library_id=base.id),
        ), description)

    for row in session.execute(_checked(scope).where(
        matches.candidates("key_result", KeyResult.id, KeyResult.text)
    )):
        add("key_result", _result_row(*row), "")

    workspace_id = _workspace(session)
    for version, title in session.execute(_versions(workspace_id, scope).where(
        matches.candidates("output", index.HOME_LINEAGE + Artifact.lineage_id, Artifact.title)
    )):
        try:
            row, body = _version_row(session, version, title)
        except (ArtifactIntegrityError, ValueError):
            continue
        add("output", row, body)
    conversations = _conversations(workspace_id, scope).where(or_(
        matches.candidates("output", index.HOME_CONVERSATION + Conversation.id, Conversation.title),
        _has_draft(matches.query),
    ))
    for conversation, title in session.execute(conversations):
        owner = index.HOME_CONVERSATION + conversation.id
        vote = matches.parts["output", owner, ""].get("home")
        body = ""
        if vote and vote.field == "body":
            body = session.scalar(select(ArtifactMessage.text).where(
                ArtifactMessage.conversation_id == conversation.id,
                ArtifactMessage.id == vote.sub_id, live_artifact_message(),
            ))
            if body is None:
                continue
        add("output", HomeRowOut(
            kind="output", id=owner, title=conversation.title, detail="Studio chat",
            preview=_preview(body), preview_kind="excerpt", at=_timestamp(conversation.updated_at),
            libraries=_refs(conversation.knowledge_base_id, title),
            target=HomeOutputTargetOut(
                library_id=conversation.knowledge_base_id, conversation_id=conversation.id,
            ),
        ), body)
        try:
            for plan in index.unsaved_plans(session, conversation):
                add("output", _plan_row(conversation, title, plan), plan.text,
                    owner=owner, plan_id=plan.id)
        except (ArtifactIntegrityError, ValueError):
            continue
    return entries


def _rank(entries: list[_Entry], query: str, terms: Sequence[str]):
    """Reciprocal-rank fusion over eligible objects, with equal costs sharing a rank."""
    channels = defaultdict(list)
    for entry in entries:
        for channel in entry.votes:
            channels[channel].append(entry)
    for channel, ranking in channels.items():
        last = None
        for position, entry in enumerate(sorted(ranking, key=lambda e: e.votes[channel].cost), 1):
            cost = entry.votes[channel].cost
            if cost != last:
                rank, last = position, cost
            entry.score += 1 / (60 + rank)
    needle = index.fold(query)
    wanted = set(terms)
    entries.sort(key=lambda e: (e.row.id, e.kind))
    entries.sort(key=lambda e: e.row.at, reverse=True)
    entries.sort(key=lambda e: (
        needle == index.fold(e.row.title),
        e.score,
        needle in index.fold(e.row.title),
        len(wanted.intersection(search_tokens(index.fold(e.content)))),
    ), reverse=True)


def _hit(entry: _Entry, query: str, terms: Sequence[str]) -> HomeSearchHitOut:
    row, part = entry.row, entry.part
    if "vector" in entry.votes:
        method = "semantic" if len(entry.votes) == 1 else "hybrid"
    elif "literal" in entry.votes or index.fold(query) in index.fold(entry.content):
        method = "exact"
    else:
        method = "keyword"
    segments = index.build_match_segments(
        entry.content, query, terms, semantic_only=method == "semantic", max_chars=PREVIEW_CHARS,
    )
    if part.field == "passage":
        row.preview = "".join(segment.text for segment in segments)
    return HomeSearchHitOut(
        row=row, match=HomeSearchMatchOut(
            field=part.field, method=method, locator=part.locator, segments=segments,
        ),
    )


def _search(
    service: KnowledgeService, query: str, kind: HomeSearchKind, limit: int,
    scope: Sequence[str] | None, *, paired: bool,
) -> HomeSearchResponseOut:
    query = query.strip()
    folded = index.fold(query)
    if not folded:
        return HomeSearchResponseOut(
            query="", items=[], has_more=False, index_state="lexical_only", counts_by_kind={},
        )
    prepared = key_result_index.prepare_query(query, service.index.embedder, ())
    # Keep the original question for embeddings and use the passage query's term budget.
    terms = prepared.terms if query.isascii() else key_result_index.prepare_query(
        folded, None, (),
    ).terms
    matches = _Matches(folded)
    with service.sessions() as session:
        with session.begin():
            index.sync_dirty(session, max_entities=index.SYNC_PER_SEARCH)
        connection = session.connection()
        connection.connection.driver_connection.create_function(
            "home_fold", 1, index.fold, deterministic=True,
        )
        connection.exec_driver_sql("BEGIN")
        # Check on the same read snapshot as the hits, including newly committed edits.
        pending = session.scalar(text("SELECT 1 FROM home_search_dirty LIMIT 1"))
        _keywords(session, matches, terms, scope, paired)
        state = _vectors(session, matches, prepared, scope, paired)
        if pending:
            state = "indexing"
        entries = _entries(session, matches, scope, paired)
        counts = Counter(e.kind for e in entries)
        _rank(entries, query, terms)
        if kind != "all":
            entries = [e for e in entries if e.kind == kind]
        page = entries[:limit]
        messages = {
            e.part.sub_id: e.row for e in page if e.kind == "chat" and e.part.field == "body"
        }
        if messages:
            for message_id, context, citations in session.execute(select(
                SessionMessage.id, SessionMessage.context_json, SessionMessage.citations_json,
            ).where(SessionMessage.id.in_(list(messages)))):
                _annotate_chat(messages[message_id], context, citations)
        titles = [e.row for e in page if e.kind == "source" and e.part.field == "title"]
        previews = _source_previews(session, [row.id for row in titles])
        for row in titles:
            row.preview, row.preview_kind = previews[row.id]
        return HomeSearchResponseOut(
            query=query, items=[_hit(e, query, terms) for e in page],
            has_more=len(entries) > limit, index_state=state, counts_by_kind=counts,
        )


def home_search(
    service: KnowledgeService, query: str, *, kind: HomeSearchKind = "all", limit: int = 24,
    knowledge_base_ids: list[str] | None = None,
) -> HomeSearchResponseOut:
    return _search(service, query, kind, limit, knowledge_base_ids, paired=False)


def search_for_devices(
    service: KnowledgeService, query: str, *, limit: int, knowledge_base_ids: list[str] | None,
) -> list[KnowledgeSearchResultOut]:
    """Keep the paired API's four types and its title/summary-only conversation view."""
    response = _search(service, query, "all", limit, knowledge_base_ids, paired=True)
    results = []
    for hit in response.items:
        row, match = hit.row, hit.match
        target = row.target
        if isinstance(target, HomeItemTargetOut):
            kind = target.item_type
        elif isinstance(target, HomeSavedAnswerTargetOut):
            kind = "knowledge_unit"
        elif isinstance(target, HomeLibraryChatTargetOut):
            kind = "session"
        else:
            continue
        meta = row.detail
        if (kind == "source" and match.method != "exact"
                and index.fold(query.strip()) not in index.fold(row.title + " " + row.preview)):
            meta += " · related by " + ("its words" if match.method == "keyword" else "meaning")
        results.append(KnowledgeSearchResultOut(
            kind=kind, id=row.id, title=row.title, meta=meta, updated_at=row.at,
            knowledge_base_id=row.libraries[0].id if row.libraries else None,
            snippet=(row.preview if match.field == "title" and row.preview else
                     "".join(segment.text for segment in match.segments)),
            source_session_id=target.session_id if kind == "knowledge_unit" else None,
            source_message_id=target.answer_id if kind == "knowledge_unit" else None,
        ))
    return results
