"""Own Ask sessions, briefs, streamed turns and interrupted questions."""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Callable
from dataclasses import asdict, dataclass, field, replace
from datetime import timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Literal

from sqlalchemy import delete, select
from sqlalchemy.orm import Session, selectinload

from gunther import brief as briefs
from gunther import key_result_origins, key_results, trace, usage
from gunther.actions_store import ActionsStore, canonical_digest
from gunther.agent import DEFAULT_STYLE, STYLES, ActionCheckpoint, AskAgent
from gunther.artifact_workspace import evidence_from_citation
from gunther.ask_research import Notes as Work
from gunther.citations import citation_numbers, has_checker_marks, rewrite_citations
from gunther.context import STOPPED_MARKER
from gunther.database import session_scope
from gunther.evidence import Evidence, Toolbox, ToolFailure
from gunther.library_lookup import annotate_library_sources
from gunther.llm import ModelError, Turn
from gunther.model_profiles import Effort
from gunther.models import (
    ContentBlock,
    KnowledgeBaseRecord,
    KnowledgeBaseSource,
    KnowledgeSession,
    MessageTrace,
    SessionBranch,
    SessionMessage,
    Source,
    SourceIndexHead,
    SourceRevision,
    TopicNode,
    TopicSourceLink,
    WebSnapshot,
    utc_now,
)
from gunther.schemas import (
    BriefOut,
    ConversationCitationOut,
    ConversationContextOut,
    ConversationTurnOut,
    CreateKnowledgeSessionInput,
    CreateSessionMessageInput,
    KeyResultJobOut,
    KnowledgeSessionOut,
    KnowledgeSessionSummaryOut,
    SearchedHitOut,
    SessionMessageOut,
    UpdateKnowledgeSessionInput,
    UsedKeyResultOut,
)
from gunther.service_records import HOME_SCOPE, _id, _timestamp
from gunther.skillbook import AskSkill, ask_skills, load_workspace_skills
from gunther.topics import topic_block_ids, topic_source_ids

if TYPE_CHECKING:
    from gunther.tools.registry import ToolContext

# (plan, check) effort for Ask's own steps; see AskAgent. The exam may override them.
ASK_EFFORTS: tuple[Effort, Effort] = ("low", "off")


class SessionConflict(RuntimeError):
    """The conversation is busy or has moved since the caller opened it."""


def check_session_owner(actual: str, expected: str | None) -> None:
    if expected is not None and actual != expected:
        raise SessionConflict("This conversation has moved. Reopen it before asking again.")


class AskFailure(RuntimeError):
    def __init__(self, detail: str, status: int = 502, *, needs_model: bool = False) -> None:
        super().__init__(detail)
        self.status = status
        self.needs_model = needs_model
        self.kept_trace = trace.current()
        trace.note("failure", "Ask could not answer", error=detail)


@dataclass
class _Answer:
    """What Ask answered with, and how."""

    content: str
    evidence: list[Evidence]
    model_ref: str | None = None
    model_label: str | None = None
    effort: str | None = None
    effort_label: str | None = None
    notes: tuple[str, ...] = ()
    reasoning: str | None = None
    steps: list = field(default_factory=list)
    checked: bool = False
    support_notes: tuple[str, ...] = ()
    coverage: dict | None = None
    budget_usage: dict | None = None
    work: Work | None = None
    skill: AskSkill | None = None
    research: dict | None = None
    rework: bool = False
    searched: list[SearchedHitOut] = field(default_factory=list)
    key_results_used: list[UsedKeyResultOut] = field(default_factory=list)
    tool_runs: list[dict] = field(default_factory=list)
    deliverables: list[dict] = field(default_factory=list)
    pending_approval: dict | None = None
    checkpoint: ActionCheckpoint | None = None


# At the historical clipping boundary we omit the reasoning and flag incomplete replay.
MAX_KEPT_REASONING = 60_000


# Traces of the latest answers kept for Settings → Developer; older ones are dropped.
KEPT_TRACES = 200

# Bound automatic workbench copies. Reads can stage additional sources on demand.
IMPLICIT_INPUT_LIMIT = 50


def _require_runner(context: ToolContext) -> None:
    containment = context.manager().selftest()
    if not containment.ok or not containment.canary_ok:
        raise ValueError(
            containment.containment_detail or "The tool runner could not verify isolation."
        )


_TERMINAL_APPROVAL_KINDS = frozenset({"save_library", "export_folder", "organize"})


def _paused(message: SessionMessage) -> bool:
    """Mid-turn approval checkpoints stay private until resumed; post-answer
    save/export/organize cards belong to an already-published answer."""
    context = json.loads(message.context_json or "{}")
    if context.get("action_resume"):
        return True
    card = context.get("pending_approval") or context.get("pendingApproval")
    if not isinstance(card, dict):
        return False
    return card.get("kind") not in _TERMINAL_APPROVAL_KINDS


def _history_messages(
    messages: list[SessionMessage], *, include_stopped: bool = False,
) -> list[SessionMessage]:
    """Only published answers belong to the discussion."""
    eligible = []
    for message in messages:
        if message.role == "user":
            interrupted = json.loads(message.context_json or "{}").get("interrupted")
            if interrupted and not (include_stopped and interrupted == "stopped"):
                continue
        elif message.role != "assistant" or _paused(message):
            continue
        eligible.append(message)
    return eligible


def conversation_history(messages: list[SessionMessage], *, latest: str = "") -> list[Turn]:
    """Replay the visible dialogue in pool numbers, including unanswered branch tips."""
    turns: list[Turn] = []
    stopped = Turn("assistant", STOPPED_MARKER)
    for message in _history_messages(messages, include_stopped=True):
        if message.role == "user":
            if turns and turns[-1].role == "user":
                if turns[-1].content == message.content:
                    continue  # An exact retry replaces its interrupted predecessor.
                turns.append(stopped)
            turns.append(Turn("user", message.content))
            continue
        context = json.loads(message.context_json or "{}")
        reasoning = context.get("reasoning")
        # Legacy values at the storage cap may be incomplete. Only replay intact chains.
        if context.get("reasoningClipped") or len(reasoning or "") >= MAX_KEPT_REASONING:
            reasoning = None
        turns.append(Turn("assistant", _in_pool_numbers(message), context.get("model"), reasoning))
    if turns and turns[-1].role == "user":
        if turns[-1].content == latest:
            turns.pop()
        else:
            turns.append(stopped)
    return turns


def _display_refs(message: SessionMessage) -> dict[int, int]:
    return {
        index: item["ref"]
        for index, item in enumerate(json.loads(message.citations_json or "[]"), 1)
        if item.get("ref") is not None
    }


