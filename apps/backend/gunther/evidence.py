"""Evidence, tool bindings and read and search results for Ask and Outputs."""

from __future__ import annotations

import hashlib
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, field
from typing import Any, Literal

EVIDENCE_CHARS = 900
# What the writer and the checker read of a source that was read further.
CONTEXT_CHARS = 6000
EvidenceKey = tuple[str, str, str]
KeyResultRefs = dict[str, tuple[str, dict[EvidenceKey, int]]]


def evidence_provenance(kind: str | None) -> Literal["private", "external", "derived"]:
    if kind == "library":
        return "private"
    if kind == "run":
        return "derived"
    return "external"


@dataclass(frozen=True)
class Evidence:
    """One numbered passage, web page or tool receipt the answer may cite."""

    kind: str
    title: str
    text: str
    locator: str = ""
    status: str = ""
    confidence: float = 0.0
    url: str | None = None
    # Its number in the conversation's pool, once it has one. Never reused or changed.
    ref: int | None = None
    # What the caller needs to turn this into a citation; opaque here.
    payload: Any = None
    # More of the source than the card shows, for the model to read; the card keeps `text`.
    context: str = ""
    extraction_warnings: tuple[dict[str, Any], ...] = ()
    run_id: str | None = None
    tool_name: str | None = None
    epistemic_label: str | None = None
    table_rows: list[dict[str, Any]] = field(default_factory=list, hash=False)

    @property
    def citation(self) -> Any:
        return (
            self.payload[0] if isinstance(self.payload, tuple) and self.payload else self.payload
        )

    @property
    def feed_version(self) -> str | None:
        if self.kind != "feed":
            return None
        metadata = getattr(self.citation, "source_metadata", None)
        version = metadata.get("feedVersion") if isinstance(metadata, dict) else None
        return version if isinstance(version, str) and version else None

    @property
    def key(self) -> EvidenceKey:
        citation = self.citation
        if self.kind in {"run", "feed"}:
            identity = self.run_id if self.kind == "run" else (
                getattr(citation, "feed_item_id", "") or self.url
            )
            digest = hashlib.sha256(self.text.encode()).hexdigest()
            if version := self.feed_version:
                digest = f"{version}:{digest}"
            return (self.kind, identity or self.title, digest)
        source = getattr(citation, "source_id", "")
        revision = getattr(citation, "source_revision_id", "")
        block = getattr(citation, "block_id", "")
        if source and revision and block:
            return (self.kind, source, f"{revision}:{block}")
        return (
            self.kind,
            self.url or source or self.title,
            hashlib.sha256(self.text.encode()).hexdigest(),
        )

    @property
    def source_key(self) -> str:
        citation = self.citation
        work = getattr(citation, "work_identifier", "")
        if self.kind == "feed":
            source = getattr(citation, "feed_item_id", "") or work
        else:
            source = work or getattr(citation, "source_id", "")
        return str(
            source or self.url or f"unidentified:{self.ref or self.key[2]}"
        )


@dataclass(frozen=True)
class KeyResultMatch:
    id: str
    sentence: str
    groups: tuple[tuple[Evidence, ...], ...]


def key_result_refs(
    matches: Iterable[KeyResultMatch], pool: Sequence[Evidence],
) -> KeyResultRefs:
    """Point to complete evidence groups that made it into the numbered pool."""
    numbered = {item.key: item.ref for item in pool if item.ref is not None}
    results: KeyResultRefs = {}
    for match in matches:
        refs = {
            item.key: numbered[item.key]
            for group in match.groups if all(item.key in numbered for item in group)
            for item in group
        }
        if refs:
            results[match.id] = (match.sentence, refs)
    return results


def key_result_lines(results: KeyResultRefs) -> tuple[str, ...]:
    return tuple(
        f"- {text} See {', '.join(f'[{ref}]' for ref in refs.values())}."
        for text, refs in results.values()
    )


