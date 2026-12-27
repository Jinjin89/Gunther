"""Actions records and publication. The caller owns the transaction."""

from __future__ import annotations

import hashlib
import json
import os
from collections.abc import Mapping, Sequence
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Any, Literal

from sqlalchemy import event, select, update
from sqlalchemy.orm import Session, sessionmaker

from gunther.models import (
    ApprovedPackageLock,
    Asset,
    AuthorizedFolder,
    KnowledgeBaseSource,
    McpServerConfig,
    RegisteredCommand,
    Source,
    SourceIndexHead,
    ToolApproval,
    ToolRun,
    TopicNode,
    TopicSourceLink,
    utc_now,
)
from gunther.service_records import HOME_SCOPE, _id
from gunther.storage_budget import StorageBudget
from gunther.tools.staging import SNAPSHOT_BYTES, verified_bytes
from gunther.topics import TopicService


def _json(value: Any) -> str:
    return json.dumps(
        value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False,
    )


def canonical_digest(payload: Any) -> str:
    return hashlib.sha256(_json(payload).encode()).hexdigest()


def parse_source_origin(source: Source) -> dict[str, Any] | None:
    if not source.origin_json:
        return None
    try:
        origin = json.loads(source.origin_json)
    except ValueError:
        return None
    return origin if isinstance(origin, dict) else None


def is_derived_source(source: Source) -> bool:
    return (parse_source_origin(source) or {}).get("kind") == "tool_run"


def _upstream_pins(
    origin: dict[str, Any] | None,
) -> list[tuple[str, str | None, str | None]] | None:
    """An empty list has no dependencies. A malformed list cannot be verified."""
    if not origin or origin.get("kind") != "tool_run":
        return []
    inputs = origin.get("inputs", [])
    if not isinstance(inputs, list):
        return None
    pins = []
    for item in inputs:
        if not isinstance(item, dict):
            return None
        source_id = item.get("sourceId", item.get("source_id"))
        if source_id is None:  # Folder and web inputs have no Library revision.
            continue
        if not isinstance(source_id, str) or not source_id:
            return None
        pins.append((
            source_id,
            item.get("revisionId", item.get("revision_id")),
            item.get("contentHash", item.get("content_hash")),
        ))
    return pins


def compute_upstream_staleness(
    session: Session, origins: Mapping[str, dict[str, Any] | None],
) -> dict[str, bool]:
    pins = {sid: _upstream_pins(origin) for sid, origin in origins.items()}
    ids = {pin[0] for group in pins.values() if group for pin in group}
    live = {}
    if ids:
        live = {
            sid: (revision, digest)
            for sid, revision, digest in session.execute(
                select(Source.id, SourceIndexHead.revision_id, Source.content_hash)
                .outerjoin(SourceIndexHead, Source.id == SourceIndexHead.source_id)
                .where(Source.id.in_(ids), Source.trashed_at.is_(None))
            )
        }
    return {
        source_id: group is None or any(
            sid not in live
            or (revision is not None and revision != live[sid][0])
            or (digest is not None and digest != live[sid][1])
            for sid, revision, digest in group
        )
        for source_id, group in pins.items()
    }


def compute_upstream_stale(session: Session, source: Source) -> bool:
    return compute_upstream_staleness(session, {source.id: parse_source_origin(source)})[source.id]


def _placements(
    session: Session, source_ids: Sequence[str],
) -> dict[str, dict[str, tuple[KnowledgeBaseSource, TopicSourceLink | None]]]:
    """Each library has one membership and at most one section per source."""
    result = {}
    for member, link in session.execute(
        select(KnowledgeBaseSource, TopicSourceLink)
        .outerjoin(
            TopicSourceLink,
            (TopicSourceLink.source_id == KnowledgeBaseSource.source_id)
            & (TopicSourceLink.knowledge_base_id == KnowledgeBaseSource.knowledge_base_id),
        )
        .where(KnowledgeBaseSource.source_id.in_(source_ids))
    ):
        result.setdefault(member.source_id, {})[member.knowledge_base_id] = (member, link)
    return result


