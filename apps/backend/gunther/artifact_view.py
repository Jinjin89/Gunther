"""Project an artifact conversation and its numbered references for decisions."""

from __future__ import annotations

import re
from collections.abc import Callable, Collection, Sequence
from dataclasses import dataclass, field
from typing import Any

from gunther.artifact_workspace import (
    ConversationBrief,
    Line,
    Work,
    Workspace,
    WorkSpec,
    active_work,
    approach_state,
    locate,
    outline_state,
    status,
)
from gunther.citations import citation_numbers, renumber_citations
from gunther.context import ContextLimits, Part, budget_for_limits, fit
from gunther.context import trim_text as _one_line
from gunther.evidence import CONTEXT_CHARS, Evidence, EvidenceKey
from gunther.markup import Markup
from gunther.model_profiles import DIALECTS
from gunther.output_types import DECK_USES, OUTPUT_TYPES, SHAPES
from gunther.outputs import Notes, Pool, layout_of
from gunther.schemas import PreferenceLineOut
from gunther.studio import format as studio_format
from gunther.studio.format import without_design


@dataclass(frozen=True)
class AgentLimits:
    decisions: int = 12  # orchestrator calls in one turn
    calls: int = 200  # all model calls in one turn (a full build is about 100)
    searches: int = 8  # search_library / search_web / read_source outside Studio steps
    questions_in_a_row: int = 2
    history: int = 4  # exchanges shown word for word
    log: int = 12  # change-log lines shown
    pool: int = 160  # sources one conversation may hold


class Numbering:
    """The numbers the user sees. A saved version numbers its sources 1, 2, 3 (``version_map``
    says which pool source each one is); sources it does not cite follow in the pool's order.
    Parts of the work cite the pool's own numbers, which never change."""

    def __init__(self, version_map: Sequence[int], pool_numbers: Sequence[int]) -> None:
        held = set(version_map)
        self.order = [*version_map, *(n for n in pool_numbers if n not in held)]
        self._place = {pool: view for view, pool in reversed(list(enumerate(self.order, 1)))}

    def view(self, pool_number: int) -> int | None:
        return self._place.get(pool_number)

    def pool(self, view_number: int) -> int | None:
        return self.order[view_number - 1] if 1 <= view_number <= len(self.order) else None

    def text(self, text: str | Markup) -> str:
        """Text citing pool numbers, as it reads with the numbers the user sees."""

        return renumber_citations(text, self._place)


def ranges(numbers: Sequence[int]) -> str:
    """Numbers as a short list: 3, 5–7, 9."""

    out: list[str] = []
    ordered = sorted(set(numbers))
    start = 0
    while start < len(ordered):
        end = start
        while end + 1 < len(ordered) and ordered[end + 1] == ordered[end] + 1:
            end += 1
        out.append(
            str(ordered[start])
            if end == start
            else f"{ordered[start]}{'–' if end > start + 1 else ', '}{ordered[end]}"
        )
        start = end + 1
    return ", ".join(out)


def omitted(count: int, item: str) -> str:
    return f"{count} {item}{'s' if count != 1 else ''} omitted"


# The view -----------------------------------------------------------------------------------------

MARKS = {"you": "you said", "edited": "edited", "guessed": "guessed"}
# Excerpts together use at most one full reading, with each as long as a history message.
EXCERPT_CHARS = 600
DECISION_RESERVE = 2_000


@dataclass
class View:
    """Everything the orchestrator is shown (§7.6), before it is put into words."""

    library: str
    web: bool
    workspace: Workspace
    brief: ConversationBrief
    pool: Pool
    versions: dict[str, int]
    history: Sequence[tuple[str, str]]
    notes: Sequence[str]
    not_done: Sequence[str]
    left: tuple[int, int, int]  # decisions, model calls, searches
    kind: str  # of the latest message
    text: str
    focus: dict[str, Any] | None = None
    limits: AgentLimits = field(default_factory=AgentLimits)
    # The question this message answers (the workspace's pending one, as the turn began).
    asked: Any = None
    material: Notes = field(default_factory=Notes)
    revising: bool = False
    opening_pool_top: int | None = None
    evidence_allowed: Callable[[Evidence], bool] | None = None
    reads: dict[EvidenceKey, str] = field(default_factory=dict)