def key_result_block(lines: Sequence[str]) -> list[str]:
    if not lines:
        return []
    return [
        "Key results already checked in this library (orientation only; cite the passages):",
        *lines,
    ]


@dataclass(frozen=True)
class ReadResult:
    text: str
    spans: list[dict[str, object]] = field(default_factory=list)
    # A targeted read may start at a different block from the original card.
    locator: str = ""
    table_rows: list[dict[str, Any]] = field(default_factory=list)
    # Reader guidance belongs to the tool observation, outside the quotable passage.
    guidance: dict[str, Any] = field(default_factory=dict)

    def pieces(self) -> list[tuple[dict[str, object], str]]:
        """Recover complete block slices from a read_snapshot, including internal blank lines."""
        parts = []
        offset = 0
        for span in self.spans:
            if not isinstance(span.get("blockId"), str):
                return []
            start, end = span.get("start"), span.get("end")
            if not isinstance(start, int) or not isinstance(end, int) or not 0 <= start <= end:
                return []
            # Markdown tables add server-owned separators and row labels. The
            # citation's start/end still refer to the original source block.
            length = span.get("renderedLength", end - start)
            if not isinstance(length, int) or not 0 <= length <= len(self.text):
                return []
            part = self.text[offset : offset + length]
            if len(part) != length:
                return []
            parts.append((span, part))
            offset += len(part) + 2
        return parts if "\n\n".join(part for _, part in parts) == self.text else []


class ToolFailure(RuntimeError):
    """A tool could not run. The message says why, in plain words."""


@dataclass(frozen=True)
class Tool:
    """Something the agent may do: turn a query into evidence."""

    name: str
    about: str  # one line for the planner
    run: Callable[[str], list[Evidence]]
    where: str  # "your library", "the web": how steps are worded
    # Whether a model judges the results' relevance before they are used.
    grade: bool = False
    # Checked library findings that can lead Ask to other original passages.
    key_results: Callable[[str], list[KeyResultMatch]] | None = None
    kind: Literal["search", "read", "run", "fetch", "stage", "mcp"] = "search"
    reach: frozenset[str] = frozenset()
    serial: bool = False
    input_schema: dict[str, Any] | None = None
    run_call: Callable[[dict[str, Any]], Any] | None = None
    evidence_kind: str | None = None


@dataclass(frozen=True)
class Toolbox:
    """The tools offered for this question, and what the writer should know about them."""

    tools: tuple[Tool, ...] = ()
    # Plain facts for the planner and writer: what the library is about, why a tool is off.
    notes: tuple[str, ...] = ()
    # Reads more of a source in the pool (the text around a passage, or the whole page).
    # Raises ToolFailure with a plain reason when it cannot.
    reader: Callable[[Evidence], str | ReadResult] | None = None
    # Library navigation is scoped to the same numbered evidence as the default read.
    inspector: Callable[[Evidence], str] | None = None
    targeted_reader: Callable[[Evidence, str], str | ReadResult] | None = None
    figure_reader: Callable[[str | int], tuple[Any | None, str, str]] | None = None

    def get(self, name: str) -> Tool | None:
        return next((tool for tool in self.tools if tool.name == name), None)


@dataclass(frozen=True)
class Step:
    """One thing the agent did, as the reply shows it."""

    tool: str
    label: str
    query: str = ""
    found: int = 0
    error: str | None = None
    run_id: str | None = None
    status: str | None = None
    wall_ms: int | None = None
    call_id: str | None = None
    note: str | None = None

    def out(self) -> dict[str, Any]:
        return {
            "tool": self.tool,
            "label": self.label,
            "query": self.query,
            "found": self.found,
            "error": self.error,
            **{key: value for key, value in (
                ("run_id", self.run_id), ("status", self.status), ("wall_ms", self.wall_ms),
                ("call_id", self.call_id), ("note", self.note),
            ) if value is not None},
        }


Events = Callable[[dict[str, Any]], None]
