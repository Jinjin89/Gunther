"""Own Ask sessions, briefs, streamed turns and interrupted questions."""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field, replace
from datetime import timedelta
from typing import Literal

from sqlalchemy import delete, select
from sqlalchemy.orm import Session, selectinload

from gunther import brief as briefs
from gunther import key_result_origins, key_results, trace, usage
from gunther.agent import DEFAULT_STYLE, STYLES, AskAgent, ClippedTurn, history_start
from gunther.artifact_workspace import evidence_from_citation
from gunther.ask_research import Notes as Work
from gunther.citations import has_checker_marks, rewrite_citations
from gunther.database import session_scope
from gunther.evidence import Evidence, Toolbox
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
    SourceRevision,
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
from gunther.skillbook import AskSkill, ask_skills
from gunther.topics import topic_block_ids, topic_source_ids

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


# At the historical clipping boundary we omit the reasoning and flag incomplete replay.
MAX_KEPT_REASONING = 60_000


# Traces of the latest answers kept for Settings → Developer; older ones are dropped.
KEPT_TRACES = 200


def _history_messages(messages: list[SessionMessage]) -> list[SessionMessage]:
    return [
        message for message in messages
        if message.role in {"assistant", "user"}
        and not (
            message.role == "user"
            and '"interrupted"' in (message.context_json or "")
            and json.loads(message.context_json).get("interrupted")
        )
    ]


def conversation_history(messages: list[SessionMessage]) -> list[Turn]:
    """Replay only complete reasoning from the model that wrote the answer."""
    turns = []
    for message in _history_messages(messages):
        if message.role == "user":
            turns.append(Turn("user", message.content))
        else:
            context = json.loads(message.context_json or "{}")
            reasoning = context.get("reasoning")
            # Legacy values exactly at the old storage cap may have been sliced.
            clipped = context.get("reasoningClipped") or len(reasoning or "") >= MAX_KEPT_REASONING
            turn = ClippedTurn if clipped else Turn
            turns.append(turn(
                "assistant", _in_pool_numbers(message), context.get("model"),
                None if clipped else reasoning,
            ))
    return turns


def _uncovered_history(
    messages: list[SessionMessage], history: Sequence[Turn], stored: briefs.Stored,
) -> list[Turn]:
    """Keep earlier exchanges unless the stored brief demonstrably covers them."""
    split = history_start(history)
    if not split:
        return []
    eligible = _history_messages(messages)
    through = next((i for i, m in enumerate(eligible) if m.id == stored.through), -1)
    if (
        stored.coverage_version < briefs.COVERAGE_VERSION or briefs.empty(stored.brief)
        or through < 0
    ):
        return list(history[:split])
    missing = set(stored.gaps + stored.partial)
    uncovered = []
    for i, turn in enumerate(history[:split]):
        answer = i + 1 if turn.role == "user" else i
        paired = (
            0 < answer < split and eligible[answer].role == "assistant"
            and eligible[answer - 1].role == "user"
        )
        if not paired or answer > through or eligible[answer].id in missing:
            uncovered.append(turn)
    return uncovered


