"""The Artifacts agent's workspace: what one conversation holds while it makes reports and slides.

A conversation keeps one *brief* (what the user wants; every line is marked as the user's own
words, as typed in the panel, or as the agent's guess), one *pool* of sources, each under a
number it keeps for the whole conversation, and one *work* per artifact (a deck or a report):
the approach, the material cards, the outline, and the parts (a slide or a section each) with
what the Checker found in them. See docs/OUTPUTS.md.

What is out of date is **computed**, never remembered as a mark. Each step keeps a digest of
what it was made from (the brief's fields, the approach, a part's outline item and cards) and is
out of date when that is not what it would be made from now. A check is out of date when the
text it checked is no longer the part's text. Nothing here calls a model.

Two numberings meet here. The *pool* numbers are fixed for the conversation, and a work's parts
cite them. A saved version numbers the passages it cites 1, 2, 3 in reading order, as its text
shows; ``Work.version_map[n - 1]`` is the pool number of the version's number n.
"""

from __future__ import annotations

import difflib
import hashlib
import json
import logging
import re
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field, replace
from typing import Any, Literal, get_args
from uuid import uuid4

from pydantic import BaseModel, Field, ValidationError, model_validator

from gunther.brief import is_substring_quote
from gunther.checks import (
    Verdicts,
    complete,
    coverage_of,
    issue_view,
    map_refs,
    merge_verdicts,
    read_verdicts,
)
from gunther.citations import (
    citation_numbers,
    marker_spans,
    rewrite_citations,
    sentence_spans,
    trailing_markers_end,
)
from gunther.evidence import Evidence
from gunther.markup import Markup, parse_markup
from gunther.model_profiles import Effort
from gunther.output_shapes import OutputUnit
from gunther.output_types import (
    DECK_USES,
    OUTPUT_TYPES,
    SHAPES,
    OutputLength,
    ShapeId,
    output_type_for,
)
from gunther.outputs import (
    Pool,
    Spec,
    _marked,
    document_units,
    heading_of,
    layout_of,
    section_hash,
    split_document,
)
from gunther.schemas import (
    PLAN_LINE_LENGTH,
    PLAN_LINE_LIMIT,
    ArtifactAudience,
    ArtifactMark,
    ArtifactOut,
    ConversationCitationOut,
    OutlineItem,
    OutputScope,
    PlanAttemptOut,
    PlanBasis,
    PlanCountEditInput,
    PlanLineInput,
    PlanLines,
    PlanPartField,
    PlanPreferencesOut,
    PreferenceLineOut,
    VoicePair,
)
from gunther.slide_scene import rebind_graphics_hash

logger = logging.getLogger(__name__)

# Sources one conversation may hold (``AgentLimits.pool``).
POOL_LIMIT = 160
# Lines the brief keeps of each list (constraints, open questions).
MAX_LINES = PLAN_LINE_LIMIT
# Who a work is for when the brief does not say.
DEFAULT_AUDIENCE = "scientist"

Mark = ArtifactMark
Kind = ShapeId
PartState = Literal["ok", "not_written", "out_of_date", "not_checked"]

# Read old workspace specs and their stored approach inputs. Decks had a single type.
_LEGACY_REPORT_TYPES = {
    "what": "report",
    "guide": "report",
    "which": "briefing",
    "learn": "study_guide",
}
_SPEC_LINES = ("use", "length", "output_type")
_PREFERENCE_FIELDS = ("emphasize", "avoid")
CONVERSATION_PENDING = "$conversation"


# The workspace ---------------------------------------------------------------------------------


class Line(BaseModel):
    """One line of the brief, and whose it is: ``you`` said it in a message, ``edited`` was
    typed in the panel, ``guessed`` is the agent's. A model never changes the first two."""

    text: str = Field(max_length=PLAN_LINE_LENGTH)
    mark: Mark = "guessed"


class ConversationBrief(PlanPreferencesOut):
    """What the conversation is for. It belongs to the conversation, not to one artifact."""

    goal: Line | None = None  # what the work is about, and what it is for
    audience: Line | None = None  # free text: "lab members", "first-year students"
    constraints: list[Line] = Field(default_factory=list, max_length=MAX_LINES)
    open: list[Line] = Field(default_factory=list, max_length=MAX_LINES)


class WorkSpec(BaseModel):
    """What the brief says about one artifact."""

    kind: Kind
    use: Line | None = None  # decks: "talk" | "read"
    length: Line | None = None  # "10 minutes", "about 12 slides", "3 pages"
    output_type: Line | None = None
    language: str | None = None
    theme: str | None = None
    design_version: int | None = None
    focus: str | None = None  # None lets older work retain the brief's goal
    requested_title: str | None = None
    audience_choice: ArtifactAudience | None = None
    scope: OutputScope | None = None
    web: bool = False
    voices: VoicePair | None = None
    model_ref: str | None = None
    effort: Effort | None = None

    @property
    def chosen_output_type(self) -> str | None:
        line = self.output_type
        return line.text if line and line.mark != "guessed" else None


class CardRec(BaseModel):
    """A claim and its evidence, with a stable id."""

    id: str  # "C1", "C2"…: stable within the work
    claim: str
    refs: list[int] = Field(default_factory=list)  # pool numbers
    type: str = ""
    note: str = ""
    evidence: str = ""
    role: str = ""
    scope: str = ""
    units: str = ""


class ItemRec(BaseModel):
    """One planned part: what the outline says a slide or section is for."""

    id: str  # "p1", "p2"…: stable, never reused
    heading: str
    goal: str = ""
    message: str = ""
    question: str = ""
    requires: list[str] = Field(default_factory=list)
    layout: str = ""  # decks
    link: str = ""  # reports: how it follows the one before
    design: dict[str, str] | None = None
    layout_locked: bool = False
    design_locked: bool = False
    design_attempted: bool = False
    cards: list[str] = Field(default_factory=list)  # card ids
    refs: list[int] = Field(default_factory=list)  # pool numbers planned for it
    required_refs: list[int] = Field(default_factory=list)
    queries: list[str] = Field(default_factory=list)
    notes: str = ""
    edited_fields: list[PlanPartField] = Field(default_factory=list)


class PartRec(BaseModel):
    """A slide or section as written, and what was found in it."""

    text: str  # as written, citing pool numbers
    inputs: str  # the digest it was written from (``digest_part_inputs``)
    checked: str | None = None  # section_hash of the text its check is for
    verdicts: Verdicts | None = None

    @model_validator(mode="before")
    @classmethod
    def _read_check(cls, value: Any) -> Any:
        if isinstance(value, dict) and "verdicts" not in value and value.get("issues") is not None:
            return {**value, "verdicts": read_verdicts(value, _marked(value["text"]).body)}
        return value

    @property
    def issues(self) -> list[dict] | None:
        return None if self.verdicts is None else issue_view(self.verdicts)

    @property
    def coverage(self) -> dict | None:
        if self.verdicts is None:
            return None
        return coverage_of(self.verdicts, self.checked or section_hash(self.text))


class PlanProposalRecord(BaseModel):
    summary: str
    angle: str
    coverage: PlanLines = Field(default_factory=list)
    count: PlanCountEditInput = Field(default_factory=lambda: PlanCountEditInput(mode="auto"))
    target_minutes: float | None = None


class PlanAttemptRecord(PlanAttemptOut):
    server_boot_id: str
    attempt_id: str


class PlanApprovalRecord(BaseModel):
    request_id: str
    attempt_id: str
    user_message_id: str
    revision: str
    material_key: str
    approved_at: str
    first_version_id: str | None = None