def _placement_ids(
    member: KnowledgeBaseSource, link: TopicSourceLink | None,
) -> dict[str, str | None]:
    return {
        "membershipId": member.id,
        "sectionId": link.topic_id if link else None,
        "linkId": link.id if link else None,
    }


def _insert[T](session: Session, row: T) -> T:
    session.add(row)
    session.flush()
    return row


def _delete(session: Session, model: type, row_id: str) -> bool:
    row = session.get(model, row_id)
    if row is None:
        return False
    session.delete(row)
    session.flush()
    return True


def _stored_fields(model: type, fields: dict[str, Any]) -> dict[str, Any]:
    """Accept decoded values or the explicitly encoded ORM column names."""
    values = {}
    columns = model.__table__.columns
    for name, value in fields.items():
        key = name if name in columns else f"{name}_json"
        if key not in columns or key in values:
            raise ValueError(f"Invalid or duplicate {model.__name__} field {name}")
        if key.endswith("_json"):
            if name == key and isinstance(value, str):
                value = json.loads(value)
            value = _json(value)
        values[key] = value
    return values


def _run_fields(fields: dict[str, Any]) -> dict[str, Any]:
    values = _stored_fields(ToolRun, fields)
    if values.get("status") in {"completed", "failed", "stopped", "uncertain"}:
        values.setdefault("finished_at", utc_now())
    return values