def _in_pool_numbers(message: SessionMessage) -> str:
    """An answer as the model should read it: its [1], [2]… (numbered per answer, in the
    order of its source list) turned back into the conversation pool's numbers, which
    are what the model is shown for every source. Answers from before the pool have no
    such numbers, so their markers are left out."""

    refs = [item.get("ref") for item in json.loads(message.citations_json or "[]")]

    def replace(label: str, numbers: list[str], lead: str) -> str:
        found = [f"[{refs[at]}]" for number in numbers
                 if 0 <= (at := int(number) - 1) < len(refs) and refs[at] is not None]
        if not found:
            return ""
        if label == "d":
            return f"{lead or ' '}(disputed by {''.join(found)})"
        return f"{lead}{''.join(found)}"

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

    held: dict[int, Evidence] = {}
    for message in messages:
        if message.role != "assistant":
            continue
        for item in json.loads(message.citations_json or "[]"):
            ref = item.get("ref")
            if ref is None:
                continue
            current = evidence_from_citation(ConversationCitationOut.model_validate(item))
            # A later answer can expand an existing card or bind its legacy anchor.
            # A plain repeat should never discard the latest saved read.
            previous = held.get(ref)
            if previous is None or current.context or not previous.context:
                held[ref] = current
    return [held[ref] for ref in sorted(held)]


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
            messages = _history_messages(knowledge_session.messages)
            through = next((i for i, m in enumerate(messages) if m.id == stored.through), -1)
            pending = next((
                i for i, m in enumerate(messages)
                if i and m.role == "assistant" and messages[i - 1].role == "user"
                and (i > through or m.id in stored.gaps)
            ), None)
            if pending is None:
                return self._brief_out(stored)
            question, answered = messages[pending - 1].content, messages[pending]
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
        return self._save_brief(session_id, updated, expect=stored)

    def _save_brief(
        self, session_id: str, stored: briefs.Stored, expect: briefs.Stored
    ) -> BriefOut:
        """Publish only if the brief has neither been edited nor folded further."""

        with session_scope(self.sessions) as session:
            session.connection().exec_driver_sql("BEGIN IMMEDIATE")
            knowledge_session = self._brief_session(session, session_id)
            current = briefs.load(knowledge_session.brief_json)
            if current != expect:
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
        earlier_history: Sequence[Turn] = (),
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
                cache_key=cache_key, earlier_history=earlier_history,
            )
        except ModelError as error:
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

    def create_session_turn(
        self,
        session_id: str,
        payload: CreateSessionMessageInput,
        events: Callable[[dict], None] | None = None,
        stopping: Callable[[], bool] | None = None,
    ) -> ConversationTurnOut:
        # Refused before anything runs.
        skill = None
        if payload.skill:
            skill = ask_skills().get(payload.skill.strip().lstrip("/"))
            if skill is None:
                raise ValueError(f"Unknown skill: /{payload.skill.strip().lstrip('/')}")
        self._catch_up_brief(session_id)
        # Prepare the evidence and flush the scope only as this transaction closes.
        with session_scope(self.sessions) as session, session.no_autoflush:
            knowledge_session, library = self._turn_session(
                session, session_id, payload.expected_knowledge_base_id,
            )
            prepared_owner = knowledge_session.knowledge_base_id
            self._apply_session_scope(session, knowledge_session, payload)

            selected_source_ids = json.loads(knowledge_session.selected_source_ids_json or "[]")
            scoped_source_ids, block_scope = self._ask_selection(
                session, knowledge_session, selected_source_ids, payload.knowledge_base_ids,
            )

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
            if scoped_source_ids:
                offered.append(
                    self._library_tool(scope, about, base_id=library.id if library else None)
                )
            else:
                notes.append("there is no library to search here")
            if web_tool:
                offered.append(web_tool)
            else:
                notes.append(f"the web was not searched: {web_off_reason}")
            toolbox = Toolbox(
                tuple(offered),
                tuple(notes),
                reader=self._ask_reader(web_tool is not None, scope),
                inspector=self._ask_inspector(scope) if scoped_source_ids else None,
                targeted_reader=self._ask_targeted_reader(scope) if scoped_source_ids else None,
            )
            history = conversation_history(knowledge_session.messages)
            stored = briefs.load(knowledge_session.brief_json)
            earlier = _uncovered_history(knowledge_session.messages, history, stored)
            question = payload.content.strip()
            everything = conversation_pool(knowledge_session.messages)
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
            eligible_refs = {item.ref for item in pool}
            scoped_brief = stored.brief.model_copy(update={"settled": [
                settled for settled in stored.brief.settled
                if settled.by != "sources" or (settled.refs and set(settled.refs) <= eligible_refs)
            ]})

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
                max((item.ref or 0 for item in everything), default=0),
                brief=briefs.render(scoped_brief, stored.edited),
                earlier_history=earlier,
                skill=skill,
                budget=payload.budget,
                stopping=stopping,
                cache_key=hashlib.sha256(f"ask:{session_id}".encode()).hexdigest(),
            )
        citations = [
            item.payload[0].model_copy(update={"ref": item.ref}) for item in response.evidence
        ]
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
            notes=list(response.notes),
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
        )
        if events:
            events({"type": "saving"})  # a reader who left by now gets nothing saved

        with session_scope(self.sessions) as session:
            session.connection().exec_driver_sql("BEGIN IMMEDIATE")
            knowledge_session, library = self._turn_session(session, session_id, prepared_owner)
            now = utc_now()
            user_message = SessionMessage(
                id=_id("msg"),
                session_id=knowledge_session.id,
                role="user",
                content=question,
                created_at=now,
            )
            assistant_message = SessionMessage(
                id=_id("msg"),
                session_id=knowledge_session.id,
                role="assistant",
                content=response.content,
                citations_json=json.dumps(
                    [item.model_dump() for item in citations], ensure_ascii=False
                ),
                context_json=(
                    json.dumps({**context.model_dump(mode="json"), "reasoningClipped": True})
                    if clipped else context.model_dump_json()
                ),
                created_at=now + timedelta(microseconds=1),
            )
            knowledge_session.messages.extend([user_message, assistant_message])
            if knowledge_session.title == "New session":
                title = re.sub(r"\s+", " ", question)
                knowledge_session.title = title[:62] + ("…" if len(title) > 62 else "")
            knowledge_session.summary = re.sub(r"\s+", " ", response.content)[:220]
            knowledge_session.updated_at = now
            session.flush()
            if library is not None and library.id != HOME_SCOPE:
                key_result_origins.enqueue_answer(session, library.id, assistant_message)
            if kept is not None:
                self._keep_trace(session, assistant_message.id, kept)
            results = key_results.origin_states(session, "answer", [assistant_message.id])
            user_out, assistant_out = self._messages_out(
                session, knowledge_session.knowledge_base_id, [user_message, assistant_message],
                results,
            )
            return ConversationTurnOut(
                session=self._session_summary(knowledge_session),
                user_message=user_out,
                assistant_message=assistant_out,
            )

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