class PlanRecord(BaseModel):
    id: str
    epoch: int = Field(default=0, ge=0)
    basis: PlanBasis = "assistant"
    round_message_ids: list[str] = Field(default_factory=list)
    order_edited: bool = False
    coverage_edited: bool = False
    reviewed_material_key: str | None = None
    proposal: PlanProposalRecord | None = None
    attempt: PlanAttemptRecord | None = None
    approval: PlanApprovalRecord | None = None
    updated_at: str = ""


class Work(BaseModel):
    """One artifact in the conversation, and everything that was kept while making it."""

    key: str  # the lineage id; "draft_<uuid>" before the first save
    spec: WorkSpec
    build_key: str | None = None  # identifies the request that can retry this draft
    title: str = ""
    approach: dict | None = None  # the fields of Approach.out()
    approach_inputs: str = ""
    approach_fixed: dict[str, str] = Field(default_factory=dict)  # fields the user typed
    approach_top: int = 0  # the highest pool number when the approach was written
    cards: list[CardRec] = Field(default_factory=list)
    outline: list[ItemRec] = Field(default_factory=list)
    outline_inputs: str = ""
    outline_review: dict | None = None
    parts: dict[str, PartRec] = Field(default_factory=dict)  # by item id
    version_id: str | None = None  # the version this work matches
    version_map: list[int] = Field(default_factory=list)  # version number n → version_map[n-1]
    skipped: list[dict] = Field(default_factory=list)  # the skill's notes since the last save
    next_card: int = 1
    next_item: int = 1
    plan: PlanRecord | None = None
    studio_progress: dict[str, Any] | None = Field(
        default=None, exclude_if=lambda value: value is None,
    )

    @model_validator(mode="before")
    @classmethod
    def read_legacy_progress(cls, data: Any) -> Any:
        approach = data.get("approach") if isinstance(data, dict) else None
        if not isinstance(approach, dict) or "studio_progress" not in approach:
            return data
        approach = dict(approach)
        progress = approach.pop("studio_progress")
        converted = {**data, "approach": approach or None}
        if "studio_progress" not in data and isinstance(progress, dict):
            converted["studio_progress"] = progress
        return converted

    @model_validator(mode="before")
    @classmethod
    def read_legacy_structure(cls, data: Any) -> Any:
        spec = data.get("spec") if isinstance(data, dict) else None
        if not isinstance(spec, dict) or "structure" not in spec or "output_type" in spec:
            return data
        line = Line.model_validate(spec["structure"]) if spec["structure"] is not None else None
        chosen = line is not None and line.mark != "guessed"
        mapping = _LEGACY_REPORT_TYPES if spec.get("kind") == "report" and chosen else {}
        output_type = mapping.get(_same_words(line))
        choice = Line(text=output_type, mark=line.mark) if output_type and line else None
        converted = {**data, "spec": {**spec, "output_type": choice}}
        try:
            inputs = json.loads(data.get("approach_inputs") or "{}")
        except (TypeError, ValueError):
            return converted
        if isinstance(inputs, dict) and "structure" in inputs:
            previous = inputs.pop("structure")
            previous_type = next(
                (type_id for old, type_id in mapping.items() if _short(old) == previous), ""
            )
            inputs["output_type"] = _short(previous_type)
            converted["approach_inputs"] = json.dumps(inputs, sort_keys=True, separators=(",", ":"))
        return converted


class Pending(BaseModel):
    """A question the agent asked and has not had an answer to."""

    question: str
    options: list[str]
    message_id: str
    revision: str | None = None


def pending_target(work: Work | None = None, *, work_key: str | None = None) -> str:
    if work is not None:
        return work.plan.id if work.plan is not None else work.key
    return work_key or CONVERSATION_PENDING


class Workspace(BaseModel):
    """Everything a conversation keeps besides its messages and brief."""

    pool: list[dict] = Field(default_factory=list)  # citations; ``ref`` is the pool number
    works: list[Work] = Field(default_factory=list)
    refinement_scopes: dict[str, OutputScope] = Field(default_factory=dict)
    active: str | None = None  # a work key
    pending_by_target: dict[str, Pending] = Field(default_factory=dict)
    log: list[str] = Field(default_factory=list)  # the change log, oldest first
    asked_in_a_row: int = 0
    edit_version: int = Field(default=0, ge=0)

    @model_validator(mode="before")
    @classmethod
    def convert_pending(cls, data: Any) -> Any:
        if not isinstance(data, dict) or "pending_by_target" in data or not data.get("pending"):
            return data
        active = data.get("active")
        key = CONVERSATION_PENDING
        works = data.get("works")
        for work in works if isinstance(works, list) else []:
            if isinstance(work, Work) and work.key == active:
                key = pending_target(work)
                break
            if isinstance(work, dict) and isinstance(active, str) and work.get("key") == active:
                key = active
                plan = work.get("plan")
                if isinstance(plan, dict) and isinstance(plan.get("id"), str):
                    key = plan["id"] or key
                break
        return {**data, "pending_by_target": {key: data["pending"]}}

    @property
    def pending(self) -> Pending | None:
        """Compatibility view for the saved-work reader's selected target."""

        key = pending_target(active_work(self), work_key=self.active)
        return self.pending_by_target.get(key) or self.pending_by_target.get(CONVERSATION_PENDING)

    @pending.setter
    def pending(self, value: Pending | None) -> None:
        key = pending_target(active_work(self), work_key=self.active)
        if value is None:
            if key not in self.pending_by_target:
                key = CONVERSATION_PENDING
            self.pending_by_target.pop(key, None)
        else:
            self.pending_by_target[key] = value


def load_workspace(raw: str | None) -> Workspace:
    """A stored workspace. One that cannot be read starts again empty: what it held is
    derived from the versions, which are still there, and importing brings the works back."""

    try:
        return Workspace.model_validate_json(raw or "{}")
    except ValidationError:
        logger.warning("A stored artifact workspace could not be read", exc_info=True)
        return Workspace()


def dump_workspace(workspace: Workspace) -> str:
    return workspace.model_dump_json()


def load_brief(raw: str | None) -> ConversationBrief:
    """A stored brief; anything unreadable is an empty one."""

    try:
        return ConversationBrief.model_validate_json(raw or "{}")
    except ValidationError:
        logger.warning("A stored artifact brief could not be read", exc_info=True)
        return ConversationBrief()


def dump_brief(brief: ConversationBrief) -> str:
    return brief.model_dump_json()


def active_work(workspace: Workspace) -> Work | None:
    """The artifact the conversation is working on now."""

    return next((work for work in workspace.works if work.key == workspace.active), None)


def forget_works(workspace: Workspace, lineages: set[str]) -> bool:
    """Remove the works and their controls from this workspace view."""

    if not lineages:
        return False
    works = [work for work in workspace.works if work.key not in lineages]
    scopes = {
        key: scope for key, scope in workspace.refinement_scopes.items() if key not in lineages
    }
    lost_active = workspace.active in lineages
    changed = lost_active or len(works) != len(workspace.works) or (
        len(scopes) != len(workspace.refinement_scopes)
    )
    removed_targets = lineages | {
        pending_target(work) for work in workspace.works if work.key in lineages
    }
    for key in removed_targets:
        if workspace.pending_by_target.pop(key, None) is not None:
            changed = True
    workspace.works, workspace.refinement_scopes = works, scopes
    if lost_active:
        workspace.active = None
    return changed


# The pool and its numbers ---------------------------------------------------------------------