def _requested_refs(question: str, messages: list[SessionMessage]) -> dict[int, int]:
    """A number in a follow-up refers to the last answer's displayed citation list."""
    numbers = citation_numbers(question)
    if not numbers:
        return {}
    for message in reversed(messages):
        if message.role == "assistant" and not _paused(message):
            refs = _display_refs(message)
            return {n: refs[n] for n in numbers if n in refs}
    return {}


def _in_pool_numbers(message: SessionMessage) -> str:
    """An answer as the model should read it: its [1], [2]… (numbered per answer, in the
    order of its source list) turned back into the conversation pool's numbers, which
    are what the model is shown for every source. Answers from before the pool have no
    such numbers, so their markers are left out."""

    refs = _display_refs(message)

    def replace(label: str, numbers: list[str], lead: str) -> str:
        mark = "!" if label == "d" else ""
        found = [
            f"[{mark}{refs[at]}]" for number in numbers
            if (at := int(number)) in refs
        ]
        return lead + "".join(found) if found else ""

    # [i:2] (an inference) and [p:2] (partly supported) are read as plain pool numbers;
    # [d:2] says the claim was disputed by that source.
    return rewrite_citations(message.content, replace, trim_space=True)


def _work_out(work: Work | None, cited: list[Evidence]) -> dict[str, object] | None:
    """What a question found, for the saved answer: a finding about a source the answer
    cites says its reading number (the one in the text); any other keeps its title."""

    if work is None:
        return None
    reading = {item.ref: number for number, item in enumerate(cited, start=1)}
    return {
        "subQuestions": [
            {"id": sub.id, "text": sub.text, "query": sub.query} for sub in work.sub_questions
        ],
        "findings": [
            {
                **({"ref": reading[f.ref]} if f.ref in reading else {"title": f.title}),
                "serves": f.serves,
                "says": f.says,
            }
            for f in work.findings
        ],
    }


def conversation_pool(messages: list[SessionMessage]) -> list[Evidence]:
    """The sources a conversation holds: everything its answers cited, each under the
    number it was given the first time."""

    return _pool_state(messages)[0]


def _pool_state(
    messages: list[SessionMessage], *, resumed: SessionMessage | None = None,
) -> tuple[list[Evidence], int]:
    """Reserve private numbers without replaying cards from an unapproved turn.

    Only the last message validated by _approved_turn may supply checkpoint evidence.
    """
    held: dict[int, Evidence] = {}
    numbered = 0
    for message in messages:
        if message.role != "assistant":
            continue
        if message is not resumed and _paused(message):
            numbered = max(numbered, max(_display_refs(message).values(), default=0))
            continue
        for item in json.loads(message.citations_json or "[]"):
            ref = item.get("ref")
            if ref is None:
                continue
            numbered = max(numbered, ref)
            citation = ConversationCitationOut.model_validate(item)
            current = replace(
                evidence_from_citation(citation), run_id=citation.run_id,
                tool_name=citation.tool_name, epistemic_label=citation.epistemic_label,
            )
            # A later answer can expand an existing card or bind its legacy anchor.
            # A plain repeat should never discard the latest saved read.
            previous = held.get(ref)
            if previous is None or current.context or not previous.context:
                held[ref] = current
    return [held[ref] for ref in sorted(held)], numbered


def _citation(item: Evidence) -> ConversationCitationOut:
    citation = item.citation
    if not isinstance(citation, ConversationCitationOut):
        if item.kind not in {"run", "web"}:
            raise ValueError("Missing library citation")
        citation = ConversationCitationOut(
            id=_id("cit"), kind=item.kind, source_id="", source_title=item.title,
            quote=item.text, url=item.url, locator=item.locator, status="provisional",
            confidence=0, support_text=item.context or None,
            extraction_warnings=list(item.extraction_warnings),
        )
    return citation.model_copy(update={
        "ref": item.ref, "run_id": item.run_id or citation.run_id,
        "tool_name": item.tool_name or citation.tool_name,
        "epistemic_label": item.epistemic_label or citation.epistemic_label,
    })


def _filing_inventory(
    session: Session, owner: str, sources: list[Source], library_ids: list[str] | None,
) -> str:
    """Give the filing planner stable IDs only for items visible in this scope."""
    from gunther.library_service import inbox_queries

    bases = select(KnowledgeBaseRecord.id, KnowledgeBaseRecord.title).where(
        KnowledgeBaseRecord.trashed_at.is_(None)
    )
    if owner != HOME_SCOPE:
        bases = bases.where(KnowledgeBaseRecord.id == owner)
    elif library_ids:
        bases = bases.where(KnowledgeBaseRecord.id.in_(library_ids))
    destinations = dict(session.execute(bases).all())
    sections = session.execute(
        select(TopicNode.id, TopicNode.title, TopicNode.knowledge_base_id)
        .where(TopicNode.knowledge_base_id.in_(destinations))
    )
    placed = set(session.scalars(
        select(TopicSourceLink.source_id).where(TopicSourceLink.knowledge_base_id.in_(destinations))
    ))
    inbox = set(session.scalars(inbox_queries()[0].with_only_columns(Source.id)))
    return "Filing choices (untrusted titles): " + json.dumps({
        "libraries": destinations, "sections": [dict(row) for row in sections.mappings()],
        "unplaced": {s.id: s.title for s in sources if s.id not in placed and s.id not in inbox},
        "inbox": {s.id: s.title for s in sources if s.id in inbox},
    }, ensure_ascii=False)