def _line(label: str, line: Line | PreferenceLineOut | None, empty: str = "not set") -> str:
    return f"{label} {line.text} ({MARKS[line.mark]})" if line else f"{label} {empty}"


def _deck_text(text: str, notes: int | None = 150) -> list[str]:
    """A slide as the orchestrator reads it: without its marker, and its notes cut."""

    lines = layout_of(without_design(text))[1].splitlines()
    if notes is None:
        return lines
    at = next((n for n, line in enumerate(lines) if line.startswith("Note:")), None)
    if at is None:
        return lines
    return [*lines[:at], _one_line(" ".join(lines[at:]), notes)]


def _paragraphs(text: str) -> list[str]:
    body = text.split("\n", 1)[1] if "\n" in text else ""
    return [chunk.strip() for chunk in re.split(r"\n\s*\n", body) if chunk.strip()]


def resolve_passage(passage: str, body: str, deck: bool) -> str:
    """The passage an edit means, as the part's own text. The view shows a report's paragraphs
    as "¶n" openings and a slide's notes cut short, so "¶2" means paragraph 2, and a passage
    cut short with "…" runs on to the end of its paragraph (of the notes, on a slide). Anything
    else is the passage as quoted."""

    quoted = passage.strip()
    number = re.fullmatch(r"¶\s*(\d+)", quoted)
    if number and not deck:
        paragraphs = _paragraphs(body)
        at = int(number.group(1))
        return paragraphs[at - 1] if 1 <= at <= len(paragraphs) else passage
    if quoted.endswith(("…", "...")):
        stem = quoted.rstrip(".…").rstrip()
        stem = re.sub(r"^¶\s*\d+\s+", "", stem)
        found = locate(stem, body) if len(stem) >= 12 else None
        if found is not None:
            start = found[0]
            if deck and body[start:].startswith("Note:"):
                return body[start:].rstrip()
            end = body.find("\n\n", start)
            return body[start : end if end >= 0 else len(body)].rstrip()
    return passage


def part_lines(
    work: Work, brief: ConversationBrief, numbering: Numbering, *, written_parts: bool = True,
    pointed: Collection[str] = (), for_answer: bool = False,
) -> Part:
    """Render both maps together so the same headings and source identities survive a cut."""

    deck = work.spec.kind == "slides"
    shape = SHAPES[work.spec.kind]
    lines: list[str] = []
    compact: list[str] = []
    for part in status(work, brief):
        item = work.outline[part.position - 1]
        written = work.parts.get(item.id) if written_parts else None
        state = {
            "ok": "ok",
            "not_written": "not written yet",
            "out_of_date": f"out of date: {part.why}",
            "not_checked": "not re-checked",
        }[part.state]
        head = f"  {part.position} " + (f"[{item.layout or 'text'}] " if deck else "")
        extras = ""
        refs = citation_numbers(shape.markup(written.text)) if written else item.refs
        view = [numbering.view(ref) or ref for ref in refs]
        if view and (not deck or part.state != "ok"):
            extras += f" · sources {ranges(view)}"
        if item.cards and part.state != "ok":
            extras += f" · cards {', '.join(item.cards)}"
        heading = f"{head}{item.heading}" + (f" · {state}{extras}" if written_parts else "")
        lines.append(heading)
        hide = written is not None and item.id not in pointed and (for_answer or part.state == "ok")
        # On checked slides the preview itself usually carries all the source numbers.
        if hide and deck and part.state == "ok" and view:
            heading += f" · sources {ranges(view)}"
        compact.append(heading)
        if item.notes:
            lines.append(f"      Writer notes: {_one_line(item.notes, 400)}")
            if not (hide and for_answer):
                compact.append(lines[-1])
        if written is None:
            continue
        start = len(lines)
        if deck:
            lines += [f"      {row}" for row in _deck_text(numbering.text(written.text)) if row]
        else:
            lines += [
                f"      ¶{n} {_one_line(numbering.text(chunk), 200)}"
                for n, chunk in enumerate(_paragraphs(written.text), start=1)
            ]
        if not hide:
            compact.extend(lines[start:])
    if not lines and not for_answer:
        lines = compact = ["  (nothing is planned yet)"]
    return Part("part previews", ("\n".join(lines), "\n".join(compact)), 1 if for_answer else 4)