def evidence_from_citation(citation: ConversationCitationOut) -> Evidence:
    """A saved citation as a passage a model may cite again, under the number it has."""

    if citation.library_source_id is not None:
        citation = citation.model_copy(update={"library_source_id": None})
    return Evidence(
        kind=citation.kind,
        title=citation.source_title,
        text=citation.quote,
        locator=citation.locator,
        status=citation.status,
        confidence=citation.confidence,
        url=citation.url,
        ref=citation.ref,
        payload=(citation, None),
        context=citation.support_text or "",
        extraction_warnings=tuple(citation.extraction_warnings),
    )


def pool_from(workspace: Workspace) -> Pool:
    """The conversation's pool, each source under the number it has had since it joined."""

    pool = Pool(POOL_LIMIT)
    pool.restore(
        [
            evidence_from_citation(ConversationCitationOut.model_validate(item))
            for item in workspace.pool
        ]
    )
    return pool


def store_pool(workspace: Workspace, pool: Pool) -> None:
    """Keep the pool in the workspace: each source as a citation whose ``ref`` is its number."""

    workspace.pool = [
        item.payload[0].model_copy(update={"ref": item.ref}).model_dump(mode="json")
        for item in pool.items
    ]


def _adopt(pool: Pool, citations: Sequence[ConversationCitationOut]) -> list[int]:
    """The pool numbers of a version's citations, in the version's own order (its numbers 1,
    2, 3…). A passage the pool already holds keeps its number; any other joins under the next."""

    numbers: list[int] = []
    for citation in citations:
        held = pool.adopt(evidence_from_citation(citation.model_copy(update={"ref": None})))
        assert held.ref is not None  # the pool numbers everything it holds
        numbers.append(held.ref)
    return numbers


def _translate(text: str | Markup, version_map: Sequence[int]) -> tuple[str, list[int]]:
    """A version's text with its source numbers (``[1]``, ``[p:2]``…) turned into the pool's,
    and the numbers it had to leave out. A number the version has no source for is left out:
    kept as it is, it could be read as some other source of the pool."""

    dropped: list[int] = []

    def number(version_number: int) -> int | None:
        if 1 <= version_number <= len(version_map):
            return version_map[version_number - 1]
        dropped.append(version_number)
        return None

    def replace(label: str, refs: list[str], lead: str) -> str:
        prefix = f"{label}:" if label else ""
        kept = [
            f"[{prefix}{mapped}]" for ref in refs if (mapped := number(int(ref))) is not None
        ]
        return lead + "".join(kept) if kept else ""

    markup = parse_markup(text)
    translated = rewrite_citations(markup, replace, trim_space=True)
    return rebind_graphics_hash(
        markup.text,
        translated,
        {number: mapped for number, mapped in enumerate(version_map, start=1)},
    ), dropped


def pool_numbered(text: str | Markup, version_map: Sequence[int]) -> str:
    """A version's text as a work holds it, citing pool numbers. ``[2, 5]`` becomes ``[2][5]``,
    as the Checker writes it; a number the version has no source for is left out."""

    return _translate(text, version_map)[0]


# Finding a passage ------------------------------------------------------------------------------
#
# A message quotes a passage as the person saw it, with the numbers of the saved version; the
# work's text cites the pool's. So the numbers are never part of what is looked for.

_PUNCTUATION = ",.;:!?，。；：！？"
# How much a window of sentences must look like the passage to be taken for it.
RESEMBLANCE = 0.9
# The most windows one search compares closely; a longer text is not worth a longer wait.
CLOSE_COMPARISONS = 400


def _comparable(text: str) -> tuple[str, list[int]]:
    """A text as ``locate`` compares it: whitespace collapsed to one space, capitals folded,
    citation groups and [?] left out, and no space left before a stop. With it, where each of
    its characters came from in ``text``."""

    chars: list[str] = []
    came_from: list[int] = []
    marks = marker_spans(text)
    mark = next(marks, None)
    at = 0
    while at < len(text):
        if mark is not None and at == mark[0]:
            at, mark = mark[1], next(marks, None)
            continue
        char = text[at]
        if char.isspace():
            if chars and chars[-1] != " ":
                chars.append(" ")
                came_from.append(at)
        else:
            if char in _PUNCTUATION and chars and chars[-1] == " ":
                chars.pop()
                came_from.pop()
            for folded in char.casefold():
                chars.append(folded)
                came_from.append(at)
        at += 1
    if chars and chars[-1] == " ":
        chars.pop()
        came_from.pop()
    return "".join(chars), came_from


def _loosely(passage: str, text: str) -> tuple[int, int] | None:
    """The passage's place in the text when only spacing, capitals and source numbers differ.
    When the passage ends with a source number, the numbers right after the match are part of
    it: they are what the passage's number stood for."""

    wanted, _ = _comparable(passage)
    if not wanted:
        return None
    seen, came_from = _comparable(text)
    at = seen.find(wanted)
    if at < 0:
        return None
    start, end = came_from[at], came_from[at + len(wanted) - 1] + 1
    if any(not passage[stop:].strip() for _, stop in marker_spans(passage)):
        end = trailing_markers_end(text, end)
    return start, end


def _resembling(passage: str, text: str) -> tuple[int, int] | None:
    """The run of whole sentences (or list lines) of the text that looks most like the passage,
    when it looks enough like it. A model that quotes from memory slips a word or a mark."""

    wanted, _ = _comparable(passage)
    if not wanted:
        return None
    sentences: list[tuple[int, int, str]] = []
    for begin, end in sentence_spans(text):
        chunk = text[begin:end]
        begin += len(chunk) - len(chunk.lstrip())
        end -= len(chunk) - len(chunk.rstrip())
        shown, _ = _comparable(text[begin:end])
        if shown:
            sentences.append((begin, end, shown))
    best, found, compared = 0.0, None, 0
    matcher = difflib.SequenceMatcher(None, "", wanted, autojunk=False)
    for first in range(len(sentences)):
        window = ""
        for last in range(first, len(sentences)):
            window = f"{window} {sentences[last][2]}" if window else sentences[last][2]
            if len(window) > len(wanted) * 1.25 + 4:
                break
            if len(window) < len(wanted) * 0.8 - 4:
                continue
            matcher.set_seq1(window)
            floor = max(RESEMBLANCE, best)
            if matcher.real_quick_ratio() < floor or matcher.quick_ratio() < floor:
                continue
            compared += 1
            if compared > CLOSE_COMPARISONS:
                return found
            ratio = matcher.ratio()
            if ratio >= RESEMBLANCE and ratio > best:
                best, found = ratio, (sentences[first][0], sentences[last][1])
    return found


def locate(passage: str, text: str) -> tuple[int, int] | None:
    """Where a passage is in a text, as (start, end) in ``text``; None when it is not there.

    1. An exact match (the first one).
    2. Otherwise a match with whitespace collapsed, capitals folded and citation groups (and
       [?]) ignored, mapped back to the text's own positions.
    3. Otherwise the best window of whole sentences (or list lines) whose likeness to the
       passage is at least 0.9 (``difflib``).
    """

    if not passage.strip():
        return None
    at = text.find(passage)
    if at >= 0:
        return at, at + len(passage)
    return _loosely(passage, text) or _resembling(passage, text)


# What depends on what -----------------------------------------------------------------------------
#
# brief → approach → outline → parts → checks. A digest is a set of named inputs, each as the
# short hash of its canonical JSON; the whole is compared, and the names say what changed.


def _short(value: object) -> str:
    canonical = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:12]


def _digest(inputs: Mapping[str, object]) -> str:
    return json.dumps(
        {name: _short(value) for name, value in inputs.items()},
        sort_keys=True,
        separators=(",", ":"),
    )


def _words(line: Line | None) -> str:
    return " ".join(line.text.split()) if line else ""


def _same_words(line: Line | None) -> str:
    """A brief line for a digest: spacing and capitals are no change."""

    return _fold(line.text) if line else ""


