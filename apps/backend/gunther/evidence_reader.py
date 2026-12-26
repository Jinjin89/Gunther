"""Read passages and their figures within the revision that supplied the evidence."""

import json
import re
from collections.abc import Collection, Iterable
from itertools import groupby
from textwrap import shorten
from typing import Literal

from sqlalchemy import String, cast, select
from sqlalchemy.orm import Session

from gunther.document_structure import evidence_eligible
from gunther.evidence import CONTEXT_CHARS, Evidence, ReadResult, ToolFailure
from gunther.models import (
    Asset,
    BlockElementMap,
    ContentBlock,
    DocumentElement,
    Source,
    SourceIndexHead,
    SourceRevision,
)
from gunther.schemas import ConversationCitationOut

SECTION_CHARS = CONTEXT_CHARS
# Leave at least half a section's planning space for the actual read.
OUTLINE_CHARS = SECTION_CHARS // 2
ADJACENT_CHARS = 4000
FIGURE_DISTANCE = 4


def pinned_revision(session: Session, source_id: str, revision_id: str) -> SourceRevision | None:
    return session.scalar(
        select(SourceRevision).where(
            SourceRevision.id == revision_id, SourceRevision.source_id == source_id,
        )
    )


def readable_blocks(revision_id: str, block_ids: Collection[str] | None = None):
    query = (
        select(ContentBlock)
        .where(
            ContentBlock.revision_id == revision_id,
            evidence_eligible(ContentBlock.kind, ContentBlock.payload_json, include_headings=True),
        )
        .order_by(ContentBlock.ordinal)
    )
    return query if block_ids is None else query.where(ContentBlock.id.in_(block_ids))


def passage_block(
    session: Session, citation: ConversationCitationOut, block_ids: Collection[str] | None = None,
    *, exact_quote: bool = False,
) -> ContentBlock | None:
    """Resolve a saved citation's anchor. Older citations may have only a quote."""

    if citation.block_id:
        if block_ids is not None and citation.block_id not in block_ids:
            return None
        block = session.get(ContentBlock, citation.block_id)
        if block is None or (
            citation.source_revision_id and block.revision_id != citation.source_revision_id
        ):
            return None
        if pinned_revision(session, citation.source_id, block.revision_id) is None:
            return None
        return block

    revision_id = citation.source_revision_id or session.scalar(
        select(SourceIndexHead.revision_id).where(SourceIndexHead.source_id == citation.source_id)
    )
    if not revision_id or pinned_revision(session, citation.source_id, revision_id) is None:
        return None
    query = readable_blocks(revision_id, block_ids)
    exact = list(session.scalars(query.where(ContentBlock.content == citation.quote).limit(2)))
    if exact or exact_quote:
        return exact[0] if len(exact) == 1 and citation.quote.strip() else None
    # A legacy search passage may start partway through a block or span several.
    quote = " ".join(citation.quote.split())
    if len(quote) >= 20:
        for block in session.scalars(query):
            text = " ".join(block.content.split())
            if quote[:60] in text or (len(text) >= 40 and quote.startswith(text[:60])):
                return block
    return None


def section_blocks(
    session: Session, block: ContentBlock, block_ids: Collection[str] | None = None,
) -> list[ContentBlock]:
    """Grow around the passage within its heading, or within three blocks on each side."""

    if not evidence_eligible(block.kind, block.payload_json, include_headings=True):
        return []
    query = readable_blocks(block.revision_id, block_ids)
    if block.heading_path_json and block.heading_path_json != "[]":
        query = query.where(ContentBlock.heading_path_json == block.heading_path_json)
    else:
        query = query.where(ContentBlock.ordinal.between(block.ordinal - 3, block.ordinal + 3))
    blocks = list(session.scalars(query))
    at = next((i for i, item in enumerate(blocks) if item.id == block.id), None)
    if at is None:
        return []
    low = high = at
    size = len(blocks[at].content)
    # Even readings without paths can contain explicit headings. Do not cross
    # them, including when two sections share the same heading text.
    start = next((i for i in range(at, -1, -1) if blocks[i].kind == "heading"), 0)
    stop = next(
        (i for i in range(at + 1, len(blocks)) if blocks[i].kind == "heading"), len(blocks),
    )
    turn = 0
    while size < SECTION_CHARS:
        if turn % 2 == 0 and high + 1 < stop:
            step, edge = 1, high + 1
        elif low > start:
            step, edge = -1, low - 1
        elif high + 1 < stop:
            step, edge = 1, high + 1
        else:
            break
        if size + len(blocks[edge].content) + 2 > SECTION_CHARS:
            break
        size += len(blocks[edge].content) + 2
        if step > 0:
            high = edge
        else:
            low = edge
        turn += 1
    return blocks[low : high + 1]