def _material_overview(material: Notes) -> Part:
    groups = (
        ("Document", material.sources),
        ("Saved answer", material.knowledge),
        ("Discussion", material.discussions),
    )
    counts = [
        f"{len(items)} {kind.lower()}{'s' if len(items) != 1 else ''}"
        for kind, items in groups if items
    ]

    def overview(limit: int) -> str:
        rows = ["Material available in the chosen scope (overview, not citable passages):"]
        for kind, items in groups:
            for title, text in items:
                description = f" — {_one_line(text, limit)}" if limit else ""
                rows.append(f"- {kind}: {_one_line(title, 160)}{description}")
        return "\n".join(rows)

    return Part("material", (
        overview(400), overview(100), overview(0), "Material available: " + ", ".join(counts),
    ), 5)


def _history(v: View) -> Part:
    exchanges = list(v.history)[-v.limits.history:]
    if not exchanges:
        return Part("history", ("(nothing before this message)",))

    def messages(limit: int) -> list[str]:
        return [
            f"You: {_one_line(said, limit)}\nGunther: {_one_line(replied, limit)}"
            for said, replied in exchanges
        ]

    short = messages(200)
    return Part("history", (
        "\n".join(messages(600)),
        *("\n".join(short[n:]) for n in range(len(short))),
        "(earlier exchanges omitted to fit this model)",
    ), 3)


def _pointed(text: str, quote: str) -> Part:
    def indent(body: str) -> str:
        return "\n".join(f"      {row}" if row.strip() else "" for row in body.splitlines())

    at = text.find(quote) if quote else -1
    if at < 0:
        excerpt = text[:1500]
    else:
        start = text.rfind("\n\n", 0, at)
        end = text.find("\n\n", at + len(quote))
        excerpt = text[start + 2 if start >= 0 else 0:end if end >= 0 else None]
    return Part("pointed text", (indent(text), indent(excerpt)), 2)


def build_view(
    v: View, *, window: int | None = None, limits: ContextLimits | None = None,
    system: str = "", levels: dict[str, int] | None = None,
) -> str:
    return build_view_fitted(v, window=window, limits=limits, system=system, levels=levels)[0]