def _fold(text: str) -> str:
    return " ".join(text.split()).casefold()


def _audience(brief: ConversationBrief) -> str:
    """Who the steps write for: the brief's audience, else a scientist. Saying "scientist" when
    the brief had none is no change."""

    return _words(brief.audience) or DEFAULT_AUDIENCE


def _work_audience(brief: ConversationBrief, work: Work) -> str:
    return work.spec.audience_choice or _audience(brief)


def _preference_inputs(brief: ConversationBrief) -> dict[str, object]:
    return {
        key: lines for key, lines in {
            "constraints": [_words(line) for line in brief.constraints],
            "emphasize": [line.text for line in brief.emphasize],
            "avoid": [line.text for line in brief.avoid],
        }.items() if lines
    }


def _language_input(work: Work) -> dict[str, object]:
    return {"language": work.spec.language} if work.spec.language is not None else {}


_PREFERENCE_INPUTS = {
    "constraints": "the constraints",
    "emphasize": "what to emphasize",
    "avoid": "what to avoid",
}
APPROACH_FROM = {
    "goal": "the goal",
    "audience": "the audience",
    "kind": "the kind",
    "use": "the use",
    "length": "the length",
    "output_type": "the output type",
    "language": "the language",
    **_PREFERENCE_INPUTS,
}
OUTLINE_FROM = {
    "approach": "the approach", "cards": "the material cards", "language": "the language",
    **_PREFERENCE_INPUTS,
}
PART_FROM = {
    "item": "its outline item",
    "cards": "its cards",
    "audience": "the audience",
    "kind": "the kind",
    "use": "the use",
    "language": "the language",
    **_PREFERENCE_INPUTS,
}


def digest_approach_inputs(brief: ConversationBrief, work: Work) -> str:
    """The brief and settings that condition preparation."""

    return _digest(
        {
            "goal": work.spec.focus if work.spec.focus is not None else _same_words(brief.goal),
            "audience": _fold(_work_audience(brief, work)),
            "kind": work.spec.kind,
            "use": _same_words(work.spec.use),
            "length": _same_words(work.spec.length),
            "output_type": work.spec.chosen_output_type or "",
            **_preference_inputs(brief),
            **_language_input(work),
        }
    )


def digest_outline_inputs(work: Work, brief: ConversationBrief | None = None) -> str:
    """The approach, material cards and brief used for the outline."""

    approach = work.approach
    if approach is not None:
        approach = {key: value for key, value in approach.items() if key != "studio_progress"}
    inputs = {
        "approach": approach,
        "cards": [card.model_dump() for card in work.cards],
        **_language_input(work),
    }
    if brief is not None:
        return _digest({**inputs, **_preference_inputs(brief)})
    # Saved-work callers already stamped the brief that produced the approach.
    try:
        previous = json.loads(work.approach_inputs or "{}")
    except ValueError:
        previous = {}
    hashes = {name: _short(value) for name, value in inputs.items()}
    if isinstance(previous, dict):
        hashes.update({name: previous[name] for name in _PREFERENCE_INPUTS if name in previous})
    return json.dumps(hashes, sort_keys=True, separators=(",", ":"))


def digest_part_inputs(brief: ConversationBrief, work: Work, item: ItemRec) -> str:
    """What a part is written from: its outline item (heading, goal, layout, link, design), the
    contents of its cards, and the audience (a scientist when the brief has none), kind and use."""

    cards = {card.id: card for card in work.cards}
    return _digest(
        {
            "item": {
                "heading": item.heading,
                "goal": item.goal,
                "layout": item.layout,
                "link": item.link,
                "design": item.design,
            }
            | {
                key: value
                for key, value in {
                    "message": item.message,
                    "question": item.question,
                    "requires": item.requires,
                    "notes": item.notes,
                }.items()
                if value
            },
            "cards": [
                cards[card_id].model_dump() if card_id in cards else {"missing": card_id}
                for card_id in item.cards
            ],
            "audience": _fold(_work_audience(brief, work)),
            "kind": work.spec.kind,
            "use": _same_words(work.spec.use),
            **_preference_inputs(brief),
            **_language_input(work),
        }
    )


def _what_changed(was: str, now: str, names: Mapping[str, str]) -> str:
    """The inputs that differ between two digests, in words ("the goal and the audience
    changed"). A digest that cannot be read says only that its inputs changed."""

    try:
        before, after = json.loads(was), json.loads(now)
        differ = [label for key, label in names.items() if before.get(key) != after.get(key)]
    except (ValueError, AttributeError):
        differ = []
    if not differ:
        return "what it was made from changed"
    listed = differ[0] if len(differ) == 1 else f"{', '.join(differ[:-1])} and {differ[-1]}"
    return f"{listed} changed"


class StepState(BaseModel):
    """Whether the approach or the outline is up to date."""

    state: Literal["ok", "not_written", "out_of_date"]
    why: str = ""


class PartStatus(BaseModel):
    """Where one part stands. ``position`` counts from 1."""

    position: int
    item_id: str
    heading: str
    layout: str
    state: PartState
    why: str = ""


def approach_state(work: Work, brief: ConversationBrief) -> StepState:
    """The approach is out of date when the brief fields it was written from are not today's."""

    if work.approach is None:
        return StepState(state="not_written")
    now = digest_approach_inputs(brief, work)
    if work.approach_inputs != now:
        return StepState(
            state="out_of_date", why=_what_changed(work.approach_inputs, now, APPROACH_FROM)
        )
    return StepState(state="ok")


def outline_state(work: Work, brief: ConversationBrief | None = None) -> StepState:
    """The outline is out of date when the approach it was planned from is not today's."""

    if not work.outline:
        return StepState(state="not_written")
    now = digest_outline_inputs(work, brief)
    if work.outline_inputs != now:
        return StepState(
            state="out_of_date", why=_what_changed(work.outline_inputs, now, OUTLINE_FROM)
        )
    return StepState(state="ok")


def work_units(work: Work) -> dict[str, OutputUnit]:
    ids = [item.id for item in work.outline if item.id in work.parts]
    units = SHAPES[work.spec.kind].units([work.parts[identity].text for identity in ids])
    return dict(zip(ids, units, strict=True))


def status(work: Work, brief: ConversationBrief) -> list[PartStatus]:
    """Each part, in outline order: not written, out of date (its item, cards, the audience,
    the kind or the use are not what it was written from), not checked (its check is of other
    text, or there is none), or ok."""

    found: list[PartStatus] = []
    units = work_units(work)
    for position, item in enumerate(work.outline, start=1):
        part = work.parts.get(item.id)
        state: PartState = "ok"
        why = ""
        if part is None:
            state = "not_written"
        else:
            now = digest_part_inputs(brief, work, item)
            if part.inputs != now:
                state, why = "out_of_date", _what_changed(part.inputs, now, PART_FROM)
            elif (
                part.verdicts is None or part.checked != section_hash(units[item.id])
                or not complete(part.verdicts)
            ):
                state = "not_checked"
        found.append(
            PartStatus(
                position=position,
                item_id=item.id,
                heading=item.heading,
                layout=item.layout,
                state=state,
                why=why,
            )
        )
    return found


