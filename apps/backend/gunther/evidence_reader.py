"""Read passages and their figures within the revision that supplied the evidence."""

from __future__ import annotations

import json
import re
from collections.abc import Collection, Iterable, Iterator, Mapping
from dataclasses import dataclass
from itertools import groupby
from pathlib import Path
from textwrap import shorten
from typing import Any, Literal

from sqlalchemy import String, cast, select
from sqlalchemy.orm import Session

from gunther.config import get_settings
from gunther.digest import MAX_VISION_BYTES, VISION_TYPES
from gunther.document_model import table_text
from gunther.document_structure import evidence_eligible
from gunther.evidence import CONTEXT_CHARS, Evidence, ReadResult, ToolFailure
from gunther.llm import Image
from gunther.models import (
    Asset,
    BlockElementMap,
    ContentBlock,
    DocumentElement,
    ElementAsset,
    Source,
    SourceIndexHead,
    SourceRevision,
)
from gunther.schemas import ConversationCitationOut
from gunther.tools.staging import verified_bytes

SECTION_CHARS = CONTEXT_CHARS
# Leave at least half a section's planning space for the actual read.
OUTLINE_CHARS = SECTION_CHARS // 2
ADJACENT_CHARS = 4000
FIGURE_DISTANCE = 4


@dataclass(frozen=True)
class ResolvedFigure:
    image: Image | None
    caption: str
    locator: str
    source_id: str | None = None
    revision_id: str | None = None
    block_ids: tuple[str, ...] = ()

    # Older readers consume only the display triple.
    def __iter__(self) -> Iterator[Image | str | None]:
        return iter((self.image, self.caption, self.locator))

    def __getitem__(self, index: int) -> Image | str | None:
        return (self.image, self.caption, self.locator)[index]


@dataclass(frozen=True)
class OutlineResult:
    text: str
    source_id: str | None = None
    revision_id: str | None = None
    block_ids: tuple[str, ...] = ()

    def __contains__(self, value: str) -> bool:
        return value in self.text

    def __len__(self) -> int:
        return len(self.text)

    def endswith(self, suffix: str) -> bool:
        return self.text.endswith(suffix)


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


def _table_grid(payload: dict, limit: int) -> tuple[list[str], dict[int, dict[int, str]]]:
    """Keep sparse cells sparse until their actual row will be displayed."""
    table = payload.get("table", payload)
    if not isinstance(table, dict):
        return [], {}
    grid: dict[int, dict[int, str]] = {}
    header_rows: set[int] = set()
    for cell in table.get("table_cells") or ():
        if not isinstance(cell, dict):
            return [], {}
        row = cell.get("start_row_offset_idx")
        col = cell.get("start_col_offset_idx")
        # A sparse coordinate must never allocate more separators than the read can hold.
        if type(row) is not int or type(col) is not int or row < 0 or not 0 <= col < limit:
            return [], {}
        grid.setdefault(row, {})[col] = str(cell.get("text", "")).strip()
        if cell.get("column_header"):
            header_rows.add(row)
    if grid:
        labels: dict[int, list[str]] = {}
        for number in sorted(header_rows):
            for col, value in grid.pop(number).items():
                if value:
                    labels.setdefault(col, []).append(value)
        return [
            " / ".join(labels.get(c, [])) for c in range(max(labels, default=-1) + 1)
        ], grid
    values = table.get("rows")
    headers = table.get("headers", [])
    if not isinstance(headers, list) or not isinstance(values, list):
        return [], {}
    for index, cells in enumerate(values):
        if not isinstance(cells, list) or len(cells) > limit:
            return [], {}
        if cells:
            grid[index] = {j: str(value) for j, value in enumerate(cells)}
    return [str(v) for v in headers], grid