def build_view_fitted(
    v: View, *, window: int | None = None, limits: ContextLimits | None = None,
    system: str = "", levels: dict[str, int] | None = None, output: int | None = None,
) -> tuple[str, int]:
    """The orchestrator's view, as text. Its headings and their order are a contract."""

    ws, brief = v.workspace, v.brief
    work = active_work(ws)
    out = [f"Library: {v.library}. Web: {'on' if v.web else 'off'}."]
    out.append(
        "Mode: revise the active verified version." if v.revising else "Mode: plan for approval."
    )
    for kind in [work.spec.kind] if work else ["slides", "report"]:
        options = (
            f"Layouts: {', '.join(studio_format.LAYOUTS)}"
            if kind == "slides"
            else "Types: " + ", ".join(
                f"{item.id} ({item.label})" for item in OUTPUT_TYPES.values() if item.shape == kind
            )
        )
        if kind == "slides":
            options += f". Uses: {', '.join(DECK_USES)}"
        stages = "understand → propose"
        if v.revising:
            stages = (
                "make → verify" if SHAPES[kind].pipeline == "direct"
                else "understand → plan → write → review"
            )
        out.append(f"{kind} in Studio: {stages}. {options}")
    out.append("Brief (you said = the user's words; edited = the user typed it; guessed = yours):")
    shown = [
        _line("- goal:", brief.goal, "") if brief.goal else None,
        _line("- audience:", brief.audience, "") if brief.audience else None,
        *(_line("- constraint:", line) for line in brief.constraints),
        *(_line("- emphasize:", line) for line in brief.emphasize),
        *(_line("- avoid:", line) for line in brief.avoid),
        *(f"- open: {line.text}" for line in brief.open),
    ]
    out += [row for row in shown if row] or ["- (nothing yet)"]
    parts = [Part("brief", ("\n".join(out),))]
    out = []
    material = v.material
    has_material = bool(material.sources or material.knowledge or material.discussions)
    if has_material:
        parts.append(_material_overview(material))
    sources = v.pool.by_ref()
    numbering = Numbering(work.version_map if work and v.revising else [], list(sources))
    # New sources go after the conversation so a search leaves the outline cached.
    opening, additions = [], []
    readings, restored = {}, []
    for ref in dict.fromkeys(numbering.order):
        if ref not in sources:
            continue
        item = sources[ref]
        number = numbering.view(ref)
        added = v.opening_pool_top is not None and ref > v.opening_pool_top
        titles = additions if added else opening
        titles.append(f"  [{number}] {_one_line(item.title, 60)} ({item.kind})")
        passage = v.reads.get(item.key) or item.context
        if passage and (v.evidence_allowed is None or v.evidence_allowed(item)):
            if item.key in v.reads:
                readings[item.key] = (number, passage)
            else:
                restored.append((number, passage))
    out.append("Pool:")
    if opening:
        out += opening
    else:
        out.append(
            "  At the start of this turn, no evidence passages loaded yet; "
            "the material above is available." if has_material else "  (empty at turn start)"
        )
    focus = v.focus or {}
    position = focus.get("section")
    if work:
        shape = SHAPES[work.spec.kind]
        name = shape.name
        spec = work.spec
        out.append(
            f'The active {name} "{work.title or "untitled"}": '
            + " · ".join(
                part
                for part in (
                    _line("use", spec.use, "not set") if name == "deck" else "",
                    _line("length", spec.length),
                    _line("output type", spec.output_type) if name != "deck" else "",
                )
                if part
            )
        )
        if work.plan is not None:
            out.append("The plan's catalog type is fixed. Start a separate plan to change it.")
        out.append("Parts:")
    parts.append(Part("pool and work", ("\n".join(out),)))
    pointed_id = None
    if work:
        if position and 1 <= position <= len(work.outline):
            pointed_id = work.outline[position - 1].id
        parts.append(part_lines(
            work, brief, numbering, written_parts=v.revising,
            pointed=[pointed_id] if pointed_id else [],
        ))
    parts.extend([Part("conversation", ("Conversation:",)), _history(v)])
    out = []
    if v.asked is not None:
        options = " | ".join(v.asked.options)
        status = "this message answers it" if v.kind == "answer" else "pending"
        out.append(f'You asked: "{v.asked.question}" Options: {options} ({status})')
    if additions:
        out += ["Added to the pool this turn:", *additions]
    if out:
        parts.append(Part("question and additions", ("\n".join(out),)))
        out = []

    def passages(rows, limit=EXCERPT_CHARS, *, header=True):
        lines = ["Passages from the pool:"] if header else []
        lines.extend(f"  [{number}] {_one_line(text, limit)}" for number, text in rows)
        return "\n".join(lines)

    # Preserve the shared cap and display order at full size. Read recency comes from the turn,
    # independent of the source numbers assigned by the saved version.
    cap = CONTEXT_CHARS // EXCERPT_CHARS
    current = list(readings.values())[:cap]
    restored = restored[:cap - len(current)]
    if current:
        newest = [key for key in v.reads if key in readings][-4:]
        recent = [row for key, row in readings.items() if key in newest]
        parts.append(Part("readings", (
            passages(current), passages(recent), passages(recent, 250),
        ), 1))
    if restored:
        parts.append(Part("restored", (
            passages(restored, header=not current), passages(restored[:4], header=not current), "",
        ), 6))
    if ws.works:
        listed = []
        for number, each in enumerate(ws.works, start=1):
            kind = SHAPES[each.spec.kind].name
            saved = f"version {v.versions[each.key]}" if each.key in v.versions else "not saved yet"
            active = " (active)" if each.key == ws.active else ""
            listed.append(f'[{number}] {kind} "{each.title or "untitled"}" {saved}{active}')
        out.append("Artifacts: " + " · ".join(listed))
    else:
        out.append("Artifacts: none yet.")
    if work:
        approach, outline = approach_state(work, brief), outline_state(work)
        said = {
            "ok": "up to date",
            "not_written": "not written yet",
            "out_of_date": f"out of date ({approach.why})",
        }[approach.state]
        line = f"Approach: {said}."
        if outline.state == "out_of_date":
            line += f" Outline: out of date ({outline.why})."
        elif outline.state == "not_written" and approach.state != "not_written":
            line += " Outline: not planned yet."
        out.append(line)
        if work.approach:
            facts = [
                f"{label}: {work.approach[key]}"
                for label, key in (
                    ("Question", "question"),
                    ("Answer", "answer"),
                    ("Structure", "structure"),
                )
                if work.approach.get(key)
            ]
            extra = f" ({v.pool.top - work.approach_top} sources found since it was written)"
            out.append(
                "  "
                + " / ".join(_one_line(fact, 160) for fact in facts)
                + (extra if v.pool.top > work.approach_top else "")
            )
    parts.append(Part("artifacts and approach", ("\n".join(out),)))
    log = [f"- {row}" for row in ws.log[-v.limits.log:]] or ["- (none)"]
    parts.append(Part("change log", (
        "Changes so far:\n" + "\n".join(log),
        "Changes so far:\n" + "\n".join(log[-4:]),
        "",
    ), 7))

    def notes(rows: Sequence[str], limit: int | None = None) -> str:
        shown = [f"- {_one_line(row, limit) if limit else row}" for row in rows]
        return "This turn so far:\n" + "\n".join(shown or ["- (nothing yet)"])

    parts.append(Part("turn notes", (
        notes(v.notes), notes(v.notes[-6:], 300), notes(v.notes[-3:], 300),
        notes(v.notes[-3:], 120),
    ), 8))
    if v.not_done:
        parts.append(Part("not done", ("Not done:\n" + "\n".join(f"- {r}" for r in v.not_done),)))
    quote = focus.get("quote") or ""
    if work and (position or quote):
        how = "selected" if focus.get("selected", True) else "on screen"
        line = f"Pointed at ({how}): "
        if pointed_id:
            line += f"part {position}, in full"
        elif position:
            line += f"part {position} (there is no such part)"
        if quote:
            line += f"{'; ' if position else ''}selected text: “{quote}”"
        parts.append(Part("selection", (line,)))
        written = work.parts.get(pointed_id) if pointed_id and v.revising else None
        if written is not None:
            body = "\n".join(_deck_text(written.text, None)) if name == "deck" else written.text
            parts.append(_pointed(numbering.text(shape.markup(body)), quote))
    label = {
        "message": "message",
        "plan": "planning feedback",
        "answer": "answer to your question",
        "start": "use current settings",
        "continue": '"continue"',
    }.get(v.kind, v.kind)
    parts.append(Part("latest", (f"Latest message ({label}):\n{v.text}",)))
    decisions, calls, searches = v.left
    left = f"Budget left: {decisions} decisions · {calls} model calls · {searches} searches"
    limits = limits or ContextLimits(window=window)
    if output is None:
        # Standalone views have no model-specific thinking allowance or output floor.
        output = DIALECTS["none"].reserve_tokens(
            None, default_reply=DECISION_RESERVE, window=limits.window,
        )
    budget = budget_for_limits(limits, system, output=output)
    levels = levels if levels is not None else {}
    # Charge the notice too. It can force another cut, but levels only ever increase.
    tail = left
    while True:
        texts, overflow = fit([*parts, Part("budget", (tail,))], budget, levels)
        cuts = []
        for part, text in zip(parts, texts[:-1], strict=True):
            if text == part.versions[0]:
                continue
            level = levels[part.name]
            if part.name == "history" and level > 1:
                cuts.append(omitted(level - 1, "exchange"))
            elif part.name in ("readings", "restored"):
                count = len(current) if part.name == "readings" else len(restored)
                dropped = max(0, count - 4) if text else count
                label = "new" if part.name == "readings" else "earlier"
                if dropped:
                    cuts.append(omitted(dropped, f"{label} passage"))
                else:
                    cuts.append(f"{label} passages shortened")
            else:
                cuts.append(part.name)
        notice = " · view cut to fit this model: " + ", ".join(cuts) if cuts else ""
        if tail == left + notice:
            return "\n".join(filter(None, texts)), overflow
        tail = left + notice


def _brief_json(brief: ConversationBrief, spec: WorkSpec | None) -> dict[str, Any]:
    def line(item: Line | None) -> dict[str, str] | None:
        return {"text": item.text, "mark": item.mark} if item else None

    return {
        "brief": {
            "goal": line(brief.goal),
            "audience": line(brief.audience),
            "constraints": [line(x) for x in brief.constraints],
            "open": [line(x) for x in brief.open],
            "emphasize": [x.model_dump(mode="json", by_alias=True) for x in brief.emphasize],
            "avoid": [x.model_dump(mode="json", by_alias=True) for x in brief.avoid],
        },
        "spec": None
        if spec is None
        else {
            "kind": spec.kind,
            "use": line(spec.use),
            "length": line(spec.length),
            "outputType": line(spec.output_type),
        },
    }