class ActionsStore:
    def create_run(self, session: Session, **fields) -> ToolRun:
        values = _run_fields(fields)
        values.setdefault("id", _id("run"))
        return _insert(session, ToolRun(**values))

    def update_run(self, session: Session, run_id: str, **fields) -> ToolRun:
        row = self.get_run(session, run_id)
        if row is None:
            raise LookupError("Tool run not found")
        if "id" in fields:
            raise ValueError("Cannot change the identity of a tool run")
        for key, value in _run_fields(fields).items():
            setattr(row, key, value)
        session.flush()
        return row

    def get_run(self, session: Session, run_id: str) -> ToolRun | None:
        return session.get(ToolRun, run_id)

    def list_session_runs(self, session: Session, session_id: str) -> list[ToolRun]:
        return list(session.scalars(
            select(ToolRun).where(ToolRun.session_id == session_id)
            .order_by(ToolRun.created_at, ToolRun.id)
        ))

    def create_approval(
        self, session: Session, *, session_id: str | None, knowledge_base_id: str | None,
        run_id: str | None, kind: str, title: str, summary: str, payload: dict[str, Any],
        batch_id: str | None = None,
    ) -> ToolApproval:
        return _insert(session, ToolApproval(
            id=_id("apv"), session_id=session_id, knowledge_base_id=knowledge_base_id,
            run_id=run_id, kind=kind, title=title, summary=summary, payload_json=_json(payload),
            payload_digest=canonical_digest(payload), batch_id=batch_id,
        ))

    def get_approval(self, session: Session, approval_id: str) -> ToolApproval | None:
        return session.get(ToolApproval, approval_id)

    def list_pending_approvals(
        self, session: Session, *, session_id: str | None = None,
    ) -> list[ToolApproval]:
        query = select(ToolApproval).where(ToolApproval.status == "pending")
        if session_id is not None:
            query = query.where(ToolApproval.session_id == session_id)
        return list(session.scalars(query.order_by(ToolApproval.created_at, ToolApproval.id)))

    def consume_approval(
        self, session: Session, approval_id: str, *, expected_digest: str,
        decision: Literal["approved", "rejected"],
    ) -> ToolApproval:
        if decision not in {"approved", "rejected"}:
            raise ValueError("Invalid approval decision")
        payload = session.scalar(
            select(ToolApproval.payload_json).where(ToolApproval.id == approval_id)
        )
        if payload is None:
            raise LookupError("Approval not found")
        if canonical_digest(json.loads(payload)) != expected_digest:
            raise ValueError("Approval payload digest mismatch")
        # Compare the actual bytes again inside the conditional write. A stale
        # identity map or another request racing this decision cannot replay it.
        row = session.scalar(
            update(ToolApproval).where(
                ToolApproval.id == approval_id, ToolApproval.status == "pending",
                ToolApproval.payload_digest == expected_digest,
                ToolApproval.payload_json == payload,
            ).values(status=decision, resolved_at=utc_now()).returning(ToolApproval)
            .execution_options(populate_existing=True, synchronize_session=False)
        )
        if row is None:
            raise ValueError("Approval changed or is no longer pending")
        return row

    def get_approved_lock(
        self, session: Session, lock_hash: str,
    ) -> ApprovedPackageLock | None:
        return session.scalar(
            select(ApprovedPackageLock).where(ApprovedPackageLock.lock_hash == lock_hash)
        )

    def list_approved_locks(self, session: Session) -> list[ApprovedPackageLock]:
        return list(session.scalars(
            select(ApprovedPackageLock).order_by(ApprovedPackageLock.approved_at.desc())
        ))

    def record_approved_lock(
        self, session: Session, *, target_platform: str, python_version: str,
        packages: Sequence[str], lock_text: str, lock_hash: str,
        wheel_hashes: Mapping[str, str], source_kind: str = "user",
    ) -> ApprovedPackageLock:
        values = dict(
            target_platform=target_platform, python_version=python_version,
            packages_json=_json(list(packages)), lock_text=lock_text,
            wheel_hashes_json=_json(dict(wheel_hashes)), source_kind=source_kind,
        )
        existing = self.get_approved_lock(session, lock_hash)
        if existing:
            if any(getattr(existing, key) != value for key, value in values.items()):
                raise ValueError("An approved lock with this hash has different contents")
            return existing
        return _insert(session, ApprovedPackageLock(id=_id("lock"), lock_hash=lock_hash, **values))

    def list_folders(self, session: Session) -> list[AuthorizedFolder]:
        return list(session.scalars(select(AuthorizedFolder).order_by(AuthorizedFolder.alias)))

    def add_folder(
        self, session: Session, *, alias: str, root_path: str, read_only: bool = True,
    ) -> AuthorizedFolder:
        return _insert(session, AuthorizedFolder(
            id=_id("fld"), alias=alias, root_path=root_path, read_only=read_only,
        ))

    def delete_folder(self, session: Session, folder_id: str) -> bool:
        return _delete(session, AuthorizedFolder, folder_id)

    def list_commands(self, session: Session) -> list[RegisteredCommand]:
        return list(session.scalars(select(RegisteredCommand).order_by(RegisteredCommand.name)))

    def add_command(
        self, session: Session, *, name: str, description: str, executable_path: str,
        executable_sha256: str, argv_template: list[dict[str, Any]],
        allow_write_export: bool = False,
    ) -> RegisteredCommand:
        return _insert(session, RegisteredCommand(
            id=_id("cmd"), name=name, description=description, executable_path=executable_path,
            executable_sha256=executable_sha256, argv_template_json=_json(argv_template),
            allow_write_export=allow_write_export,
        ))

    def delete_command(self, session: Session, command_id: str) -> bool:
        return _delete(session, RegisteredCommand, command_id)

    def list_mcp_servers(self, session: Session) -> list[McpServerConfig]:
        return list(session.scalars(select(McpServerConfig).order_by(McpServerConfig.name)))

    def upsert_mcp_server(self, session: Session, **fields) -> McpServerConfig:
        values = _stored_fields(McpServerConfig, fields)
        server_id = values.pop("id", None)
        if server_id:
            row = session.get(McpServerConfig, server_id)
        else:
            row = session.scalar(
                select(McpServerConfig).where(McpServerConfig.name == values.get("name"))
            )
        if row is None:
            return _insert(session, McpServerConfig(id=server_id or _id("mcp"), **values))
        for key, value in values.items():
            setattr(row, key, value)
        session.flush()
        return row

    def delete_mcp_server(self, session: Session, server_id: str) -> bool:
        return _delete(session, McpServerConfig, server_id)

    def save_derived_source(
        self, session: Session, *, knowledge_base_id: str | None, title: str, file_path: Path,
        media_type: str, content_md: str, origin: dict[str, Any], section_id: str | None = None,
        asset_service: Any = None, batch_id: str | None = None,
    ) -> Source:
        from gunther.service import KnowledgeService

        service = getattr(asset_service, "knowledge_service", None)
        if service is None:
            service = KnowledgeService(sessionmaker(session.get_bind()))
        if knowledge_base_id == HOME_SCOPE:
            knowledge_base_id = None
        if knowledge_base_id is not None and not service._live_knowledge_base(
            session, knowledge_base_id,
        ):
            raise LookupError("Library not found")
        section = None
        if section_id is not None:
            section = session.get(TopicNode, section_id)
            if not section or section.knowledge_base_id != knowledge_base_id:
                raise LookupError("Section not found in this library")

        lineage = {
            "inputs": [], "codeHash": None, "lockHash": None, **origin, "kind": "tool_run",
            "batchId": batch_id if batch_id is not None else origin.get("batchId"),
        }
        lineage.pop("batchState", None)
        if not lineage.get("runId") or not isinstance(lineage["inputs"], list):
            raise ValueError("A derived source needs a run ID and a list of inputs")
        if batch_id and origin.get("batchId") not in (None, batch_id):
            raise ValueError("Derived source batch changed")
        asset = _store_asset(
            session, file_path, media_type, asset_service, expected_hash=lineage.get("sha256"),
        )
        lineage.setdefault("name", file_path.name)
        lineage["sha256"] = asset.content_hash
        # Two computations may produce the same bytes. Only the immutable asset
        # is shared, so an original paper never acquires another source's lineage.
        content = content_md if content_md.strip() else title
        identity = canonical_digest({"origin": lineage, "content": content})
        source = _insert(session, Source(
            id=_id("src"), title=title, kind="file", content=content, content_hash=identity,
            origin_json=_json(lineage), asset_id=asset.id,
        ))
        service.index.add_source(session, source)
        if knowledge_base_id is not None:
            service._ensure_source_memberships(session, knowledge_base_id, [source.id])
            session.flush()
            if section is not None:
                TopicService._file(session, knowledge_base_id, section, [source.id])
        session.flush()
        if lineage["batchId"]:
            # Save the committed identities separately from the data used to hash the content.
            placement = None
            if knowledge_base_id is not None:
                libraries = _placements(session, [source.id])[source.id]
                placement = _placement_ids(*libraries[knowledge_base_id])
            lineage["batchState"] = {
                "contentHash": source.content_hash,
                "revisionId": session.get(SourceIndexHead, source.id).revision_id,
                "knowledgeBaseId": knowledge_base_id,
                "placement": placement,
            }
            source.origin_json = _json(lineage)
            session.flush()
        return source

    def undo_batch(self, session: Session, batch_id: str) -> dict[str, Any]:
        from gunther.trash import TrashService

        if not batch_id:
            raise ValueError("Batch ID required")
        created = session.execute(
            select(Source, SourceIndexHead.revision_id)
            .join(SourceIndexHead, Source.id == SourceIndexHead.source_id)
            .where(
                Source.trashed_at.is_(None),
                Source.origin_field("kind") == "tool_run",
                Source.origin_field("batchId") == batch_id,
            )
        ).all()
        placements = _placements(session, [source.id for source, _ in created])
        trash_batch, now = _id("trash"), utc_now()
        trashed = removed = 0
        renumber = set()
        for source, revision in created:
            state = (parse_source_origin(source) or {}).get("batchState")
            if (
                not isinstance(state, dict)
                or state.get("contentHash") != source.content_hash
                or state.get("revisionId") != revision
                or "knowledgeBaseId" not in state
            ):
                # A refresh or an older save with no baseline cannot be safely undone.
                continue
            libraries = placements.get(source.id, {})
            base = state["knowledgeBaseId"]
            if base is None:
                if libraries:
                    continue
            else:
                if not isinstance(base, str) or base not in libraries:
                    continue
                member, link = libraries[base]
                if state.get("placement") != _placement_ids(member, link):
                    continue
                if len(libraries) > 1:
                    # Another library owns this source now. Remove only the original filing.
                    if link:
                        renumber.add((base, link.topic_id))
                        session.delete(link)
                    session.delete(member)
                    removed += 1
                    continue
            # Keep unchanged memberships and section positions for a normal Trash restore.
            TrashService._mark(source, trash_batch, now)
            TrashService._record(session, "source", source.id, "trashed")
            trashed += 1
        session.flush()
        for base, section_id in sorted(renumber):
            TopicService._renumber(session, base, section_id)
        return {"undoneSources": trashed, "undonePlacements": removed}