def _table_read(block: ContentBlock, limit: int) -> tuple[str, list[dict[str, Any]], int]:
    """Only complete displayed rows become eligible for a table-cell citation."""
    payload = json.loads(block.payload_json or "{}")
    headers, rows = _table_grid(payload, limit)
    if not rows:
        return "", [], 0
    width = max(len(headers), max(max(row) for row in rows.values()) + 1)
    if width > limit:
        return "", [], 0
    headers.extend([""] * (width - len(headers)))
    ordinal = payload.get("elementOrdinal")
    table_id = f"{block.revision_id}:t{ordinal}" if type(ordinal) is int else block.id

    def line(values: list[str]) -> str:
        escaped = (v.replace("\\", "\\\\").replace("|", "\\|") for v in values)
        return "| " + " | ".join(" ".join(v.splitlines()) for v in escaped) + " |"

    lines = [line(["Row ID", *headers]), line(["---"] * (width + 1))]
    size = sum(map(len, lines)) + 1
    kept = []
    end = 0
    anchor = json.loads(block.anchor_json or "{}")
    offset = anchor.get("elementCharStart", 0)
    # Each chunk carries its whole exhibit's payload. Recover the canonical
    # row offsets before slicing so repeated values cannot change row identity.
    positions = {}
    table = payload.get("table", payload)
    if not isinstance(offset, int) or offset < 0:
        return "", [], 0
    if table.get("table_cells"):
        original = table_text(table)
        if original[offset:offset + len(block.content)] != block.content:
            if "elementCharStart" in anchor:
                return "", [], 0
        else:
            by_number: dict[int, list[dict]] = {}
            for cell in table["table_cells"]:
                by_number.setdefault(cell["start_row_offset_idx"], []).append(cell)
            cursor = 0
            for index, members in sorted(by_number.items()):
                length = len(table_text({"table_cells": members}))
                positions[index] = (cursor, cursor + length)
                cursor += length + 1
    elif offset:
        return "", [], 0

    for index, row in sorted(rows.items()):
        start, stop = positions.get(index, (0, len(block.content)))
        if start < offset or stop > offset + len(block.content):
            continue
        cells = [row.get(column, "") for column in range(width)]
        row_id = f"{table_id}:r{index + 1}"
        rendered = line([row_id, *cells])
        if size + len(rendered) + 1 > limit:
            break
        lines.append(rendered)
        size += len(rendered) + 1
        end = stop - offset
        kept.append({
            "row_id": row_id, "headers": headers, "cells": cells,
            "block_id": block.id, "revision_id": block.revision_id, "row_index": index,
        })
    return ("\n".join(lines), kept, end) if kept else ("", [], 0)


def read_snapshot(blocks: Iterable[ContentBlock], limit: int = SECTION_CHARS) -> ReadResult:
    pieces: list[str] = []
    spans: list[dict[str, object]] = []
    table_rows: list[dict[str, Any]] = []
    size = 0
    locator = ""
    for block in blocks:
        if not pieces:
            locator = block.locator
        remaining = limit - size - (2 if pieces else 0)
        if remaining <= 0:
            break
        piece = block.content[:remaining]
        source_end = len(piece)
        if block.kind == "table":
            rendered, rows, end = _table_read(block, remaining)
            if rows:
                piece, source_end = rendered, end
                table_rows.extend(rows)
        pieces.append(piece)
        size += len(piece) + (2 if len(pieces) > 1 else 0)
        span: dict[str, object] = {
            "blockId": block.id,
            "revisionId": block.revision_id,
            "start": 0,
            "end": source_end,
            "anchor": json.loads(block.anchor_json),
        }
        if block.kind == "table":
            span["kind"] = block.kind
        if block.ordinal is not None:
            span["ordinal"] = block.ordinal
        if source_end != len(piece):
            span["renderedLength"] = len(piece)
        spans.append(span)
    return ReadResult("\n\n".join(pieces), spans, locator, table_rows)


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
) -> OutlineResult:
    """List the sections and visuals visible in this passage's pinned reading."""

    citation, anchor = _passage_anchor(session, item, source_ids=source_ids, block_ids=block_ids)
    blocks = session.scalars(readable_blocks(anchor.revision_id, block_ids))
    included: list[str] = []

    def outline(text: str) -> OutlineResult:
        return OutlineResult(text, citation.source_id, anchor.revision_id, tuple(included))

    heading_id = None

    def section_key(block: ContentBlock) -> tuple[str | None, str]:
        nonlocal heading_id
        if block.kind == "heading":
            heading_id = block.id
        return heading_id, block.heading_path_json

    lines: list[str] = []
    size = 0
    for (_, path), section in groupby(blocks, key=section_key):
        visible = []
        heading = " / ".join(json.loads(path or "[]"))
        pages: set[int] = set()
        captions: list[str] = []
        for count, block in enumerate(section, start=1):
            visible.append(block.id)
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
        for index, line in enumerate((f"{summary} {label}", *captions)):
            if size + len(line) + 2 > OUTLINE_CHARS:
                if lines:
                    return outline("\n".join([*lines, "…"]))
                included.extend(visible)
                return outline(line[:OUTLINE_CHARS - 1] + "…")
            if index == 0:
                included.extend(visible)
            lines.append(line)
            size += len(line) + 1
    if not lines:
        raise ToolFailure("This source has no readable contents in the current selection.")
    return outline("\n".join(lines))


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