def ready(work: Work, brief: ConversationBrief) -> list[str]:
    """What stops this artifact from being saved, in plain words. Saving needs nothing out of
    date: the approach, the outline and every part.

    A part that is up to date but not checked does not stop it: that is text the user typed (a
    version saved from the editor), which is saved as it is and shown as "Not re-checked", as
    an edit always was. Everything the agent writes is checked as it is written. An artifact
    brought in from a version made without an approach (an older builder) has none, and needs
    none to take a small change; a new artifact needs one before its outline."""

    if not work.outline:
        return ["Nothing is planned yet."]
    problems: list[str] = []
    approach = approach_state(work, brief)
    if approach.state == "out_of_date":
        problems.append(f"The approach is out of date ({approach.why}).")
    elif approach.state == "not_written" and not work.parts:
        problems.append("The approach is not written yet.")
    outline = outline_state(work)
    if outline.state == "out_of_date":
        problems.append(f"The outline is out of date ({outline.why}).")
    unit = SHAPES[work.spec.kind].unit_label.capitalize()
    for part in status(work, brief):
        if part.state == "not_written":
            problems.append(f"{unit} {part.position} is not written yet.")
        elif part.state == "out_of_date":
            problems.append(f"{unit} {part.position} is out of date ({part.why}).")
    return problems


def _stamp(work: Work, brief: ConversationBrief) -> None:
    """Record the approach (when there is one), the outline and every part as made from what
    they would be made from now."""

    if work.approach is not None:
        work.approach_inputs = digest_approach_inputs(brief, work)
    work.outline_inputs = digest_outline_inputs(work)
    for item in work.outline:
        if item.id in work.parts:
            work.parts[item.id].inputs = digest_part_inputs(brief, work, item)


# The brief ------------------------------------------------------------------------------------


class BriefUpdate(BaseModel):
    """What the latest message says about the work: one point, and the user's words for it."""

    field: Literal[
        "goal",
        "audience",
        "constraint",
        "drop_constraint",
        "open",
        "close_open",
        "use",
        "length",
        "output_type",
        "emphasize",
        "avoid",
    ]
    text: str = Field(default="", max_length=PLAN_LINE_LENGTH)
    # The user's own words that say it; empty for the model's own guess.
    quote: str = Field(default="", max_length=PLAN_LINE_LENGTH)


@dataclass
class BriefResult:
    """The brief and the artifact's spec after the updates, and why some were not made."""

    brief: ConversationBrief
    spec: WorkSpec | None
    notes: list[str] = field(default_factory=list)
    changed: bool = False


def _is_theirs(quote: str, said: str, clicked: str) -> bool:
    """Whether a quote is the user's: found in their latest message (spaces and case folded,
    as the brief of an Ask conversation does), or the option they clicked."""

    if is_substring_quote(quote, said):
        return True
    return bool(_fold(quote)) and _fold(quote) == _fold(clicked)


def _find(lines: Sequence[Line], text: str) -> int | None:
    """The line a model means by these words: the one with the same words, else the only one
    that contains them or is contained in them."""

    wanted = _fold(text)
    for at, line in enumerate(lines):
        if _fold(line.text) == wanted:
            return at
    near = [
        at
        for at, line in enumerate(lines)
        if wanted in _fold(line.text) or _fold(line.text) in wanted
    ]
    return near[0] if len(near) == 1 else None


def _brief_choices(kind: Kind, name: str) -> tuple[str, ...]:
    if name == "use":
        return DECK_USES if kind == "slides" else ()
    return tuple(item.id for item in OUTPUT_TYPES.values() if item.shape == kind)


def _brief_value(kind: Kind, name: str, text: str) -> str | None:
    if name in ("use", "output_type"):
        wanted = _fold(text)
        return wanted if wanted in _brief_choices(kind, name) else None
    return " ".join(text.split())


def _set_line(current: Line | None, text: str, mark: Mark, label: str) -> tuple[Line | None, str]:
    """A single line (goal, audience, use…) after an update, and why it was not made. A line
    the user said or edited is replaced only by an update that is the user's again; the same
    words are no change, except that a guess the user now says becomes theirs."""

    if current is not None and _fold(current.text) == _fold(text):
        if mark == "you" and current.mark == "guessed":
            return current.model_copy(update={"mark": "you"}), ""
        return current, ""
    if current is not None and current.mark != "guessed" and mark != "you":
        whose = "you wrote it" if current.mark == "edited" else "you said it"
        return current, f"Kept the {label} as it is: {whose}, and the update is a guess."
    return Line(text=text, mark=mark), ""


def _add_line(lines: list[Line], text: str, mark: Mark, label: str) -> str:
    """Add a constraint or an open question, and say why it was not added. At the limit the
    oldest guess makes room; the user's own lines never do."""

    same = next((at for at, line in enumerate(lines) if _fold(line.text) == _fold(text)), None)
    if same is not None:
        if mark == "you" and lines[same].mark == "guessed":
            lines[same] = lines[same].model_copy(update={"mark": "you"})
        return ""
    if len(lines) >= MAX_LINES:
        oldest = next((at for at, line in enumerate(lines) if line.mark == "guessed"), None)
        if oldest is None:
            return f"Could not add the {label}: there are already {MAX_LINES}, all yours."
        del lines[oldest]
    lines.append(Line(text=text, mark=mark))
    return ""


def _add_preference(
    lines: list[PreferenceLineOut], text: str, mark: Mark, label: str,
) -> str:
    for position, line in enumerate(lines):
        if _fold(line.text) == _fold(text):
            if line.mark == "guessed" and mark == "you":
                lines[position] = line.model_copy(update={"mark": mark})
            return ""
    if len(lines) == MAX_LINES:
        return f"Could not add what to {label}: there are already {MAX_LINES} lines."
    lines.append(PreferenceLineOut(id=f"pref_{uuid4().hex}", text=text, mark=mark))
    return ""


def apply_brief_updates(
    brief: ConversationBrief,
    work: Work | None,
    updates: Sequence[BriefUpdate],
    said: str,
    clicked: str = "",
) -> BriefResult:
    """Fold a decision's brief updates into the brief and the active artifact's spec.

    - An update whose quote is in the user's latest message (``said``), or is the option they
      clicked, is marked ``you``; any other is a guess.
    - A ``you`` or ``edited`` line is replaced only by an update marked ``you``.
    - Dropping a constraint or closing an open question needs the user's words; the agent may
      close one of its own guessed questions without them.
    - ``use``, ``length`` and ``output_type`` belong to the active artifact (``work``).

    Nothing is changed in place. An update that is not made says why in ``notes``.
    """

    brief = brief.model_copy(deep=True)
    spec = work.spec.model_copy(deep=True) if work is not None else None
    before = (brief.model_dump(), spec.model_dump() if spec else None)
    # Once the approach is written, what it was written from changes only by the user's words:
    # a new guess would make it (and the outline and parts after it) out of date for nothing.
    settled = work is not None and work.approach is not None
    notes: list[str] = []
    for update in updates:
        name = update.field
        text = " ".join(update.text.split())
        if not text:
            notes.append(f"Left out a {name.replace('_', ' ')} update with no text.")
            continue
        mark: Mark = "you" if _is_theirs(update.quote, said, clicked) else "guessed"
        note = ""
        if (
            settled and mark == "guessed" and name in APPROACH_FROM
            and name not in _PREFERENCE_FIELDS
        ):
            notes.append(
                f"Kept the {name} as it is: the approach was written from it, and only your own "
                "words change it now."
            )
            continue
        if name in ("goal", "audience"):
            line, note = _set_line(getattr(brief, name), text, mark, name)
            setattr(brief, name, line)
        elif name == "constraint":
            note = _add_line(brief.constraints, text, mark, "constraint")
        elif name == "open":
            note = _add_line(brief.open, text, mark, "open question")
        elif name in _PREFERENCE_FIELDS:
            note = _add_preference(getattr(brief, name), text, mark, name)
        elif name == "drop_constraint":
            at = _find(brief.constraints, text)
            if mark != "you":
                note = f"Kept the constraint “{text[:60]}”: dropping one needs your own words."
            elif at is None:
                note = f"There is no constraint “{text[:60]}” to drop."
            else:
                del brief.constraints[at]
        elif name == "close_open":
            at = _find(brief.open, text)
            if at is None:
                note = f"There is no open question “{text[:60]}” to close."
            elif mark == "you" or brief.open[at].mark == "guessed":
                del brief.open[at]
            else:
                note = f"Kept the open question “{text[:60]}”: closing it needs your own words."
        elif spec is None:
            note = f"Could not set the {name}: there is no artifact yet."
        elif name == "output_type" and work is not None and work.plan is not None:
            if _brief_value(spec.kind, name, text) != spec.chosen_output_type:
                note = "Start a separate plan for another output type."
        elif name == "use" and spec.kind != "slides":
            note = "A report has no use; it was left out."
        elif (value := _brief_value(spec.kind, name, text)) is None:
            known = ", ".join(_brief_choices(spec.kind, name))
            field = "a use" if name == "use" else "an output type"
            note = f"“{text[:60]}” is not {field} for {spec.kind}. Choose from {known}."
        else:
            line, note = _set_line(getattr(spec, name), value, mark, name.replace("_", " "))
            setattr(spec, name, line)
        if note:
            notes.append(note)
    after = (brief.model_dump(), spec.model_dump() if spec else None)
    return BriefResult(brief, spec, notes, before != after)