def read_snapshot(blocks: Iterable[ContentBlock], limit: int = SECTION_CHARS) -> ReadResult:
    pieces: list[str] = []
    spans: list[dict[str, object]] = []
    size = 0
    locator = ""
    for block in blocks:
        if not pieces:
            locator = block.locator
        remaining = limit - size - (2 if pieces else 0)
        if remaining <= 0:
            break
        piece = block.content[:remaining]
        pieces.append(piece)
        size += len(piece) + (2 if len(pieces) > 1 else 0)
        span: dict[str, object] = {
            "blockId": block.id,
            "revisionId": block.revision_id,
            "start": 0,
            "end": len(piece),
            "anchor": json.loads(block.anchor_json),
        }
        if block.ordinal is not None:
            span["ordinal"] = block.ordinal
        spans.append(span)
    return ReadResult("\n\n".join(pieces), spans, locator)


def _passage_anchor(
    session: Session,
    item: Evidence,
    *,
    source_ids: Collection[str] | None = None,
    block_ids: Collection[str] | None = None,
    pinned_keys: Collection[tuple[str, str, str]] = (),
    ask: bool = True,
) -> tuple[ConversationCitationOut, ContentBlock]:
    """Validate the pool entry before exposing any part of its revision."""

    citation = item.citation
    if (
        item.kind != "library"
        or not isinstance(citation, ConversationCitationOut)
        or citation.kind != "library"
        or not citation.source_id
    ):
        raise ToolFailure("Only a passage from the library can be read further.")
    if (
        source_ids is not None
        and citation.source_id not in source_ids
        and item.key not in pinned_keys
    ):
        raise ToolFailure("That passage is outside the current source selection.")
    if ask and session.scalar(select(Source.id).where(
        Source.id == citation.source_id, Source.trashed_at.is_(None),
    )) is None:
        raise ToolFailure("That source is no longer available.")
    block = passage_block(session, citation, block_ids, exact_quote=ask)
    if block is None or not evidence_eligible(
        block.kind, block.payload_json, include_headings=True,
    ):
        raise ToolFailure("That passage is missing or has no unique anchor in its source.")
    if ask and (not citation.source_revision_id or not citation.block_id):
        # Open and subsequent reads share this turn's citation. Resolve an old
        # quote once, before the index head can change between tool calls.
        citation.source_revision_id = block.revision_id
        citation.block_id = block.id
        citation.anchor = json.loads(block.anchor_json)
    return citation, block


def read_passage(
    session: Session,
    item: Evidence,
    *,
    window: Literal["section", "adjacent"],
    source_ids: Collection[str] | None = None,
    block_ids: Collection[str] | None = None,
    pinned_keys: Collection[tuple[str, str, str]] = (),
) -> tuple[ConversationCitationOut, ReadResult]:
    """Expand eligible pool evidence inside the caller's scope and its pinned revision."""

    citation, block = _passage_anchor(
        session, item, source_ids=source_ids, block_ids=block_ids, pinned_keys=pinned_keys,
        ask=window == "section",
    )
    if window == "adjacent":
        around = readable_blocks(block.revision_id, block_ids).where(
            ContentBlock.ordinal.between(block.ordinal - 2, block.ordinal + 2)
        )
        return citation, read_snapshot(session.scalars(around), ADJACENT_CHARS)
    return citation, read_snapshot(section_blocks(session, block, block_ids))


def _caption(block: ContentBlock) -> str:
    if block.kind not in {"table", "figure", "caption"}:
        return ""
    return json.loads(block.payload_json or "{}").get("caption") or block.content


def source_outline(
    session: Session,
    item: Evidence,
    *,
    source_ids: Collection[str] | None = None,
    block_ids: Collection[str] | None = None,
) -> str:
    """List the sections and visuals visible in this passage's pinned reading."""

    _, anchor = _passage_anchor(session, item, source_ids=source_ids, block_ids=block_ids)
    blocks = session.scalars(readable_blocks(anchor.revision_id, block_ids))
    heading_id = None

    def section_key(block: ContentBlock) -> tuple[str | None, str]:
        nonlocal heading_id
        if block.kind == "heading":
            heading_id = block.id
        return heading_id, block.heading_path_json

    lines: list[str] = []
    size = 0
    for (_, path), section in groupby(blocks, key=section_key):
        heading = " / ".join(json.loads(path or "[]"))
        pages: set[int] = set()
        captions: list[str] = []
        for count, block in enumerate(section, start=1):
            if count == 1:
                locator = block.locator
                label = f"@{block.ordinal + 1}"
            region = json.loads(block.anchor_json or "{}")
            pages.update(page for page in region.get("pages") or [] if isinstance(page, int))
            if isinstance(region.get("page"), int):
                pages.add(region["page"])
            if block.kind == "heading" and not heading:
                heading = block.content
            # Only list the first chunk of a multi-block table or figure.
            if not region.get("elementCharStart") and (caption := _caption(block)):
                # Give each caption at most the space of a source title.
                summary = shorten(caption, 160, placeholder="…")
                captions.append(f"  {block.kind.title()} · {summary} @{block.ordinal + 1}")
        if pages:
            locator = f"p. {min(pages)}" if len(pages) == 1 else f"pp. {min(pages)}–{max(pages)}"
        title = heading or "Source"
        location = f" · {locator}" if locator and locator != title else ""
        summary = f"{title} · {count} block{'s' if count != 1 else ''}{location}"
        for line in (f"{summary} {label}", *captions):
            if size + len(line) + 2 > OUTLINE_CHARS:
                return "\n".join([*lines, "…"]) if lines else line[:OUTLINE_CHARS - 1] + "…"
            lines.append(line)
            size += len(line) + 1
    if not lines:
        raise ToolFailure("This source has no readable contents in the current selection.")
    return "\n".join(lines)


