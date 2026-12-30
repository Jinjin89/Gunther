"""Verified copies only. No tool receives a live library or picker path."""

from __future__ import annotations

import csv
import hashlib
import io
import json
import os
import stat
from collections.abc import Mapping, Sequence
from contextlib import contextmanager
from pathlib import Path

from sqlalchemy import select

from gunther.models import (
    Asset,
    BlockElementMap,
    ContentBlock,
    DocumentElement,
    KnowledgeBaseRecord,
    KnowledgeBaseSource,
    Source,
    SourceIndexHead,
    SourceRevision,
)
from gunther.service_records import HOME_SCOPE

# Cap both bytes and directory entries. A tree of empty files still costs work.
SNAPSHOT_BYTES = 16 * 1024 * 1024
MAX_ENTRIES = 2048
MAX_ORIGINAL = 128 * 1024 * 1024


def safe_name(name: str) -> str:
    if (
        not name
        or name in (".", "..")
        or name != name.strip(" .")
        or any(c in name for c in "/\\:")
        or any(ord(c) < 32 for c in name)
        or len(name.encode()) > 240
        or Path(name).is_reserved()
    ):
        raise ValueError("Expected a single safe file name")
    return name


def is_link(info: os.stat_result) -> bool:
    return stat.S_ISLNK(info.st_mode) or bool(
        getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
    )


def check_components(path: Path) -> Path:
    value = path.expanduser().absolute()
    if ".." in value.parts:
        raise ValueError("Parent traversal is not allowed")
    for part in [*reversed(value.parents), value]:
        if is_link(part.lstat()):
            raise ValueError("Symbolic links and reparse points are not allowed")
    return value


@contextmanager
def directory(path: Path):
    """Pin parent directories on systems with descriptor-relative file operations."""
    path = check_components(path)
    if not path.is_dir():
        raise ValueError("Expected a directory")
    if os.open not in os.supports_dir_fd:
        yield None
        return
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    fd = os.open(path.anchor, flags)
    try:
        for part in path.parts[1:]:
            child = os.open(part, flags, dir_fd=fd)
            os.close(fd)
            fd = child
        yield fd
    finally:
        os.close(fd)


def verified_bytes(
    path: Path,
    *,
    limit: int = SNAPSHOT_BYTES,
    expected: str | None = None,
    device: int | None = None,
    managed_asset: Asset | None = None,
) -> bytes:
    """Check and read the same nonblocking, no-follow regular-file handle."""
    path = Path(path)
    # The Library mirror may hard-link an immutable managed original. Only
    # that path supplies both the stored byte count and the asset digest.
    if managed_asset is not None:
        expected = managed_asset.content_hash
    before = path.lstat()
    if (
        is_link(before)
        or not stat.S_ISREG(before.st_mode)
        or (managed_asset is None and before.st_nlink != 1)
    ):
        raise ValueError("Only regular files with a single link can be copied")
    with directory(path.parent) as parent:
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
        flags |= getattr(os, "O_BINARY", 0)
        fd = os.open(path if parent is None else path.name, flags, dir_fd=parent)
        with os.fdopen(fd, "rb") as handle:
            actual = os.fstat(fd)
            if (
                not os.path.samestat(before, actual)
                or not stat.S_ISREG(actual.st_mode)
                or (managed_asset is None and actual.st_nlink != 1)
                or (device is not None and actual.st_dev != device)
            ):
                raise ValueError("File identity changed or crosses a mount")
            if actual.st_size > limit:
                raise ValueError("File exceeds the remaining byte limit")
            if managed_asset is not None and actual.st_size != managed_asset.size_bytes:
                raise ValueError("Managed original size changed")
            data = handle.read(limit + 1)
            after = os.fstat(fd)
            if (
                len(data) != actual.st_size or after.st_size != actual.st_size
                or actual.st_mtime_ns != after.st_mtime_ns
                or (managed_asset is None and after.st_nlink != 1)
            ):
                raise ValueError("File changed during capture")
            if expected is not None and hashlib.sha256(data).hexdigest() != expected:
                raise ValueError("File digest no longer matches the reviewed copy")
    return data


def put(path: Path, data: bytes) -> str:
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    check_components(path.parent)
    with path.open("xb") as handle:
        handle.write(data)
    path.chmod(0o400)
    return hashlib.sha256(data).hexdigest()