def edit_brief(
    brief: ConversationBrief,
    work: Work | None,
    *,
    goal: str | None = None,
    audience: str | None = None,
    constraints: Sequence[str] | None = None,
    open: Sequence[str] | None = None,
    emphasize: Sequence[PlanLineInput] | None = None,
    avoid: Sequence[PlanLineInput] | None = None,
    use: str | None = None,
    length: str | None = None,
    output_type: str | None = None,
) -> tuple[ConversationBrief, WorkSpec | None]:
    """The brief and spec after the user typed in the panel. A line they set is ``edited``;
    one they left as it was keeps its mark. ``None`` leaves a field alone, empty text clears
    it, and a list is the whole new list. Raises ValueError for a use or type the skill
    does not have, or when there is no artifact to set one on."""

    brief = edit_preferences(brief, emphasize=emphasize, avoid=avoid).model_copy(deep=True)
    spec = work.spec.model_copy(deep=True) if work is not None else None

    def typed(current: Line | None, text: str) -> Line | None:
        text = " ".join(text.split())
        if not text:
            return None
        if current is not None and _fold(current.text) == _fold(text):
            return current
        return Line(text=text, mark="edited")

    def listed(current: list[Line], texts: Sequence[str]) -> list[Line]:
        kept: list[Line] = []
        for text in texts:
            was = next((line for line in current if _fold(line.text) == _fold(text)), None)
            line = typed(was, text)
            if line is not None and all(_fold(line.text) != _fold(other.text) for other in kept):
                kept.append(line)
        if len(kept) > MAX_LINES:
            raise ValueError(f"A list holds at most {MAX_LINES} lines.")
        return kept

    if goal is not None:
        brief.goal = typed(brief.goal, goal)
    if audience is not None:
        brief.audience = typed(brief.audience, audience)
    if constraints is not None:
        brief.constraints = listed(brief.constraints, constraints)
    if open is not None:
        brief.open = listed(brief.open, open)
    for name, text in zip(_SPEC_LINES, (use, length, output_type), strict=True):
        if text is None:
            continue
        if spec is None:
            raise ValueError(f"There is no artifact yet to set the {name} on.")
        if not text.strip():
            setattr(spec, name, None)
        elif name == "use" and spec.kind != "slides":
            raise ValueError("A report has no use.")
        elif (value := _brief_value(spec.kind, name, text)) is None:
            raise ValueError(f"“{text[:60]}” is not a {name.replace('_', ' ')} for {spec.kind}.")
        else:
            setattr(spec, name, typed(getattr(spec, name), value))
    return brief, spec


def edit_preferences(
    brief: ConversationBrief, *, emphasize: Sequence[PlanLineInput] | None = None,
    avoid: Sequence[PlanLineInput] | None = None,
) -> ConversationBrief:
    """Replace submitted lists by ID, preserving marks on unchanged rows and reorders."""

    before = {
        line.id: (field, line) for field in _PREFERENCE_FIELDS for line in getattr(brief, field)
    }
    updates: dict[str, list[PreferenceLineOut]] = {}
    for name, rows in zip(_PREFERENCE_FIELDS, (emphasize, avoid), strict=True):
        if rows is None:
            continue
        lines = []
        for row in rows:
            prior_field, prior_row = before.get(row.id, (None, None))
            if prior_row is not None and prior_field == name and prior_row.text == row.text:
                lines.append(prior_row)
            else:
                lines.append(PreferenceLineOut(id=row.id, text=row.text, mark="edited"))
        updates[name] = lines
    return ConversationBrief.model_validate({**brief.model_dump(), **updates}) if updates else brief


def _merge_preferences(
    base: ConversationBrief, mine: ConversationBrief, theirs: ConversationBrief,
) -> dict[str, list[PreferenceLineOut]]:
    known_ids = {
        line.id for brief in (base, theirs) for field in _PREFERENCE_FIELDS
        for line in getattr(brief, field)
    }
    result = {}
    for name in _PREFERENCE_FIELDS:
        before = {line.id: line for line in getattr(base, name)}
        current = getattr(theirs, name)
        proposed = {line.id: line for line in getattr(mine, name)}
        kept = []
        for line in current:
            suggestion = proposed.get(line.id)
            if (
                line == before.get(line.id) and line.mark == "guessed"
                and suggestion is not None and suggestion.text == line.text
                and suggestion.mark == "you"
            ):
                line = suggestion
            kept.append(line)
        if current or not before:
            # A deleted, replaced or moved line must not return under a model-generated ID.
            used_text = {_fold(line.text) for line in (*before.values(), *current)}
            for line in proposed.values():
                folded = _fold(line.text)
                if line.id not in known_ids and folded not in used_text and len(kept) < MAX_LINES:
                    kept.append(line)
                    known_ids.add(line.id)
                    used_text.add(folded)
        result[name] = kept
    return result


def keep_edits(
    base: ConversationBrief, mine: ConversationBrief, theirs: ConversationBrief
) -> ConversationBrief:
    """The brief a turn ends with, keeping what the user changed in the panel while it ran.

    ``base`` is the brief the turn began with, ``mine`` the one it ends with and ``theirs`` the
    one stored now. A line the user set, changed or removed meanwhile is theirs; the rest is
    the turn's."""

    kept = mine.model_copy(deep=True)
    for name in ("goal", "audience"):
        if getattr(theirs, name) != getattr(base, name):
            setattr(kept, name, getattr(theirs, name))
    for name in ("constraints", "open"):
        lines = list(getattr(kept, name))
        was, now = getattr(base, name), getattr(theirs, name)
        for line in was:
            if line not in now:
                lines = [other for other in lines if _fold(other.text) != _fold(line.text)]
        for line in now:
            if line in was:
                continue
            lines = [other for other in lines if _fold(other.text) != _fold(line.text)]
            lines.append(line)
        setattr(kept, name, lines[:MAX_LINES])
    return kept.model_copy(update=_merge_preferences(base, mine, theirs), deep=True)


def keep_spec_edits(base: WorkSpec, mine: WorkSpec, theirs: WorkSpec) -> WorkSpec:
    """An artifact's spec at the end of a turn, keeping the fields the user changed meanwhile."""

    kept = mine.model_copy(deep=True)
    for name in WorkSpec.model_fields.keys() - {"kind"}:
        if getattr(theirs, name) != getattr(base, name):
            setattr(kept, name, getattr(theirs, name))
    return kept