def read_figure(
    session: Session,
    figure_id_or_ref: str | Mapping[str, Any] | Evidence,
    allowed_source_ids: Collection[str],
    pinned_revisions: Mapping[str, str | tuple[str | None, str | None]],
    *,
    assets_dir: Path | None = None,
) -> ResolvedFigure:
    """Resolve an element handle inside the caller's pinned, still-live readings."""
    ref = figure_id_or_ref
    if isinstance(ref, Evidence):
        references = getattr(ref.citation, "figures", ()) or ()
        if len(references) != 1:
            raise ToolFailure("Choose one figure from the cited passage.")
        ref = references[0]
    if hasattr(ref, "model_dump"):
        ref = ref.model_dump(by_alias=True)
    element_id = ref.get("elementId") if isinstance(ref, Mapping) else ref
    if not isinstance(element_id, str) or not element_id or not allowed_source_ids:
        raise ToolFailure("Choose a figure in the selected sources.")
    row = session.execute(
        select(DocumentElement, Source.id, Source.content_hash)
        .join(SourceRevision, SourceRevision.id == DocumentElement.revision_id)
        .join(Source, Source.id == SourceRevision.source_id)
        .where(
            DocumentElement.id == element_id, DocumentElement.kind == "figure",
            Source.id.in_(allowed_source_ids), Source.trashed_at.is_(None),
        )
    ).one_or_none()
    if row is None:
        raise ToolFailure("That figure is outside the current source selection.")
    figure, source_id, digest = row
    pin = pinned_revisions.get(source_id)
    if pin != figure.revision_id and pin != (figure.revision_id, digest):
        raise ToolFailure("That figure is outside the pinned revision.")
    payload = json.loads(figure.payload_json or "{}")
    if isinstance(ref, Mapping) and (
        ref.get("revisionId", figure.revision_id) != figure.revision_id
        or ref.get("assetId", payload.get("imageAssetId")) != payload.get("imageAssetId")
    ):
        raise ToolFailure("The figure reference no longer matches this passage.")

    captions = dict.fromkeys(
        value.strip() for value in (
            payload.get("caption"), figure.content, payload.get("ocrText"),
            payload.get("extractedText"),
        ) if isinstance(value, str) and value.strip()
    )
    text = "\n".join(captions)[:CONTEXT_CHARS]
    elements = [figure.id]
    if len(text) < CONTEXT_CHARS:
        annotations = session.execute(
            select(DocumentElement.id, DocumentElement.content).where(
                DocumentElement.revision_id == figure.revision_id,
                DocumentElement.parent_id == figure.id,
                DocumentElement.kind.in_(("figure_text", "figure_panel", "caption")),
            ).order_by(DocumentElement.ordinal)
        )
        for annotation_id, label in annotations:
            if label.strip() and label.strip() not in captions:
                elements.append(annotation_id)
                text = (text + "\n" + label.strip()).strip()[:CONTEXT_CHARS]
                if len(text) == CONTEXT_CHARS:
                    break

    asset = session.scalar(
        select(Asset).join(ElementAsset, ElementAsset.asset_id == Asset.id).where(
            ElementAsset.element_id == figure.id, Asset.id == payload.get("imageAssetId"),
        )
    )
    image = None
    if asset and asset.media_type in VISION_TYPES and 0 < asset.size_bytes <= MAX_VISION_BYTES:
        relative = Path(asset.relative_path)
        if not relative.anchor and ".." not in relative.parts:
            root = assets_dir or session.info.get("assets_dir") or get_settings().assets_dir
            try:
                data = verified_bytes(
                    Path(root) / relative, expected=asset.content_hash,
                    limit=MAX_VISION_BYTES, managed_asset=asset,
                )
            except (OSError, ValueError):
                # An absent crop need not discard the original figure text.
                pass
            else:
                image = Image(asset.media_type, data)
    blocks = session.scalars(
        select(BlockElementMap.block_id)
        .join(ContentBlock, ContentBlock.id == BlockElementMap.block_id)
        .where(
            BlockElementMap.element_id.in_(elements),
            ContentBlock.revision_id == figure.revision_id,
        )
        .order_by(ContentBlock.ordinal)
    )
    return ResolvedFigure(
        image, text, figure.locator, source_id, figure.revision_id, tuple(blocks.unique()),
    )


def nearby_figures(
    session: Session, citation: ConversationCitationOut, *,
    allowed_block_ids: Collection[str] | None = None,
) -> list[dict]:
    if not citation.block_id or not citation.source_revision_id:
        return []
    if allowed_block_ids is not None and citation.block_id not in allowed_block_ids:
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
    query = (
        select(DocumentElement, BlockElementMap.block_id)
        .outerjoin(BlockElementMap, BlockElementMap.element_id == DocumentElement.id)
        .where(
            DocumentElement.revision_id == block.revision_id,
            DocumentElement.kind == "figure",
            DocumentElement.ordinal.between(ordinal - FIGURE_DISTANCE, ordinal + FIGURE_DISTANCE),
        )
        .order_by(DocumentElement.ordinal, DocumentElement.id, BlockElementMap.block_id)
    )
    if allowed_block_ids is not None:
        query = query.where(BlockElementMap.block_id.in_(allowed_block_ids))

    # One figure can cover several blocks. Count only distinct, eligible, same-page images.
    figures = []
    page = citation.anchor.get("page")
    for figure, mappings in groupby(session.execute(query), key=lambda row: row[0]):
        found = figure_reference(session, figure)
        if found and (not found["page"] or not page or found["page"] == page):
            found["blockIds"] = [key for _, key in mappings if key]
            figures.append(found)
            if len(figures) == 4:
                break
    return figures