def put_json(path: Path, data) -> str:
    return put(path, json.dumps(data, ensure_ascii=False, allow_nan=False).encode())


def _table_csv(table: dict) -> bytes:
    rows = {}
    for i, cell in enumerate(table.get("table_cells", [])):
        r = cell.get("start_row_offset_idx", i)
        c = cell.get("start_col_offset_idx", 0)
        if not all(type(v) is int and v >= 0 for v in (r, c)):
            raise ValueError("Invalid table coordinates")
        rows.setdefault(r, {})[c] = cell.get("text", "")
    width = max((max(row) + 1 for row in rows.values()), default=0)
    height = max(rows, default=-1) + 1
    if width * height > SNAPSHOT_BYTES:
        raise ValueError("Sparse table would exceed the snapshot limit")
    stream = io.StringIO(newline="")
    writer = csv.writer(stream)
    for r in range(height):
        row = rows.get(r, {})
        writer.writerow([row.get(c, "") for c in range(width)])
        if stream.tell() > SNAPSHOT_BYTES:
            raise ValueError("Table exceeds the snapshot limit")
    return stream.getvalue().encode()


def _tables(session, revision_id, blocks):
    elements = session.scalars(
        select(DocumentElement)
        .where(
            DocumentElement.revision_id == revision_id,
            DocumentElement.kind == "table",
        )
        .order_by(DocumentElement.ordinal)
    ).all()
    for element in elements or blocks:
        payload = json.loads(element.payload_json)
        grid = payload.get("table")
        if not isinstance(grid, dict) or "table_cells" not in grid:
            continue
        block_ids = [element.id]
        if elements:
            block_ids = list(
                session.scalars(
                    select(BlockElementMap.block_id)
                    .where(
                        BlockElementMap.element_id == element.id,
                    )
                    .order_by(BlockElementMap.block_id)
                )
            )
        yield {
            "caption": payload.get("caption"),
            "units": payload.get("units", grid.get("units")),
            "block_ids": block_ids,
            "locator": element.locator,
            "table": grid,
        }


def _live_inputs(session, ids, owner, libraries):
    """Match Ask's library, mentioned-library or unfiled Home scope."""
    memberships = select(KnowledgeBaseSource.source_id).where(
        KnowledgeBaseSource.source_id.in_(ids)
    )
    live = memberships.join(
        KnowledgeBaseRecord, KnowledgeBaseRecord.id == KnowledgeBaseSource.knowledge_base_id
    ).where(KnowledgeBaseRecord.trashed_at.is_(None))
    if owner and owner != HOME_SCOPE:
        live = live.where(KnowledgeBaseRecord.id == owner)
    if libraries:
        live = live.where(KnowledgeBaseRecord.id.in_(libraries))
    eligible = set(session.scalars(live))
    if owner in (HOME_SCOPE, None) and not libraries:
        eligible.update(set(ids).difference(session.scalars(memberships)))
    if set(ids) != eligible:
        raise ValueError("Selected source is outside this library or no longer in scope")