def _track_file(session: Session, path: Path) -> None:
    """Discard only new blobs owned by an abandoned transaction or savepoint."""
    if "actions_files" not in session.info:
        session.info["actions_files"] = {}

        @event.listens_for(session, "after_commit")
        def release(committed: Session) -> None:
            files = committed.info["actions_files"]
            owner = committed.get_nested_transaction() or committed.get_transaction()
            published = files.pop(owner, [])
            if owner and owner.nested:
                files.setdefault(owner.parent, []).extend(published)

        @event.listens_for(session, "after_transaction_end")
        def discard(ended: Session, transaction) -> None:
            for blob, original in ended.info["actions_files"].pop(transaction, []):
                if blob.exists() and os.path.samestat(original, blob.lstat()):
                    blob.unlink()

    owner = session.get_nested_transaction() or session.get_transaction()
    session.info["actions_files"].setdefault(owner, []).append((path, path.stat()))


def _store_asset(
    session: Session, source: Path, media_type: str, service: Any, *,
    expected_hash: str | None = None,
) -> Asset:
    """Stage a private copy before publishing under the managed content hash."""
    from gunther import asset_service

    # A staged web PDF has already passed the PDF reader's larger input limit.
    limit = asset_service.MAX_PDF_INPUT_BYTES if media_type == "application/pdf" else SNAPSHOT_BYTES
    data = verified_bytes(source, limit=limit)
    if not data:
        raise ValueError("The deliverable is empty")
    sha = hashlib.sha256(data).hexdigest()
    if expected_hash is not None and sha != expected_hash:
        raise ValueError("The deliverable no longer matches the approved file")
    if service is not None:
        root = Path(service.assets_dir)
    else:
        database = session.get_bind().engine.url.database
        if not database or database == ":memory:":
            raise ValueError("A managed asset directory is required for an in-memory library")
        root = Path(database).parent / "assets"
    budget = getattr(service, "storage_budget", None) or StorageBudget((root,))
    asset = session.scalar(select(Asset).where(Asset.content_hash == sha))
    if asset:
        path = budget.assert_safe_path(root / asset.relative_path)
        if not path.is_relative_to(root.absolute()):
            raise ValueError("Invalid managed asset path")
        with path.open("rb") as existing:
            if hashlib.file_digest(existing, "sha256").hexdigest() != sha:
                raise ValueError("Stored asset failed its integrity check")
        return asset

    name = asset_service._safe_name(source.name)
    relative = Path(sha[:2]) / sha / name
    path = budget.assert_safe_path(root / relative)
    incoming = budget.assert_safe_path(root / ".incoming")
    with budget.reserve(root, expected_bytes=len(data)) as reservation:
        incoming.mkdir(parents=True, exist_ok=True)
        with NamedTemporaryFile(dir=incoming, delete_on_close=False) as staged:
            reservation.prepare_write(len(data))
            staged.write(data)
            staged.flush()
            os.fsync(staged.fileno())
            staged.close()
            reservation.consume(len(data))
            asset = _insert(session, Asset(
                id=_id("ast"), original_name=name, content_hash=sha, size_bytes=len(data),
                media_type=media_type, relative_path=str(relative),
            ))
            path.parent.mkdir(parents=True, exist_ok=True)
            os.replace(staged.name, path)
            _track_file(session, path)
            return asset