def read_targeted(
    session: Session,
    item: Evidence,
    focus: str,
    *,
    source_ids: Collection[str] | None = None,
    block_ids: Collection[str] | None = None,
) -> ReadResult:
    """Find a heading, caption, locator or literal passage within the visible revision."""

    def normalized(text: str) -> str:
        return " ".join(text.casefold().split())

    needle = normalized(focus)
    if not needle:
        return read_passage(
            session, item, window="section", source_ids=source_ids, block_ids=block_ids,
        )[1]
    _, anchor = _passage_anchor(session, item, source_ids=source_ids, block_ids=block_ids)
    visible = readable_blocks(anchor.revision_id, block_ids)
    # The label uses the block's revision ordinal, independent of the visible subset.
    label = re.fullmatch(r"@([0-9]+)", needle)
    if label:
        best = session.scalar(visible.where(cast(ContentBlock.ordinal + 1, String) == label[1]))
    else:
        literal = re.escape(needle)
        boundary = re.compile(r"(?<!\w)" + literal + r"(?!\w)")

        def quality(value: str) -> int:
            value = normalized(value)
            if needle == value:
                return 3
            if boundary.search(value):
                return 2
            # Allow partial terms in unsegmented prose, never a partial number.
            return int(needle in value and not needle[0].isdigit() and not needle[-1].isdigit())

        best = None
        best_rank = None
        for block in session.scalars(visible):
            path = json.loads(block.heading_path_json or "[]")
            heading = block.content if block.kind == "heading" else path[-1] if path else ""
            scores = (
                quality(heading), quality(_caption(block)), quality(" / ".join(path)),
                quality(block.locator), quality(block.content),
            )
            # Match quality first, then prefer a named destination to a mention.
            rank = (max(scores), *scores)
            if rank[0] and (best_rank is None or rank > best_rank):
                best, best_rank = block, rank
    if best is None:
        raise ToolFailure("No matching section or passage in the current selection.")
    return read_snapshot(section_blocks(session, best, block_ids))


def element_positions(revision_id: str):
    return (
        select(BlockElementMap.block_id, DocumentElement.ordinal)
        .join(DocumentElement, DocumentElement.id == BlockElementMap.element_id)
        .where(DocumentElement.revision_id == revision_id)
    )


def figure_reference(
    session: Session, figure: DocumentElement, *, detailed: bool = False,
) -> dict | None:
    payload = json.loads(figure.payload_json or "{}")
    anchor = json.loads(figure.anchor_json or "{}")
    asset_id = payload.get("imageAssetId")
    if not asset_id or session.get(Asset, asset_id) is None:
        return None
    found = {
        "assetId": asset_id,
        "elementId": figure.id,
        "caption": payload.get("caption") or figure.content,
        "page": anchor.get("page"),
        "revisionId": figure.revision_id,
    }
    if detailed:
        found.update(
            region=anchor.get("bbox") or anchor.get("bboxPpm"),
            quality={key: payload[key] for key in ("cropCheck", "glyphCheck") if key in payload},
        )
    return found


def nearby_figures(session: Session, citation: ConversationCitationOut) -> list[dict]:
    if not citation.block_id or not citation.source_revision_id:
        return []
    block = passage_block(session, citation)
    if block is None:
        return []
    anchor = session.execute(
        element_positions(block.revision_id).where(BlockElementMap.block_id == block.id)
        .order_by(DocumentElement.ordinal).limit(1)
    ).first()
    if anchor is None:
        return []
    _, ordinal = anchor
    figures = []
    for figure in session.scalars(
        select(DocumentElement)
        .where(
            DocumentElement.revision_id == block.revision_id,
            DocumentElement.kind == "figure",
            DocumentElement.ordinal.between(ordinal - FIGURE_DISTANCE, ordinal + FIGURE_DISTANCE),
        )
        .order_by(DocumentElement.ordinal)
        .limit(4)
    ):
        found = figure_reference(session, figure)
        page = citation.anchor.get("page")
        if found and (not found["page"] or not page or found["page"] == page):
            figures.append(found)
    return figures