def stage_library_inputs(
    session,
    *,
    source_ids,
    knowledge_base_id,
    work_root,
    asset_service,
    include_originals=False,
    pinned_revisions: Mapping[str, tuple[str | None, str | None]] | None = None,
    allowed_knowledge_base_ids: Sequence[str] | None = None,
) -> list[dict]:
    root = Path(work_root) / "inputs"
    rows = []
    ids = list(dict.fromkeys(source_ids))
    if ids:
        _live_inputs(session, ids, knowledge_base_id, allowed_knowledge_base_ids)
    for source_id in ids:
        safe_name(source_id)
        source = session.get(Source, source_id, populate_existing=True)
        if not source or source.trashed_at:
            raise ValueError("Selected source is unavailable")
        head = session.get(SourceIndexHead, source_id, populate_existing=True)
        if pinned_revisions is not None and pinned_revisions.get(source_id) != (
            head.revision_id if head else None, source.content_hash,
        ):
            raise ValueError("Selected source revision or content changed before staging")
        revision = session.get(SourceRevision, head.revision_id) if head else None
        if not revision or revision.source_id != source.id:
            raise ValueError(f"Source {source_id} has no current reading")
        blocks = session.scalars(
            select(ContentBlock)
            .where(
                ContentBlock.revision_id == revision.id,
            )
            .order_by(ContentBlock.ordinal)
        ).all()
        warnings = [revision.warning] if revision.warning else []
        manifest = json.loads(revision.manifest_json)
        warnings.extend(manifest.get("warnings") or [])
        if isinstance(manifest.get("extraction"), dict):
            warnings.extend(manifest["extraction"].get("warnings") or [])
        for block in blocks:
            warnings.extend(json.loads(block.payload_json).get("extractionWarnings") or [])
        passage = f"passages/{source_id}.md"
        files = {passage: put(root / passage, "\n\n".join(b.content for b in blocks).encode())}
        tables = []
        for n, table in enumerate(_tables(session, revision.id, blocks), 1):
            name = f"tables/{source_id}_T{n}.csv"
            files[name] = put(root / name, _table_csv(table["table"]))
            tables.append({"path": name, **table})
        if tables:
            name = f"tables/{source_id}_tables.json"
            files[name] = put_json(root / name, tables)
        row = {
            "source_id": source.id,
            "title": source.title,
            "kind": source.kind,
            "revision_id": revision.id,
            "content_hash": source.content_hash,
            "extraction_warnings": warnings,
            "passage": passage,
            "files": files,
            "tables": [{k: v for k, v in t.items() if k != "table"} for t in tables],
        }
        if source.asset_id and include_originals:
            asset = session.get(Asset, source.asset_id)
            if not asset:
                raise ValueError("Missing original asset")
            relative = Path(asset.relative_path)
            if relative.anchor or ".." in relative.parts:
                raise ValueError("Invalid managed original")
            original = Path(asset_service.assets_dir).absolute() / relative
            data = verified_bytes(original, limit=MAX_ORIGINAL, managed_asset=asset)
            name = safe_name(f"{source_id}_{asset.original_name}")
            row["original"] = f"originals/{name}"
            files[row["original"]] = put(root / row["original"], data)
        rows.append(row)
    put_json(root / "index.json", rows)
    return rows


def tree_files(root: Path):
    root = check_components(root)
    device = root.stat().st_dev
    stack = [root]
    left = MAX_ENTRIES
    while stack:
        path = stack.pop()
        with directory(path) as fd, os.scandir(fd if fd is not None else path) as entries:
            for entry in entries:
                left -= 1
                if left < 0:
                    raise ValueError("Too many entries in snapshot")
                info = entry.stat(follow_symlinks=False)
                # Windows directory entries omit the device and link count.
                if fd is None and not is_link(info):
                    info = os.stat(entry.path, follow_symlinks=False)
                if info.st_dev != device or is_link(info) or entry.name.casefold() == ".gunther":
                    raise ValueError("Cannot snapshot links, protected folders or mount points")
                child = path / safe_name(entry.name)
                if stat.S_ISDIR(info.st_mode):
                    stack.append(child)
                elif stat.S_ISREG(info.st_mode) and info.st_nlink == 1:
                    yield child.relative_to(root)
                else:
                    raise ValueError("Only single-link regular files can be staged")


def stage_folder_inputs(
    folder_root,
    target_dir,
    *,
    max_bytes=SNAPSHOT_BYTES,
    forbidden_roots=(),
) -> list[dict]:
    from gunther.tools.folders_tool import validate_authorized_folder

    folder = validate_authorized_folder(folder_root, forbidden_roots=forbidden_roots)
    target = Path(target_dir).absolute()
    if folder in target.parents or folder == target or target in folder.parents:
        raise ValueError("Snapshot and folder must be separate")
    device = folder.stat().st_dev
    rows = []
    for name in sorted(tree_files(folder)):
        data = verified_bytes(folder / name, limit=max_bytes, device=device)
        max_bytes -= len(data)
        rows.append(
            {
                "name": name.as_posix(),
                "sha256": put(target / name, data),
                "size": len(data),
            }
        )
    return rows


def copy_inputs(source: Path, target: Path, *, expected: dict | None = None) -> dict[str, str]:
    """Freeze a run's selected inputs or re-create exactly a previous snapshot."""
    names = sorted(tree_files(source)) if source.is_dir() else []
    if expected is not None and set(expected) != {name.as_posix() for name in names}:
        raise ValueError("The set of pinned input files has changed")
    hashes = {}
    target.mkdir(mode=0o700, parents=True, exist_ok=False)
    for name in names:
        pin = expected[name.as_posix()] if expected is not None else None
        data = verified_bytes(source / name, expected=pin, limit=MAX_ORIGINAL)
        hashes[name.as_posix()] = put(target / name, data)
    return hashes