def render_brief(brief: ConversationBrief, work: Work | None = None) -> str:
    """The brief as plain lines for the skill's steps: what it is about, for whom, how it is
    used and how long, and the constraints. Open questions are for the agent to settle, not
    for the writer, so they are left out."""

    lines: list[str] = []
    focus = work.spec.focus if work is not None else None
    if goal := focus if focus is not None else _words(brief.goal):
        lines.append(f"Goal: {goal}")
    audience = work.spec.audience_choice if work is not None else None
    if audience := audience or _words(brief.audience):
        lines.append(f"Audience: {audience}")
    if work is not None:
        for name in ("use", "length"):
            if line := getattr(work.spec, name):
                lines.append(f"{name.capitalize()}: {_words(line)}")
        if output_type := work.spec.chosen_output_type:
            lines.append(f"Output type: {output_type}")
    if brief.constraints:
        lines.append("Constraints:")
        lines += [f"- {_words(line)}" for line in brief.constraints]
    return "\n".join(lines)


def spec_of(brief: ConversationBrief, work: Work) -> Spec:
    """The request Studio receives, with the brief's audience (a scientist when there
    is none), the brief as lines and the options for this work."""

    length = _same_words(work.spec.length)
    return Spec(
        kind=work.spec.kind,
        audience=_work_audience(brief, work),
        output_type=work.spec.chosen_output_type,
        brief=render_brief(brief, work),
        title=work.spec.requested_title,
        theme=work.spec.theme,
        design_version=work.spec.design_version,
        length=length if length in get_args(OutputLength) else None,
        language=work.spec.language,
        emphasize=tuple(line.text for line in brief.emphasize),
        avoid=tuple(line.text for line in brief.avoid),
    )


# Bringing versions in ----------------------------------------------------------------------------


def _layout_of(kind: str, position: int, section: str, planned: str | None = None) -> str:
    """How a slide is drawn, as far as it can be told: by its layout marker; else by the
    layout it was planned with; else, for a deck's first slide headed with "# ", the title
    slide. Empty when none of these says."""

    if kind != "slides":
        return ""
    marked, body = layout_of(section)
    if marked:
        return marked
    if planned:
        return planned
    return "title" if position == 0 and body.lstrip().startswith("# ") else ""


def _take_check(
    part: PartRec, section: str | OutputUnit, record: Mapping[str, Any] | None,
    version_map: Sequence[int],
) -> bool:
    """Merge verdicts for a version's unchanged section in the workspace's citation numbers."""
    if not record or record.get("hash") != section_hash(section):
        return False
    unit = section if isinstance(section, OutputUnit) else OutputUnit(section)
    digest = section_hash(replace(unit, text=part.text))
    numbers = dict(enumerate(version_map, 1))
    saved = map_refs(read_verdicts(record, _marked(unit.text).body), numbers,
                     lambda text: pool_numbered(text, version_map))
    prior = (part.verdicts or {}) if part.checked == digest else {}
    active = prior | saved
    if complete(saved):
        # A pre-verdict row could only say that a check was unfinished. Once the saved
        # version has completed its check, that historical placeholder is out of scope.
        active = {key: row for key, row in active.items() if row["stage"] != "legacy"}
    merged = merge_verdicts(active, prior, saved)
    if part.checked == digest and part.verdicts == merged:
        return False
    part.checked = digest
    part.verdicts = merged
    return True


def _note_dropped(work: Work, step: str, position: int, dropped: Sequence[int]) -> None:
    """Record citations whose numbers have no source in the saved version."""

    if dropped:
        unit = SHAPES[work.spec.kind].unit_label.capitalize()
        numbers = ", ".join(f"[{number}]" for number in dict.fromkeys(dropped))
        work.skipped.append(
            {
                "step": step,
                "label": f"{unit} {position}",
                "reason": f"It cites {numbers}, but its version has no such sources; "
                "they were left out.",
            }
        )


def _version_cover_settings(version: ArtifactOut) -> tuple[str | None, int | None]:
    from gunther.output_commands import slide_cover_settings

    slides = split_document(version.content, version.kind)[1]
    return slide_cover_settings(slides[0]) if slides else (None, None)


def _spec_of_version(version: ArtifactOut) -> WorkSpec:
    """The type and options a saved version was made with."""

    spec = WorkSpec(
        kind=version.kind,
        output_type=Line(
            text=output_type_for(version.kind, version.style).id,
            mark="edited" if version.style and version.style != "auto" else "guessed",
        ),
        language=getattr(version.provenance, "language", None),
    )
    if version.kind == "slides":
        spec.theme, spec.design_version = _version_cover_settings(version)
    use = getattr(version.provenance, "use", None)
    if use:
        spec.use = Line(text=use, mark="guessed")
    length = getattr(version.provenance, "length", None)
    if length:
        spec.length = Line(text=length, mark="edited")
    return spec


def _section_item(
    kind: str, position: int, section: str | OutputUnit, text: str,
    identity: str, plan: OutlineItem | None,
) -> ItemRec:
    raw = section.text if isinstance(section, OutputUnit) else section
    return ItemRec(
        id=identity, heading=heading_of(section) or (plan.heading if plan else ""),
        goal=plan.goal if plan else "",
        notes=plan.notes if plan else "",
        layout=_layout_of(kind, position, raw),
        refs=citation_numbers(SHAPES[kind].markup(text)),
    )


def rebind_approach_refs(value: Any, numbers: Mapping[int, int]) -> Any:
    if isinstance(value, list):
        return [rebind_approach_refs(item, numbers) for item in value]
    if isinstance(value, dict):
        return {
            key: [numbers[ref] for ref in item if isinstance(ref, int) and ref in numbers]
            if key == "refs" and isinstance(item, list) else rebind_approach_refs(item, numbers)
            for key, item in value.items()
        }
    return value


def approach_refs(value: Any) -> Iterator[int]:
    if isinstance(value, dict):
        for key, item in value.items():
            if key == "refs" and isinstance(item, list):
                yield from (ref for ref in item if isinstance(ref, int))
            else:
                yield from approach_refs(item)
    elif isinstance(value, list):
        for item in value:
            yield from approach_refs(item)


def approach_in_pool(approach: dict[str, Any], version_map: Sequence[int]) -> dict[str, Any]:
    """Translate references in saved provenance into the conversation's numbers."""
    refs = approach.get("ref_map")
    if refs is None:
        return approach
    data = {key: value for key, value in approach.items() if key != "ref_map"}
    return rebind_approach_refs(data, {
        int(ref): version_map[number - 1]
        for ref, number in refs.items()
        if ref.isdecimal() and 1 <= number <= len(version_map)
    })