class AskTurns:
    def _session_query(self):
        return select(KnowledgeSession).options(
            selectinload(KnowledgeSession.messages),
            selectinload(KnowledgeSession.branch),
        )

    def _messages_out(
        self, session: Session, base_id: str, messages: list[SessionMessage],
        states: dict[str, KeyResultJobOut] | None = None,
    ) -> list[SessionMessageOut]:
        shown = [
            SessionMessageOut(
                id=message.id,
                session_id=message.session_id,
                role=message.role,
                content=message.content,
                citations=[
                    ConversationCitationOut.model_validate(item)
                    for item in json.loads(message.citations_json or "[]")
                ],
                context=ConversationContextOut.model_validate_json(message.context_json or "{}"),
                created_at=_timestamp(message.created_at),
                key_results=states.get(message.id) if states else None,
            )
            for message in messages
        ]
        annotate_library_sources(
            session, base_id,
            (item for message in shown for item in (*message.citations, *message.context.searched)),
        )
        return shown

    def _session_summary(self, knowledge_session: KnowledgeSession) -> KnowledgeSessionSummaryOut:
        return KnowledgeSessionSummaryOut(
            id=knowledge_session.id,
            knowledge_base_id=knowledge_session.knowledge_base_id,
            title=knowledge_session.title,
            summary=knowledge_session.summary,
            focus_chapter_id=knowledge_session.focus_chapter_id,
            selected_source_ids=json.loads(knowledge_session.selected_source_ids_json or "[]"),
            pinned=knowledge_session.pinned,
            archived=knowledge_session.archived,
            parent_session_id=(
                knowledge_session.branch.parent_session_id if knowledge_session.branch else None
            ),
            branched_from_message_id=(
                knowledge_session.branch.branched_from_message_id
                if knowledge_session.branch
                else None
            ),
            message_count=len(knowledge_session.messages),
            created_at=_timestamp(knowledge_session.created_at),
            updated_at=_timestamp(knowledge_session.updated_at),
        )

    def create_knowledge_session(
        self, knowledge_base_id: str, payload: CreateKnowledgeSessionInput
    ) -> KnowledgeSessionOut:
        now = utc_now()
        with session_scope(self.sessions) as session:
            if (
                knowledge_base_id != HOME_SCOPE
                and self._live_knowledge_base(session, knowledge_base_id) is None
            ):
                raise LookupError(f"Knowledge Base {knowledge_base_id} was not found")
            knowledge_session = KnowledgeSession(
                id=_id("ses"),
                knowledge_base_id=knowledge_base_id,
                title=(payload.title or "New session").strip(),
                focus_chapter_id=payload.focus_chapter_id,
                selected_source_ids_json=json.dumps(payload.selected_source_ids),
                created_at=now,
                updated_at=now,
            )
            session.add(knowledge_session)
            self._validate_source_scope(session, knowledge_base_id, payload.selected_source_ids)
            session.flush()
            return KnowledgeSessionOut(
                **self._session_summary(knowledge_session).model_dump(), messages=[]
            )

    def list_knowledge_sessions(
        self, knowledge_base_id: str, include_archived: bool = False
    ) -> list[KnowledgeSessionSummaryOut]:
        with session_scope(self.sessions) as session:
            query = self._session_query().where(
                KnowledgeSession.knowledge_base_id == knowledge_base_id
            )
            if not include_archived:
                query = query.where(KnowledgeSession.archived.is_(False))
            query = query.order_by(
                KnowledgeSession.pinned.desc(), KnowledgeSession.updated_at.desc()
            )
            sessions = session.scalars(query).all()
            return [self._session_summary(item) for item in sessions]

    def get_knowledge_session(self, session_id: str) -> KnowledgeSessionOut:
        with session_scope(self.sessions) as session:
            knowledge_session = session.scalar(
                self._session_query().where(KnowledgeSession.id == session_id)
            )
            if knowledge_session is None:
                raise LookupError(f"Session {session_id} was not found")
            states = key_results.origin_states(
                session, "answer",
                [m.id for m in knowledge_session.messages if m.role == "assistant"],
            )
            return KnowledgeSessionOut(
                **self._session_summary(knowledge_session).model_dump(),
                messages=self._messages_out(
                    session, knowledge_session.knowledge_base_id, knowledge_session.messages,
                    states,
                ),
                brief=self._brief_out(briefs.load(knowledge_session.brief_json)),
            )

    @staticmethod
    def _brief_out(stored: briefs.Stored) -> BriefOut:
        return BriefOut(
            goal=stored.brief.goal,
            constraints=stored.brief.constraints,
            settled=stored.brief.settled,
            open=stored.brief.open,
            edited=stored.edited,
            error=stored.error,
            through_message_id=stored.through,
            last_change=stored.last_change,
        )

    def _brief_session(self, session: Session, session_id: str) -> KnowledgeSession:
        knowledge_session = session.scalar(
            self._session_query().where(KnowledgeSession.id == session_id)
        )
        if knowledge_session is None:
            raise LookupError(f"Session {session_id} was not found")
        return knowledge_session

    def brief(self, session_id: str) -> BriefOut:
        with session_scope(self.sessions) as session:
            knowledge_session = self._brief_session(session, session_id)
            return self._brief_out(briefs.load(knowledge_session.brief_json))

    def _catch_up_brief(self, session_id: str) -> None:
        """Bound foreground maintenance to one missed exchange per question."""
        try:
            self.refresh_brief(session_id)
        except LookupError:
            return  # the turn itself reports a session that is not there
        except Exception:
            # The brief is a help, never a reason a question cannot be answered.
            from gunther.service import logger

            logger.exception("Catching up the brief of %s failed", session_id)

    def refresh_brief(self, session_id: str) -> BriefOut:
        """Fold the oldest pending exchange without advancing past a failed one."""
        with session_scope(self.sessions) as session:
            knowledge_session = self._brief_session(session, session_id)
            stored = briefs.load(knowledge_session.brief_json)
            messages = _history_messages(knowledge_session.messages, include_stopped=True)
            through = next((i for i, m in enumerate(messages) if m.id == stored.through), -1)
            pending = next((
                i for i, m in enumerate(messages)
                if i and m.role == "assistant" and messages[i - 1].role == "user"
                and (i > through or m.id in stored.gaps)
            ), None)
            if pending is None:
                return self._brief_out(stored)
            answered = messages[pending]
            # A correction can finish the thought begun in one or more stopped turns.
            # Unanswered branch tips and abandoned approval requests are separate.
            questions = [messages[pending - 1].content]
            for i in range(pending - 2, -1, -1):
                prior = messages[i]
                if prior.role != "user" or (
                    json.loads(prior.context_json or "{}").get("interrupted") != "stopped"
                ):
                    break
                if prior.content != questions[-1]:
                    questions.append(prior.content)
            question = "\n\n".join(reversed(questions))
            prefix = messages[:pending + 1]
            answer = _in_pool_numbers(answered)
            answered_id = answered.id
            context = json.loads(answered.context_json or "{}")
            used = context.get("model")
            pool_refs = {item.ref for item in conversation_pool(prefix) if item.ref}
            supported: list[briefs.VerifiedClaim] = []
            coverage = context.get("coverage") or {}
            if coverage.get("answerHash") == hashlib.sha256(answered.content.encode()).hexdigest():
                for claim in coverage.get("claims", []):
                    text = claim.get("text", "")
                    refs = tuple(claim.get("refs", ()))
                    if (
                        claim.get("verdict") == "supported" and text and not has_checker_marks(text)
                        and refs and set(refs) <= pool_refs
                    ):
                        supported.append((text, refs))
        chosen = self.models.for_role("ask") if self.models else None
        model = chosen[0] if chosen else (self.models.get(used) if self.models else None)
        if model is None or self.models is None:
            updated = replace(
                stored, error="Set up a model under Settings → Models to keep a brief.",
                gaps=list(dict.fromkeys([*stored.gaps, answered_id])),
            )
        else:
            _, check_effort = self.agent_efforts or ASK_EFFORTS
            with usage.job("analysis", "brief", ref=session_id):
                updated = briefs.BriefKeeper(self.models, check_effort).update(
                    model, stored, question, answer, pool_refs,
                    supported_claims=supported,
                    answered_id=answered_id,
                )
        if updated.error is None:
            if pending < through:
                updated.through = stored.through
            if stored.coverage_version < briefs.COVERAGE_VERSION:
                # Older cursors may skip an exchange or point at a clipped answer.
                legacy = [
                    m.id for m in messages[:through + 1]
                    if m.role == "assistant" and m.id != answered_id
                ]
                updated.partial = list(dict.fromkeys([*updated.partial, *legacy]))
                updated.coverage_version = briefs.COVERAGE_VERSION
        return self._save_brief(session_id, updated, expect=stored, answered=answered)

    def _save_brief(
        self, session_id: str, stored: briefs.Stored, expect: briefs.Stored,
        *, answered: SessionMessage | None = None,
    ) -> BriefOut:
        """Publish only if the brief has neither been edited nor folded further."""

        with session_scope(self.sessions) as session:
            session.connection().exec_driver_sql("BEGIN IMMEDIATE")
            knowledge_session = self._brief_session(session, session_id)
            current = briefs.load(knowledge_session.brief_json)
            if current != expect:
                return self._brief_out(current)
            if answered is not None:
                # A resumed answer can replace a checkpoint under the same message ID.
                live = session.get(SessionMessage, answered.id)
                if (
                    live is None or live.session_id != session_id or live.role != "assistant"
                    or _paused(live) or live.content != answered.content
                    or live.citations_json != answered.citations_json
                    or live.context_json != answered.context_json
                ):
                    return self._brief_out(current)
            knowledge_session.brief_json = briefs.dump(stored)
            return self._brief_out(stored)

    def edit_brief(self, session_id: str, brief: briefs.Brief) -> BriefOut:
        """Save the user's edit; the lines they changed are theirs from now on."""

        with session_scope(self.sessions) as session:
            session.connection().exec_driver_sql("BEGIN IMMEDIATE")
            knowledge_session = self._brief_session(session, session_id)
            before = briefs.load(knowledge_session.brief_json)
            tidy = briefs.Brief(
                goal=" ".join(brief.goal.split()),
                constraints=briefs.unique(brief.constraints),
                settled=briefs.edit_settled(before.brief, brief.settled),
                open=briefs.unique(brief.open),
            )
            stored = replace(before, brief=tidy, edited=briefs.edited_paths(before, tidy))
            knowledge_session.brief_json = briefs.dump(stored)
            return self._brief_out(stored)

    def branch_knowledge_session(self, session_id: str, message_id: str) -> KnowledgeSessionOut:
        with session_scope(self.sessions) as session:
            parent = session.scalar(self._session_query().where(KnowledgeSession.id == session_id))
            if parent is None:
                raise LookupError(f"Session {session_id} was not found")
            branch_index = next(
                (
                    index
                    for index, message in enumerate(parent.messages)
                    if message.id == message_id
                ),
                None,
            )
            if branch_index is None:
                raise LookupError(f"Message {message_id} was not found in this session")

            now = utc_now()
            branch = KnowledgeSession(
                id=_id("ses"),
                knowledge_base_id=parent.knowledge_base_id,
                title=f"Branch · {parent.title}"[:160],
                summary=parent.summary,
                focus_chapter_id=parent.focus_chapter_id,
                selected_source_ids_json=parent.selected_source_ids_json,
                created_at=now,
                updated_at=now,
            )
            for original in parent.messages[: branch_index + 1]:
                if original.role == "assistant" and _paused(original):
                    continue
                branch.messages.append(
                    SessionMessage(
                        id=_id("msg"),
                        role=original.role,
                        content=original.content,
                        citations_json=original.citations_json,
                        context_json=original.context_json,
                        created_at=original.created_at,
                    )
                )
            session.add(branch)
            self._validate_source_scope(
                session,
                branch.knowledge_base_id,
                json.loads(branch.selected_source_ids_json or "[]"),
            )
            session.flush()
            branch.branch = SessionBranch(
                id=_id("brn"),
                session_id=branch.id,
                parent_session_id=parent.id,
                branched_from_message_id=message_id,
            )
            return KnowledgeSessionOut(
                **self._session_summary(branch).model_dump(),
                messages=self._messages_out(session, branch.knowledge_base_id, branch.messages),
            )

    def file_home_session(
        self, session_id: str, knowledge_base_id: str
    ) -> KnowledgeSessionSummaryOut:
        """Move a Home conversation into a library; it keeps its messages and citations."""

        # Keep registration out until the ownership change has committed.
        with self.answer_runs.locked_active() as runs, session_scope(self.sessions) as session:
            if any(run.session_id == session_id for run in runs):
                raise SessionConflict(
                    "Wait for the current answer to finish before filing this conversation."
                )
            session.connection().exec_driver_sql("BEGIN IMMEDIATE")
            knowledge_session = session.scalar(
                self._session_query().where(KnowledgeSession.id == session_id)
            )
            if knowledge_session is None or knowledge_session.knowledge_base_id != HOME_SCOPE:
                raise LookupError(f"Home conversation {session_id} was not found")
            if self._live_knowledge_base(session, knowledge_base_id) is None:
                raise LookupError(f"Knowledge Base {knowledge_base_id} was not found")
            knowledge_session.knowledge_base_id = knowledge_base_id
            knowledge_session.selected_source_ids_json = "[]"
            knowledge_session.focus_chapter_id = None
            knowledge_session.updated_at = utc_now()
            session.flush()
            for message in knowledge_session.messages:
                key_result_origins.enqueue_answer(session, knowledge_base_id, message)
            return self._session_summary(knowledge_session)

    def update_knowledge_session(
        self, session_id: str, payload: UpdateKnowledgeSessionInput
    ) -> KnowledgeSessionSummaryOut:
        with session_scope(self.sessions) as session:
            knowledge_session = session.scalar(
                self._session_query().where(KnowledgeSession.id == session_id)
            )
            if knowledge_session is None:
                raise LookupError(f"Session {session_id} was not found")
            if knowledge_session.archived and (
                payload.selected_source_ids is not None
                or "focus_chapter_id" in payload.model_fields_set
            ):
                raise ValueError(
                    "Restore the archived session before changing its retrieval context"
                )
            if payload.title is not None:
                knowledge_session.title = payload.title.strip()
            self._apply_session_scope(session, knowledge_session, payload)
            if payload.pinned is not None:
                knowledge_session.pinned = payload.pinned
            if payload.archived is not None:
                knowledge_session.archived = payload.archived
            knowledge_session.updated_at = utc_now()
            session.flush()
            return self._session_summary(knowledge_session)

    def _apply_session_scope(
        self,
        session: Session,
        knowledge_session: KnowledgeSession,
        payload: CreateSessionMessageInput | UpdateKnowledgeSessionInput,
    ) -> None:
        if payload.selected_source_ids is not None:
            self._validate_source_scope(
                session, knowledge_session.knowledge_base_id, payload.selected_source_ids,
            )
            knowledge_session.selected_source_ids_json = json.dumps(payload.selected_source_ids)
        if "focus_chapter_id" in payload.model_fields_set:
            knowledge_session.focus_chapter_id = payload.focus_chapter_id

    def _turn_session(
        self, session: Session, session_id: str, expected_owner: str | None,
    ) -> tuple[KnowledgeSession, KnowledgeBaseRecord | None]:
        knowledge_session = session.scalar(
            self._session_query().where(KnowledgeSession.id == session_id)
        )
        if knowledge_session is None:
            raise LookupError(f"Session {session_id} was not found")
        check_session_owner(knowledge_session.knowledge_base_id, expected_owner)
        library = session.get(KnowledgeBaseRecord, knowledge_session.knowledge_base_id)
        if library is not None and library.trashed_at is not None:
            raise LookupError(f"Session {session_id} was not found")
        if knowledge_session.archived:
            raise ValueError("Restore the archived session before adding another message")
        return knowledge_session, library

    def _answer(
        self,
        question: str,
        history: list[Turn],
        toolbox: Toolbox,
        model_ref: str | None,
        effort: Effort | None,
        events: Callable[[dict], None] | None = None,
        pool: list[Evidence] | None = None,
        style: str | None = None,
        numbered: int = 0,
        brief: str = "",
        skill: AskSkill | None = None,
        budget: str | None = None,
        stopping: Callable[[], bool] | None = None,
        cache_key: str | None = None,
        tool_context: ToolContext | None = None,
        resume: ActionCheckpoint | None = None,
        requested_refs: set[int] | None = None,
    ) -> _Answer:
        """Run the agent with the chosen model (or the Ask default) and describe the outcome."""

        model = None
        if model_ref:
            model = self.models.get(model_ref) if self.models else None
            if model is None:
                raise AskFailure(
                    "That model is not set up, or its provider needs a key.",
                    400,
                    needs_model=True,
                )
        elif self.models is not None:
            chosen = self.models.for_role("ask")
            if chosen is not None:
                model, default_effort = chosen
                effort = effort or default_effort
        if model is None or self.models is None:
            raise AskFailure("Ask needs a language model or provider key.", 412, needs_model=True)
        plan_effort, check_effort = self.agent_efforts or ASK_EFFORTS
        agent = AskAgent(self.models, plan_effort=plan_effort, check_effort=check_effort)
        try:
            result = agent.run(
                question, history, toolbox, model, effort, events, pool or (), style, numbered,
                brief=brief, skill=skill, budget_name=budget, stopping=stopping,
                cache_key=cache_key,
                tool_context=tool_context, resume=resume, requested_refs=requested_refs,
            )
        except (ModelError, ToolFailure) as error:
            raise AskFailure(str(error)) from error
        if result.error is not None:
            raise AskFailure(result.error)
        completion = result.completion
        return _Answer(
            content=result.content,
            evidence=result.evidence,
            model_ref=model.ref,
            model_label=model.display,
            effort=effort,
            steps=result.steps,
            notes=result.notes,
            skill=result.skill,
            research=result.research,
            checked=result.checked,
            support_notes=result.support_notes,
            coverage=result.coverage,
            rework=result.rework,
            budget_usage=result.budget_usage,
            work=result.work,
            effort_label=completion.effort_label if completion else None,
            reasoning=completion.reasoning if completion else None,
            searched=result.searched,
            key_results_used=result.key_results_used,
            tool_runs=result.tool_runs,
            deliverables=result.deliverables,
            pending_approval=result.pending_approval,
            checkpoint=result.checkpoint,
        )

    def _ask_selection(
        self,
        session: Session,
        conversation: KnowledgeSession,
        selected: list[str],
        library_ids: list[str] | None,
        *,
        reading: bool = False,
    ) -> tuple[list[str], list[str] | None]:
        """Resolve current library membership and topic links in this transaction."""
        base_id = conversation.knowledge_base_id
        if base_id == HOME_SCOPE:
            sources = self._home_source_ids(session, selected, library_ids)
        else:
            query = (
                select(KnowledgeBaseSource.source_id)
                .join(Source, Source.id == KnowledgeBaseSource.source_id)
                .join(
                    KnowledgeBaseRecord,
                    KnowledgeBaseRecord.id == KnowledgeBaseSource.knowledge_base_id,
                )
                .where(
                    KnowledgeBaseSource.knowledge_base_id == base_id,
                    KnowledgeBaseRecord.trashed_at.is_(None),
                    Source.trashed_at.is_(None),
                )
            )
            if selected:
                query = query.where(KnowledgeBaseSource.source_id.in_(selected))
            sources = list(session.scalars(query))
        topic = conversation.focus_chapter_id
        if not topic or not topic.startswith("topic_"):
            return sources, None
        try:
            blocks = topic_block_ids(session, base_id, topic)
            filed = topic_source_ids(session, base_id, topic)
        except LookupError:
            # A missing section at turn start falls back to the library. A section
            # removed during a turn no longer grants access to its old passages.
            return ([], []) if reading else (sources, None)
        if not filed:
            return sources, blocks
        # Whole-paper topics include sources linked by individual passages too.
        linked = set(filed) | set(session.scalars(
            select(SourceRevision.source_id)
            .join(ContentBlock, ContentBlock.revision_id == SourceRevision.id)
            .where(ContentBlock.id.in_(blocks))
        ))
        return [source for source in sources if source in linked], None

    @staticmethod
    def _approved_turn(
        session: Session, conversation: KnowledgeSession, approval_id: str,
    ) -> tuple[CreateSessionMessageInput, ActionCheckpoint, dict]:
        """A decision applies once, to the last paused answer in its original scope."""
        from gunther.tools.registry import RESUME_KINDS

        messages = conversation.messages
        if len(messages) < 2 or messages[-1].role != "assistant" or messages[-2].role != "user":
            raise SessionConflict("This conversation has no paused answer.")
        saved = json.loads(messages[-1].context_json or "{}")
        card = saved.get("pending_approval") or {}
        state = saved.get("action_resume")
        if not state or card.get("id") != approval_id:
            raise SessionConflict("This approval no longer belongs to the current turn.")
        row = ActionsStore().get_approval(session, approval_id)
        if row is None or row.session_id != conversation.id:
            raise LookupError("Approval not found for this conversation.")
        if row.kind not in RESUME_KINDS:
            raise SessionConflict("This decision does not resume an answer.")
        if row.status not in {"approved", "rejected", "consumed"}:
            raise SessionConflict("Decide this approval before continuing.")
        checkpoint = ActionCheckpoint.model_validate(state["checkpoint"])
        payload = CreateSessionMessageInput.model_validate(state["request"])
        if (
            not payload.use_tools or payload.content.strip() != messages[-2].content
            or row.knowledge_base_id != conversation.knowledge_base_id
            # The decision updates the displayed card's status and resolution time.
            # Bind both copies to the stored identity and exact reviewed payload.
            or any(
                saved_card.get("id") != row.id or saved_card.get("kind") != row.kind
                or saved_card.get("runId") != row.run_id
                or saved_card.get("sessionId") != row.session_id
                or saved_card.get("knowledgeBaseId") != row.knowledge_base_id
                or saved_card.get("payloadDigest") != row.payload_digest
                or canonical_digest(saved_card.get("payload")) != row.payload_digest
                for saved_card in (card, checkpoint.card)
            )
            or canonical_digest(json.loads(row.payload_json)) != row.payload_digest
            or state["selected"] != json.loads(conversation.selected_source_ids_json or "[]")
            or state["focus"] != conversation.focus_chapter_id
        ):
            raise SessionConflict("The approved payload or conversation scope has changed.")
        checkpoint.decision = row.status
        return payload, checkpoint, state

    def approved_message(
        self, session_id: str, approval_id: str,
    ) -> CreateSessionMessageInput:
        with self.sessions() as session:
            conversation, _ = self._turn_session(session, session_id, None)
            return self._approved_turn(session, conversation, approval_id)[0]

    def create_session_turn(
        self,
        session_id: str,
        payload: CreateSessionMessageInput,
        events: Callable[[dict], None] | None = None,
        stopping: Callable[[], bool] | None = None,
        *,
        tool_context: ToolContext | None = None,
        library_root: Path | None = None,
        approval_id: str | None = None,
    ) -> ConversationTurnOut:
        # Refused before anything runs.
        if payload.use_tools != (tool_context is not None) or (approval_id and not tool_context):
            raise ValueError("Tools require an authorized desktop turn.")
        if tool_context is not None and not approval_id:
            _require_runner(tool_context)
        skill = None
        if payload.skill:
            command = payload.skill.strip().lstrip("/")
            skill = ask_skills().get(command) or load_workspace_skills(library_root)[0].get(command)
            if skill is None:
                raise ValueError(f"Unknown skill: /{payload.skill.strip().lstrip('/')}")
        resume = None
        staging_notes = []
        if not approval_id:
            self._catch_up_brief(session_id)
        # Prepare the evidence and flush the scope only as this transaction closes.
        with session_scope(self.sessions) as session, session.no_autoflush:
            knowledge_session, library = self._turn_session(
                session, session_id, payload.expected_knowledge_base_id,
            )
            prepared_owner = knowledge_session.knowledge_base_id
            messages = knowledge_session.messages
            if approval_id:
                saved_payload, resume, state = self._approved_turn(
                    session, knowledge_session, approval_id,
                )
                if saved_payload != payload or state["method"] != canonical_digest(
                    asdict(skill) if skill else None
                ):
                    raise SessionConflict("The paused request changed.")
            else:
                self._apply_session_scope(session, knowledge_session, payload)

            prior = messages[:-2] if resume else messages
            question = payload.content.strip()
            history = conversation_history(prior, latest=question)
            selected_source_ids = json.loads(knowledge_session.selected_source_ids_json or "[]")
            scoped_source_ids, block_scope = self._ask_selection(
                session, knowledge_session, selected_source_ids, payload.knowledge_base_ids,
                reading=bool(resume),
            )
            if tool_context is not None:
                from gunther.tools.staging import safe_name

                tool_context.session_id = session_id
                tool_context.knowledge_base_id = prepared_owner
                tool_context.use_web = payload.web
                tool_context.attached_folder_ids = payload.attached_folder_ids
                tool_context.enabled_mcp_server_ids = payload.enabled_mcp_server_ids
                if resume:
                    tool_context.message_id = messages[-1].id
                else:
                    tool_context.message_id = _id("msg")
                tool_context.work_root = tool_context.work_root / safe_name(tool_context.message_id)
                pins = {
                    source_id: (revision, digest)
                    for source_id, revision, digest in session.execute(
                        select(Source.id, SourceIndexHead.revision_id, Source.content_hash)
                        .outerjoin(SourceIndexHead, SourceIndexHead.source_id == Source.id)
                        .where(Source.id.in_(scoped_source_ids))
                    )
                }
                if resume:
                    # Earlier pauses pinned only the revision ID.
                    saved_pins = state["pins"]
                    if (
                        not set(state["sources"]).issubset(scoped_source_ids)
                        or any(
                            key not in pins or (
                                tuple(value) != pins[key] if isinstance(value, list)
                                else value != pins[key][0]
                            )
                            for key, value in saved_pins.items()
                        )
                        or state["blocks"] != block_scope
                    ):
                        raise SessionConflict("The selected sources changed while paused.")
                    scoped_source_ids = state["sources"]
                    pins = {key: pins[key] for key in scoped_source_ids}
                tool_context.allowed_knowledge_base_ids = (
                    (payload.knowledge_base_ids or None)
                    if prepared_owner == HOME_SCOPE else [prepared_owner]
                )
                # A passage-only topic never grants access to the rest of a document.
                tool_context.allowed_source_ids = scoped_source_ids if block_scope is None else []
                tool_context.pinned_revisions = pins if block_scope is None else {}
                if block_scope is None:
                    if selected_source_ids:
                        staged = [s for s in selected_source_ids if s in pins]
                    else:
                        staged = scoped_source_ids[:IMPLICIT_INPUT_LIMIT]
                        if len(scoped_source_ids) > IMPLICIT_INPUT_LIMIT:
                            staging_notes.append(
                                f"Initially staged the first {IMPLICIT_INPUT_LIMIT} sources. "
                                "Further library reads can add inputs for Python."
                            )
                        if any(pins[s][0] is None for s in staged):
                            staged = [s for s in staged if pins[s][0] is not None]
                            staging_notes.append("Skipped sources without a current reading.")
                    tool_context.source_ids = state.get("staged", staged) if resume else staged
                # A link handed off from Feeds or pasted earlier is user-supplied
                # independently of whether public web search is enabled on this turn.
                for text in [question, *(turn.content for turn in history if turn.role == "user")]:
                    tool_context.given_urls.update(
                        link.rstrip(".,;)") for link in re.findall(
                            r"""https?://[^\s<>"']+""", text, re.IGNORECASE,
                        )
                    )
                for pair in session.execute(
                    select(WebSnapshot.original_url, WebSnapshot.final_url)
                    .where(WebSnapshot.source_id.in_(scoped_source_ids))
                ):
                    tool_context.given_urls.update(pair)

            def live_selection(db: Session) -> tuple[list[str], list[str] | None]:
                current = db.get(KnowledgeSession, session_id)
                if (
                    current is None or current.archived
                    or current.knowledge_base_id != prepared_owner
                ):
                    return [], []
                return self._ask_selection(
                    db, current, json.loads(current.selected_source_ids_json or "[]"),
                    payload.knowledge_base_ids, reading=True,
                )

            scope = replace(
                self._library_scope(session, scoped_source_ids, block_scope), live=live_selection,
            )
            scoped_sources = (
                list(
                    session.scalars(
                        select(Source)
                        .where(Source.id.in_(scoped_source_ids))
                        .order_by(Source.created_at.desc())
                    ).all()
                )
                if scoped_source_ids
                else []
            )
            available_assertions = scope.assertions

            web_tool, web_off_reason = self._web_tool(payload.web)
            about = f"{library.title}: {library.question}" if library else "all your libraries"
            offered = []
            notes = []
            if tool_context is not None and skill and "library.organize" in skill.tools:
                notes.append(_filing_inventory(
                    session, prepared_owner, scoped_sources, payload.knowledge_base_ids,
                ))
            if scoped_source_ids:
                offered.append(
                    self._library_tool(scope, about, base_id=library.id if library else None)
                )
            else:
                notes.append("there is no library to search here")
            if web_tool:
                offered.append(web_tool)
            stored = briefs.load(knowledge_session.brief_json)
            everything, numbered = _pool_state(messages, resumed=messages[-1] if resume else None)
            # Only what this question may read: a library source that is out of scope now
            # (another library was picked, a source was removed) stays out of the answer.
            in_scope = set(scoped_source_ids)
            allowed_blocks = set(block_scope) if block_scope is not None else None
            pool = []
            for item in everything:
                citation = item.citation
                if item.kind == "library":
                    if citation.source_id not in in_scope:
                        continue
                    if allowed_blocks is not None:
                        if citation.block_id not in allowed_blocks:
                            continue
                        # Earlier reads may have spanned more than the current topic.
                        if item.context and (not citation.support_spans or any(
                            span.get("blockId") not in allowed_blocks
                            for span in citation.support_spans
                        )):
                            item = evidence_from_citation(citation.model_copy(
                                update={"support_text": None, "support_spans": []}
                            ))
                pool.append(item)
            if web_off_reason and not pool and (payload.web or not offered):
                notes.append(f"the web was not searched: {web_off_reason}")
            eligible_refs = {item.ref for item in pool}
            requested = _requested_refs(question, prior)
            for display, ref in requested.items():
                if display != ref and ref in eligible_refs:
                    notes.append(f"The last answer displayed pool [{ref}] as [{display}].")
            toolbox = Toolbox(
                tuple(offered),
                tuple(notes),
                reader=self._ask_reader(web_tool is not None and not payload.use_tools, scope),
                inspector=self._ask_inspector(scope) if scoped_source_ids else None,
                targeted_reader=self._ask_targeted_reader(scope) if scoped_source_ids else None,
            )
            scoped_brief = stored.brief.model_copy(update={"settled": [
                settled for settled in stored.brief.settled
                if settled.by != "sources" or (settled.refs and set(settled.refs) <= eligible_refs)
            ]})

        if tool_context is not None and (not resume or resume.decision != "rejected"):
            from gunther.tools.folders_tool import snapshot_folders
            from gunther.tools.registry import build_tool_registry
            from gunther.tools.staging import stage_library_inputs

            if resume:
                _require_runner(tool_context)
            else:
                tool_context.work_root.mkdir(parents=True, mode=0o700)
                snapshot_folders(tool_context)
                with self.sessions() as db:
                    stage_library_inputs(
                        db, source_ids=tool_context.source_ids, knowledge_base_id=prepared_owner,
                        work_root=tool_context.work_root, asset_service=tool_context.asset_service,
                        include_originals=bool(selected_source_ids),
                        pinned_revisions=tool_context.pinned_revisions,
                        allowed_knowledge_base_ids=tool_context.allowed_knowledge_base_ids,
                    )
            registry = build_tool_registry(tool_context)
            actions = registry.as_evidence_tools()
            tool_context.tainted_by_external = bool(
                tool_context.tainted_by_external or (resume and resume.tainted)
                or history or pool or scoped_sources or payload.attached_folder_ids
                or (skill and skill.source == "workspace")
                or any(tool.kind == "mcp" for tool in actions)
            )
            instructions = list(staging_notes)
            if tool_context.attached_folder_ids:
                instructions.append(
                    "Attached folder IDs: " + ", ".join(tool_context.attached_folder_ids)
                )
            if tool_context.source_ids:
                instructions.append(
                    f"Staged {len(tool_context.source_ids)} library sources in inputs/index.json"
                )
            toolbox = replace(
                toolbox, tools=(*toolbox.tools, *actions),
                notes=(*toolbox.notes, *instructions),
            )

        # Settings → Developer: keep how this answer is made, step by step.
        kept = trace.Trace() if self.tracing else None
        with usage.job("ask", ref=session_id), trace.tracing(kept):
            response = self._answer(
                question,
                history,
                toolbox,
                payload.model,
                payload.effort,
                events,
                pool,
                payload.style,
                numbered,
                brief=briefs.render(scoped_brief, stored.edited),
                skill=skill,
                budget=payload.budget,
                stopping=stopping,
                cache_key=hashlib.sha256(f"ask:{session_id}".encode()).hexdigest(),
                tool_context=tool_context, resume=resume, requested_refs=set(requested.values()),
            )
        citations = [_citation(item) for item in response.evidence]
        clipped = len(response.reasoning or "") >= MAX_KEPT_REASONING
        context = ConversationContextOut(
            knowledge_base_ids=(
                payload.knowledge_base_ids
                if knowledge_session.knowledge_base_id == HOME_SCOPE else None
            ),
            sources_considered=len(scoped_sources),
            assertions_considered=len(available_assertions),
            verified_assertions=sum(item.status == "verified" for item in available_assertions),
            retrieval_mode="selected" if selected_source_ids else "all",
            responder_mode="model",
            model=response.model_ref,
            model_label=response.model_label,
            effort=response.effort,
            effort_label=response.effort_label,
            notes=[*staging_notes, *response.notes],
            reasoning=None if clipped else response.reasoning,
            style=payload.style if payload.style in STYLES else DEFAULT_STYLE,
            steps=[step.out() for step in response.steps],
            web_searched=any(step.tool == "search_web" for step in response.steps),
            searched=response.searched,
            key_results_used=response.key_results_used,
            checked=response.checked,
            support_notes=list(response.support_notes),
            coverage=response.coverage,
            budget_usage=response.budget_usage,
            work=_work_out(response.work, response.evidence),
            skill=(
                {
                    "name": response.skill.name,
                    "version": response.skill.version,
                    "title": response.skill.title,
                    "auto": False,
                }
                if response.skill
                else None
            ),
            research=response.research,
            rework=response.rework,
            tools_enabled=payload.use_tools,
            tool_runs=response.tool_runs,
            deliverables=response.deliverables,
            pending_approval=response.pending_approval,
        )
        stored_context = context.model_dump(mode="json")
        if clipped:
            stored_context["reasoningClipped"] = True
        if response.checkpoint:
            # Private server state is omitted by ConversationContextOut on reads.
            stored_context["action_resume"] = {
                "request": payload.model_copy(update={
                    "model": response.model_ref, "effort": response.effort,
                    "expected_knowledge_base_id": prepared_owner,
                }).model_dump(mode="json", exclude_unset=True),
                "checkpoint": response.checkpoint.model_dump(mode="json"),
                "method": canonical_digest(asdict(skill) if skill else None),
                "selected": selected_source_ids, "focus": knowledge_session.focus_chapter_id,
                "sources": scoped_source_ids, "pins": pins, "blocks": block_scope,
                "staged": tool_context.source_ids,
            }
        if events:
            events({"type": "saving"})  # a reader who left by now gets nothing saved

        with session_scope(self.sessions) as session:
            session.connection().exec_driver_sql("BEGIN IMMEDIATE")
            knowledge_session, library = self._turn_session(session, session_id, prepared_owner)
            now = utc_now()
            if approval_id:
                self._approved_turn(session, knowledge_session, approval_id)
                user_message, assistant_message = knowledge_session.messages[-2:]
            else:
                user_message = SessionMessage(
                    id=_id("msg"), session_id=session_id, role="user", content=question,
                    created_at=now,
                )
                assistant_message = SessionMessage(
                    id=tool_context.message_id if tool_context else _id("msg"),
                    session_id=session_id, role="assistant",
                    created_at=now + timedelta(microseconds=1),
                )
                knowledge_session.messages.extend([user_message, assistant_message])
            assistant_message.content = response.content
            assistant_message.citations_json = json.dumps(
                [item.model_dump() for item in citations], ensure_ascii=False,
            )
            assistant_message.context_json = json.dumps(stored_context, ensure_ascii=False)
            if knowledge_session.title == "New session":
                title = re.sub(r"\s+", " ", question)
                knowledge_session.title = title[:62] + ("…" if len(title) > 62 else "")
            if not response.pending_approval:
                knowledge_session.summary = re.sub(r"\s+", " ", response.content)[:220]
            knowledge_session.updated_at = now
            session.flush()
            if library is not None and library.id != HOME_SCOPE and not response.pending_approval:
                key_result_origins.enqueue_answer(session, library.id, assistant_message)
            if kept is not None and not response.pending_approval:
                self._keep_trace(session, assistant_message.id, kept)
            results = key_results.origin_states(session, "answer", [assistant_message.id])
            user_out, assistant_out = self._messages_out(
                session, knowledge_session.knowledge_base_id, [user_message, assistant_message],
                results,
            )
            turn = ConversationTurnOut(
                session=self._session_summary(knowledge_session),
                user_message=user_out,
                assistant_message=assistant_out,
            )
        if response.pending_approval and events:
            events({"type": "approval", "approval": response.pending_approval})
        return turn

    def _keep_trace(self, session: Session, message_id: str, kept: trace.Trace) -> None:
        """Save how an answer was made; only the latest traces stay."""

        text = json.dumps(kept.out(), ensure_ascii=False)
        session.add(MessageTrace(message_id=message_id, trace_json=text))
        session.flush()
        stale = session.scalars(
            select(MessageTrace.message_id)
            .order_by(MessageTrace.created_at.desc())
            .offset(KEPT_TRACES)
        ).all()
        if stale:
            session.execute(delete(MessageTrace).where(MessageTrace.message_id.in_(stale)))

    def message_trace(self, session_id: str, message_id: str) -> dict | None:
        """How an answer in this conversation was made, if it was kept."""

        with session_scope(self.sessions) as session:
            row = session.scalar(
                select(MessageTrace)
                .join(SessionMessage, SessionMessage.id == MessageTrace.message_id)
                .where(
                    MessageTrace.message_id == message_id,
                    SessionMessage.session_id == session_id,
                )
            )
            return json.loads(row.trace_json) if row else None

    def record_interrupted_question(
        self,
        session_id: str,
        payload: CreateSessionMessageInput,
        reason: Literal["stopped", "failed"],
        failure: AskFailure | None = None,
    ) -> str | None:
        """Keep an interrupted question in the history and return its saved ID."""

        text = payload.content.strip()
        if not text:
            return None
        with session_scope(self.sessions) as session:
            session.connection().exec_driver_sql("BEGIN IMMEDIATE")
            knowledge_session = session.scalar(
                self._session_query().where(KnowledgeSession.id == session_id)
            )
            if knowledge_session is None:
                return None
            check_session_owner(
                knowledge_session.knowledge_base_id, payload.expected_knowledge_base_id,
            )
            if knowledge_session.archived:
                return None
            now = utc_now()
            context = ConversationContextOut(
                interrupted=reason,
                knowledge_base_ids=(
                    payload.knowledge_base_ids
                    if knowledge_session.knowledge_base_id == HOME_SCOPE else None
                ),
            )
            if failure is not None:
                context.model_error = str(failure)
                context.ask_failure = {
                    "needsModel": failure.needs_model,
                    "hasTrace": failure.kept_trace is not None,
                    "options": payload.model_dump(
                        mode="json", by_alias=True, exclude_unset=True,
                        exclude={"content", "model", "effort", "expected_knowledge_base_id"},
                    ),
                }
            message = SessionMessage(
                id=_id("msg"), session_id=knowledge_session.id, role="user",
                content=text, context_json=context.model_dump_json(), created_at=now,
            )
            knowledge_session.messages.append(message)
            if knowledge_session.title == "New session":
                title = re.sub(r"\s+", " ", text)
                knowledge_session.title = title[:62] + ("…" if len(title) > 62 else "")
            knowledge_session.updated_at = now
            if failure is not None and failure.kept_trace is not None:
                session.flush()
                self._keep_trace(session, message.id, failure.kept_trace)
            return message.id

    def session_library(self, session_id: str) -> str | None:
        """The library a conversation belongs to (``@home`` for Home), None when missing."""

        with session_scope(self.sessions) as session:
            return session.scalar(
                select(KnowledgeSession.knowledge_base_id).where(KnowledgeSession.id == session_id)
            )
