"""Project the evidence and read it whole or in parts for Studio."""

from __future__ import annotations

import json
import math
import re
import unicodedata
from collections.abc import Sequence
from dataclasses import asdict, dataclass, field, replace
from typing import Any, Literal

from pydantic import BaseModel, Field

from gunther import trace
from gunther.claim_checks import _passage as checker_passage
from gunther.context import (
    ContextLimits,
    Cost,
    Part,
    budget_for_limits,
    fit,
    input_budget,
    tokens,
    trim_text,
)
from gunther.evidence import Evidence, key_result_block
from gunther.llm import ContextLengthError, ModelError
from gunther.output_shapes import SHAPES
from gunther.outputs import Events, Notes, Pool, figure_lines
from gunther.skill_checks import figures_of
from gunther.studio import prompts as P
from gunther.studio import science as S
from gunther.studio.requests import WORKERS, material_request, request_map
from gunther.studio.state import Run

DIRECT_TOKENS = 60_000
PART_TOKENS = 24_000
WRITE_TOKENS = 24_000
STEP_ROOM = 8_000  # instructions, memo and approved outline at the writer


def room_for_whole(
    limits: ContextLimits, *, write_reserve: int = WRITE_TOKENS, step_room: int = STEP_ROOM,
) -> int:
    # Apply the two constraints independently. Learning a second ceiling
    # must never expand the allowance under the first.
    room = DIRECT_TOKENS
    if limits.window is not None:
        combined = input_budget(replace(limits, input=None), Cost(0, write_reserve))
        room = min(room, max(0, combined - step_room))
    if limits.input is not None:
        # A small input cap is shared by the prompt and the evidence. Reserve at
        # most half of that cap for the step, never the writer's reply.
        cap = input_budget(replace(limits, window=None), Cost(0, 0))
        room = min(room, cap - min(step_room, cap // 2))
    return room


def model_limits(gateway, model) -> ContextLimits:
    if hasattr(gateway, "context_limits"):
        return gateway.context_limits(model)
    window = gateway.context_window(model) if hasattr(gateway, "context_window") else None
    return ContextLimits(window=window)


def tighter_limits(first: ContextLimits, second: ContextLimits) -> ContextLimits:
    def smaller(a, b):
        return min((v for v in (a, b) if v is not None), default=None)

    return ContextLimits(
        window=smaller(first.window, second.window), input=smaller(first.input, second.input),
        density=max(first.density, second.density),
    )


def _saved_limits(value: dict[str, Any]) -> ContextLimits | None:
    data = value.get("limits", {"window": value.get("window")})
    if not isinstance(data, dict):
        return None
    window, cap, density = data.get("window"), data.get("input"), data.get("density", 1.0)
    if any(n is not None and (type(n) is not int or n <= 0) for n in (window, cap)):
        return None
    if type(density) not in (float, int) or not math.isfinite(density) or density < 1:
        return None
    return ContextLimits(window, cap, density)


def snapshot(item: Evidence) -> str:
    """The passage Studio makes available to the checker, including its tail."""
    return item.context or item.text


def _header(item: Evidence) -> str:
    where = f" · {item.locator}" if item.locator else ""
    return f"[{item.ref}] ({item.title}{where})"


def _extras(item: Evidence) -> str:
    """Preserve the same source details on the index and the full passage."""
    figures = figures_of(item)
    metadata = getattr(item.citation, "source_metadata", None)
    text = ""
    if figures:
        text += "\n" + "\n".join(figure_lines(item))
        text += "\nFigure provenance: " + json.dumps(figures, ensure_ascii=False)
    text += S.warning_line(item)
    if metadata:
        text += "\nSource metadata: " + json.dumps(metadata, ensure_ascii=False)
    return text


def figure_references(text: str) -> str:
    found = re.findall(r"!\[[^\]]*\]\(gunther-asset:[A-Za-z0-9_-]+\)", text)
    return "\n".join(sorted(set(found)))


def _digest_versions(block: str) -> tuple[str, ...]:
    lines = block.splitlines()
    sizes = (len(lines), max(2, len(lines) // 2), max(2, len(lines) // 4), 2, 0)
    return tuple("".join("\n" + line for line in lines[:size]) for size in sizes)


@dataclass
class Material:
    """A read pinned to source numbers. Only its rendering depends on the current step."""

    items: list[Evidence]
    notes: str
    whole: str
    index_entries: list[tuple[int, str, str, str]]
    figures: str
    form: Literal["whole", "notes"]
    limits: ContextLimits = field(default_factory=ContextLimits)
    digest: list[str] = field(default_factory=list)
    failed_parts: list[tuple[str, str]] = field(default_factory=list)

    @classmethod
    def of(
        cls, items: Sequence[Evidence], limits: ContextLimits | None = None, *,
        notes: str = "", write_reserve: int = WRITE_TOKENS,
    ) -> Material:
        limits = limits or ContextLimits()
        ordered = sorted(items, key=lambda item: item.ref)
        whole = StudioMaterial._material(ordered)
        entries = [
            (item.ref, _header(item), trim_text(item.context or item.text, 200), _extras(item))
            for item in ordered
        ]
        fits = limits.effective_window is None or tokens(notes + whole) <= room_for_whole(
            limits, write_reserve=write_reserve,
        )
        return cls(
            ordered, notes, whole, entries, figure_references(whole),
            "whole" if fits or not ordered else "notes", limits,
        )

    @property
    def saved(self) -> dict[str, Any]:
        state = {
            "notes": self.notes, "form": self.form,
            "digest": list(self.digest), "limits": asdict(self.limits),
        }
        if self.failed_parts:
            state["failed_parts"] = list(self.failed_parts)
        return state

    @staticmethod
    def valid_read(value: Any, notes: str) -> bool:
        if not isinstance(value, dict) or value.get("notes") != notes:
            return False
        digest = value.get("digest")
        if "form" not in value:
            return isinstance(digest, str)
        failed = value.get("failed_parts", [])
        return (
            value["form"] in ("whole", "notes")
            and isinstance(digest, list)
            and all(isinstance(x, str) for x in digest)
            and (value["form"] != "whole" or not (digest or failed))
            and _saved_limits(value) is not None
            and isinstance(failed, list)
            and all(isinstance(p, (list, tuple)) and len(p) == 2
                    and all(isinstance(x, str) for x in p) for p in failed)
        )

    def restore(self, kept: dict[str, Any]) -> bool:
        digest = kept["digest"]
        if isinstance(digest, str):  # Previous checkpoints kept one combined digest.
            digest = [digest] if digest else []
        form = kept.get("form", "notes" if digest else "whole")
        if form == "whole" and self.form != "whole":
            return False
        self.form = form
        self.digest = list(digest)
        self.failed_parts = [(label, text) for label, text in kept.get("failed_parts", ())]
        if "form" in kept and (saved := _saved_limits(kept)):
            self.limits = tighter_limits(self.limits, saved)
        return True

    def _index(self, width: int) -> str:
        return "\n".join(
            header + (" · " + trim_text(opening, width) if width and opening else "") + extras
            for _, header, opening, extras in self.index_entries
        )

    @property
    def index(self) -> str:
        return self._index(200)

    def text(
        self, beside: int = 0, view: Literal["read", "check", "list"] = "read",
        cited: Sequence[int] = (), *, room: int = 0,
    ) -> str:
        if self.form == "whole":
            return self.notes + self.whole
        header = self.notes
        if view == "read":
            header += (
                "This material was read in parts to fit this model. "
                "Cite the original passage numbers listed below.\n\n"
            )
        # Only the opening words differ between index versions.
        parts = [
            Part("header", (header + "Passages:\n",)),
            Part("index", (self.index, self._index(60), self._index(0)), rank=2),
        ]
        if view == "check":
            wanted = set(cited)
            items = [item for item in self.items if item.ref in wanted]
            full = StudioMaterial._material(items)
            passages = "\n\nCited passages (in full):\n\n" + (full or "(none)")
            # The checker's Sources block already contains the bounded start.
            # Keep the rest in source order when duplicating the start won't fit.
            tails = []
            for item in items:
                tail = snapshot(item)[len(checker_passage(item)):]
                if tail:
                    tails.append(f"[{item.ref}] {tail}")
            extra = "\n\nCited passages (continued):\n\n" + "\n\n".join(tails) if tails else ""
            parts.append(Part("cited", (passages, extra, ""), rank=1))
        elif view == "read":
            for i, (label, openings) in enumerate(self.failed_parts):
                warning = f"Passages {label} could not be read into notes by this model"
                shown = f"\n({warning}; their opening words are above.)"
                parts.append(Part(f"failed-{i}", (
                    "\n\n" + openings + shown, shown, f"\n({warning}.)",
                ), rank=2))
            parts.append(Part("digest", ("\n\nNotes from the material:",)))
            parts.extend(
                Part(f"part-{i}", _digest_versions(block), rank=1)
                for i, block in enumerate(self.digest)
            )
        budget = budget_for_limits(self.limits, output=room)
        if budget is not None:
            budget = max(0, budget - beside)
        texts, _ = fit(parts, budget, separator="")
        if view == "read" and any(
            p.rank == 1 and t != p.versions[0] for p, t in zip(parts, texts, strict=True)
        ):
            parts.append(Part("cut", ("\n(Notes cut to fit this model.)",)))
            texts, _ = fit(parts, budget, separator="")
        return "".join(texts)


class Ref(BaseModel):
    text: str = ""
    refs: list[int] = Field(default_factory=list)


class Quote(BaseModel):
    text: str = ""
    who: str = ""
    refs: list[int] = Field(default_factory=list)


class PartNotes(BaseModel):
    facts: list[Ref] = Field(default_factory=list)
    quotes: list[Quote] = Field(default_factory=list)
    themes: list[str] = Field(default_factory=list)


_PUNCTUATION = str.maketrans({"‘": "'", "’": "'", "“": '"', "”": '"', "–": "-", "—": "-"})


def _kept_notes(result: PartNotes, part: Sequence[Evidence]) -> PartNotes:
    def normalized(text: str) -> str:
        text = unicodedata.normalize("NFKC", text).translate(_PUNCTUATION).casefold()
        return " ".join(re.sub(r"(?<=\w)-\s+(?=\w)", "", text).split())

    def contains(source: str, segments: list[str]) -> bool:
        start = 0
        for words in segments:
            at = source.find(words, start)
            if at < 0:
                return False
            start = at + len(words)
        return bool(segments)

    sources = {item.ref: normalized(snapshot(item)) for item in part}
    facts, quotes = [], []
    for fact in result.facts:
        refs = list(dict.fromkeys(r for r in fact.refs if r in sources))
        if refs and fact.text.strip():
            facts.append(fact.model_copy(update={"refs": refs}))
    for quote in result.quotes:
        segments = [s.strip() for s in normalized(quote.text).split("...") if s.strip()]
        refs = [
            r for r in dict.fromkeys(quote.refs) if r in sources and contains(sources[r], segments)
        ]
        if refs:
            quotes.append(quote.model_copy(update={"refs": refs}))
    if len(facts) < len(result.facts) or len(quotes) < len(result.quotes):
        trace.note(
            "compaction", "Dropped ungrounded reading notes",
            facts=len(result.facts) - len(facts), quotes=len(result.quotes) - len(quotes),
        )
    return PartNotes(facts=facts, quotes=quotes, themes=result.themes)


def _note_block(result: PartNotes) -> str:
    lines = [
        f"- {fact.text} {''.join(f'[{r}]' for r in fact.refs)}" for fact in result.facts
    ]
    lines += [
        f'- Quote: "{quote.text}" — {quote.who} {"".join(f"[{r}]" for r in quote.refs)}'
        for quote in result.quotes
    ]
    return "\n".join(lines)


class StudioMaterial:
    @staticmethod
    def _passage(item: Evidence, limit: int | None = None) -> str:
        text = item.context or item.text
        if limit:
            text = text[:limit]
        return _header(item) + "\n" + text.strip() + _extras(item)

    @staticmethod
    def _material(items: Sequence[Evidence]) -> str:
        return "\n\n".join(StudioMaterial._passage(item) for item in items)

    def read(
        self, model, run: Run, pool: Pool, notes: Notes, emit: Events,
        kept: dict[str, Any] | None = None, *, force_notes: bool = False,
    ) -> Material:
        limits = model_limits(self.gateway, model)
        reserve = model.profile.dialect.reserve_tokens(None, WRITE_TOKENS, window=limits.window)
        material = Material.of(
            pool.items, limits, notes=self._notes_text(notes), write_reserve=reserve,
        )
        if Material.valid_read(kept, material.notes) and material.restore(kept):
            return material
        label = "Reading the material"
        # Without a known window only builds apply the soft cap. Conversation
        # checks can still show the original evidence without taking notes.
        if limits.effective_window is None and tokens(
            material.notes + material.whole
        ) > DIRECT_TOKENS:
            material.form = "notes"
        if not material.items or (material.form == "whole" and not force_notes):
            material.form = "whole"
            if SHAPES[run.spec.kind].pipeline == "direct":
                self._stage(emit, "read", label, "running")
                self._stage(emit, "read", label, "done", f"{len(material.items)} passages")
            return material

        material.form = "notes"
        self._stage(emit, "read", label, "running")
        try:
            count = self._read_parts(model, run, material)
        except ModelError as error:
            self._stage(emit, "read", label, "failed", str(error))
            raise
        material.limits = tighter_limits(material.limits, model_limits(self.gateway, model))
        self._stage(emit, "read", label, "done", f"{count} parts")
        return material

    def _read_parts(self, model, run: Run, material: Material) -> int:
        limits = material.limits
        what = SHAPES[run.spec.kind].what
        task = P.NOTES.format(what=what, brief=run.spec.brief or "(none)", kind=what)
        part_tokens = PART_TOKENS
        if limits.effective_window is not None:
            system, prompt = material_request("", task, run.spec)
            cost = self.gateway.measure(
                model, system=system, messages=prompt, schema=PartNotes,
                schema_at="end", effort="low",
            )
            available = input_budget(limits, cost)
            part_tokens = min(PART_TOKENS, available - cost.input)
            if part_tokens < 2_000:
                cap = limits.effective_window
                kind = "context window" if cap == limits.window else "input limit"
                raise ModelError(
                    f"{model.display} has a {cap:,}-token {kind}, too small to take notes."
                )
        parts: list[list[Evidence]] = [[]]
        size = 0
        for item in material.items:
            cost = tokens(self._passage(item))
            if parts[-1] and size + tokens("\n\n") + cost > part_tokens:
                parts.append([])
                size = 0
            if parts[-1]:
                size += tokens("\n\n")
            parts[-1].append(item)
            size += cost

        def note(part: list[Evidence]):
            try:
                result = self._json(
                    model, PartNotes, *material_request(self._material(part), task, run.spec),
                    "low",
                )
                return [(part, _kept_notes(result, part))]
            except ContextLengthError as error:
                if error.emitted:
                    raise
                if len(part) <= 1:
                    passage = f"passage [{part[0].ref}]" if part else "the reading instructions"
                    raise ModelError(
                        f"{model.display} cannot fit {passage} in its context window. {error}"
                    ) from error
                return [row for item in part for row in note([item])]
            except ModelError as error:
                return [(part, error)]

        results = request_map(note, parts, WORKERS)
        last_error = None
        for group in results:
            blocks, failed, reasons = [], [], []
            for part, result in group:
                if isinstance(result, ModelError):
                    last_error = result
                    failed.extend(part)
                    reasons.append(str(result))
                else:
                    blocks.append(_note_block(result))
            if failed:
                self.skipped.append({
                    "step": "read", "label": "Some passages were not read into notes",
                    "reason": " ".join(dict.fromkeys(reasons)),
                })
                # A successful passage between failures must not be labelled as failed.
                ranges: list[list[int]] = []
                for item in failed:
                    if ranges and ranges[-1][-1] + 1 == item.ref:
                        ranges[-1].append(item.ref)
                    else:
                        ranges.append([item.ref])
                label = ", ".join(
                    f"[{refs[0]}]–[{refs[-1]}]" if len(refs) > 1 else f"[{refs[0]}]"
                    for refs in ranges
                )
                openings = "\n".join(f"[{i.ref}] {trim_text(snapshot(i), 1000)}" for i in failed)
                material.failed_parts.append((label, openings))
            if blocks:
                material.digest.append("\n".join(blocks))
        if last_error and not any(material.digest):
            raise last_error
        return len(parts)

    @staticmethod
    def _notes_text(notes: Notes) -> str:
        lines = key_result_block(notes.key_results)
        if notes.knowledge:
            lines.append("The person's saved notes (context, never cited):")
            lines += [f"- {title}: {text[:600]}" for title, text in notes.knowledge]
        if notes.discussions:
            lines.append("The person's earlier discussions (context, never cited):")
            lines += [f"- {title}: {text[:400]}" for title, text in notes.discussions]
        if notes.extraction_gaps:
            lines.append("Selected-source access/extraction gaps (do not guess around them):")
            lines += [f"- {text[:600]}" for text in notes.extraction_gaps]
        return ("\n".join(lines) + "\n\n") if lines else ""