def import_work(
    version: ArtifactOut,
    checks: Mapping[str, Mapping[str, Any]],
    workspace: Workspace,
    brief: ConversationBrief,
) -> Work:
    """Make a work from a version made before the agent kept its notes (or with no work),
    and add it to the workspace.

    - The spec comes from the version's kind, use and style; the approach from its provenance.
    - There are no cards. The outline is the version's outline zipped with its sections (made
      from the sections' headings when the counts differ); each item lists the sources its
      section cites, and a slide's layout is its marker when it has one. The parts are the
      sections, with the latest checks matched by hash.
    - The version's citations join the pool: numbers 1..N in an empty pool, and the same N
      numbers in ``version_map``; a source the pool already holds keeps its number.
    - Everything is stamped as up to date. When the brief has no audience yet, the version's
      own becomes a guessed one, so that nothing is out of date for having been unsaid.

    ``checks`` are the version's latest records by section hash. Raises ValueError when the
    workspace already has a work for the version's lineage.
    """

    if any(work.key == version.lineage_id for work in workspace.works):
        raise ValueError(f"The workspace already has a work for {version.lineage_id}.")
    kind = version.kind
    sections = document_units(version.content, kind)
    pool = pool_from(workspace)
    version_map = _adopt(pool, version.citations)
    work = Work(
        key=version.lineage_id,
        spec=_spec_of_version(version),
        title=version.title,
        version_id=version.id,
        version_map=version_map,
        approach_top=pool.top,
    )
    approach = getattr(version.provenance, "approach", None)
    if approach is not None:
        work.approach = approach_in_pool(approach.model_dump(mode="json"), version_map)
    planned = list(version.outline) if len(version.outline) == len(sections) else []
    work.next_item = max(
        (int(plan.id[1:]) + 1 for plan in planned if re.fullmatch(r"p[0-9]+", plan.id)),
        default=1,
    )
    shape = SHAPES[kind]
    for position, section in enumerate(sections):
        plan = planned[position] if planned else None
        identity = plan.id if plan and plan.id not in work.parts else ""
        if not identity:
            identity = f"p{work.next_item}"
            work.next_item += 1
        text, dropped = _translate(shape.markup(section.text), version_map)
        marked = _marked(section.text) if kind == "slides" else None
        design = plan.design.model_dump(exclude_none=True) if plan and plan.design else None
        if marked and marked.composition != "standard":
            design = {**(design or {}), "composition": marked.composition}
        item = ItemRec(
            id=identity,
            heading=(plan.heading if plan else "") or heading_of(section),
            goal=plan.goal if plan else "",
            notes=plan.notes if plan else "",
            message=plan.message if plan else "",
            question=plan.question if plan else "",
            requires=list(plan.requires) if plan else [],
            layout=_layout_of(kind, position, section.text, plan.layout if plan else None),
            link=plan.link if plan else "",
            design=design,
            layout_locked=plan.layout_locked if plan else False,
            design_locked=plan.design_locked if plan else False,
            design_attempted=plan.design_attempted if plan else False,
            refs=citation_numbers(shape.markup(text)),
        )
        part = PartRec(text=text, inputs="")
        _take_check(part, section, checks.get(section_hash(section)), version_map)
        work.outline.append(item)
        work.parts[item.id] = part
        _note_dropped(work, "import", position + 1, dropped)
    if brief.audience is None and version.audience:
        brief.audience = Line(text=version.audience, mark="guessed")
    _stamp(work, brief)
    store_pool(workspace, pool)
    workspace.works.append(work)
    if workspace.active is None:
        workspace.active = work.key
    workspace.log.append(
        f"“{version.title}” (version {version.version_number}) was brought in: "
        "it was made before the agent kept its notes."
    )
    return work


def _match(
    work: Work, sections: Sequence[OutputUnit], texts: Sequence[str],
) -> list[ItemRec | None]:
    """The item each section of a changed document belongs to: the one whose part has exactly
    this text; else the one with the same heading; else, when there are as many sections as
    items, the one in the same place. A section that matches none is new, and an item that no
    section matches is gone. Each rule runs over all the sections before the next begins, so a
    section that moved is not mistaken for another."""

    found: list[ItemRec | None] = [None] * len(sections)
    free = list(work.outline)
    units = work_units(work)

    def take(wanted: Callable[[int, ItemRec], bool]) -> None:
        for position in range(len(sections)):
            if found[position] is not None:
                continue
            item = next((item for item in free if wanted(position, item)), None)
            if item is not None:
                found[position] = item
                free.remove(item)

    take(
        lambda position, item: item.id in units and units[item.id].text == texts[position]
        and units[item.id].ancestors == sections[position].ancestors
    )
    take(lambda position, item: _fold(item.heading) == _fold(heading_of(sections[position])))
    if len(sections) == len(work.outline):
        take(lambda position, item: work.outline[position] is item)
    return found


def _refresh_checks(work: Work, head: ArtifactOut, checks: Mapping[str, Mapping[str, Any]]) -> bool:
    """The work already matches the head, so only the head's checks can be new (the user
    pressed Check again): a part whose text is a section of the head takes its findings."""

    shape = SHAPES[work.spec.kind]
    by_text = {}
    for unit in document_units(head.content, shape.id):
        numbered = pool_numbered(shape.markup(unit.text), work.version_map)
        by_text[section_hash(replace(unit, text=numbered))] = unit
    changed = False
    for identity, unit in work_units(work).items():
        part = work.parts[identity]
        section = by_text.get(section_hash(unit))
        if section is not None and _take_check(
            part, section, checks.get(section_hash(section)), work.version_map
        ):
            changed = True
    return changed


def sync(
    work: Work,
    head: ArtifactOut,
    checks: Mapping[str, Mapping[str, Any]],
    workspace: Workspace,
    brief: ConversationBrief,
) -> bool:
    """Bring a work in line with the newest version of its lineage when that was made outside
    the agent (a hand edit or a direct revision). True when anything changed.

    When the work already matches the head, only the head's checks can be new (Check again).
    Otherwise:

    1. The head's citations are found in the pool by what they quote, and added when the pool
       lacks them. That gives the head's ``version_map``; the sections are turned into the
       pool's numbers with it.
    2. Each section is matched to an item (``_match``). A part whose text is the same stays as
       it is, digest included. Any other section becomes the part's text, with the head's
       check when its hash matches and none otherwise, and counts as up to date: the user
       wrote it. A heading the user changed becomes the item's, and so does a layout marker.
    3. A section no item matches becomes a new item with the next id. An item no section
       matches is dropped, and its id is never used again.

    """

    kind = work.spec.kind
    theme_changed = False
    if kind == "slides":
        theme, _ = _version_cover_settings(head)
        theme_changed = work.spec.theme != theme
        work.spec.theme = theme
    if work.version_id == head.id:
        return _refresh_checks(work, head, checks) or theme_changed
    pool = pool_from(workspace)
    version_map = _adopt(pool, head.citations)
    store_pool(workspace, pool)
    sections = document_units(head.content, kind)
    reserved = work.parts.keys()
    shape = SHAPES[kind]
    translated = [_translate(shape.markup(section.text), version_map) for section in sections]
    texts = [text for text, _ in translated]
    matched = _match(work, sections, texts)
    items: list[ItemRec] = []
    parts: dict[str, PartRec] = {}
    written: set[str] = set()
    for position, (section, (text, dropped), old) in enumerate(
        zip(sections, translated, matched, strict=True)
    ):
        if old is None:
            while f"p{work.next_item}" in reserved:
                work.next_item += 1
            identity = f"p{work.next_item}"
            work.next_item += 1
            item = _section_item(kind, position, section, text, identity, None)
            part = None
        else:
            item, part = old, work.parts.get(old.id)
        _note_dropped(work, "sync", position + 1, dropped)
        if part is None or part.text != text:
            if old is not None:
                # What the user typed says what the slide is called and how it is drawn now.
                item = item.model_copy(
                    update={
                        "heading": heading_of(section) or item.heading,
                        "layout": _layout_of(kind, position, section.text, item.layout),
                    }
                )
            part = PartRec(text=text, inputs="")
            written.add(item.id)
        _take_check(part, section, checks.get(section_hash(section)), version_map)
        items.append(item)
        parts[item.id] = part
    work.outline, work.parts = items, parts
    work.title, work.version_map, work.version_id = head.title, version_map, head.id
    for item in work.outline:
        if item.id in written:
            parts[item.id].inputs = digest_part_inputs(brief, work, item)
    return True
