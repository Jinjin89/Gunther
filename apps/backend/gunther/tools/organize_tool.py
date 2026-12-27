"""One reviewed transaction for section creation, filing and Inbox triage."""

import json
from uuid import uuid4

from sqlalchemy import select

from gunther.actions_store import canonical_digest, parse_source_origin
from gunther.database import session_scope
from gunther.models import (
    KnowledgeBaseRecord,
    KnowledgeBaseSource,
    Source,
    ToolApproval,
    TopicEvidenceLink,
    TopicNode,
    TopicSourceLink,
    utc_now,
)
from gunther.service_records import HOME_SCOPE, _id
from gunther.tools.registry import schema, validate_args
from gunther.topics import TopicService
from gunther.trash import TrashService, live_membership_source_ids

_ID = {"type": "string", "minLength": 1, "maxLength": 160}
_SECTION = schema({"id": _ID, "title": _ID, "parent_id": _ID}, "id", "title")
_FILE = schema({"source_id": _ID, "section_id": _ID}, "source_id", "section_id")
_TRIAGE = schema(
    {"source_id": _ID, "action": {"enum": ["file", "trash"]}, "section_id": _ID},
    "source_id",
    "action",
)
ORGANIZE_SCHEMA = schema(
    {
        "knowledge_base_id": _ID,
        "sections": {"type": "array", "items": _SECTION, "maxItems": 100},
        "filings": {"type": "array", "items": _FILE, "maxItems": 500},
        "triage": {"type": "array", "items": _TRIAGE, "maxItems": 500},
    }
)


def _state(session, plan):
    base = plan["knowledge_base_id"]
    library = session.get(KnowledgeBaseRecord, base)
    if not library or library.trashed_at:
        raise ValueError("Select a live destination library")
    sections = {}
    for row in session.scalars(select(TopicNode).where(TopicNode.knowledge_base_id == base)):
        sections[row.id] = [row.parent_id, row.title, row.version, row.position]
    sources = {}
    for item in [*plan["filings"], *plan["triage"]]:
        sid = item["source_id"]
        source = session.get(Source, sid)
        if not source or sid in sources:
            raise ValueError("Each action must name a distinct source")
        link = session.scalar(
            select(TopicSourceLink).where(
                TopicSourceLink.knowledge_base_id == base,
                TopicSourceLink.source_id == sid,
            )
        )
        membership = session.scalar(
            select(KnowledgeBaseSource.id).where(
                KnowledgeBaseSource.knowledge_base_id == base,
                KnowledgeBaseSource.source_id == sid,
            )
        )
        sources[sid] = {
            "title": source.title,
            "hash": source.content_hash,
            "member": membership,
            "inbox": not bool(
                session.scalar(
                    live_membership_source_ids().where(
                        KnowledgeBaseSource.source_id == sid,
                    )
                )
            ),
            "trash": source.trash_batch_id if source.trashed_at else None,
            "placement": [link.id, link.topic_id, link.position] if link else None,
        }
    return {"libraryTitle": library.title, "sections": sections, "sources": sources}


def _validate(ctx, session, plan):
    base = plan["knowledge_base_id"]
    allowed = ctx.allowed_knowledge_base_ids
    if ctx.knowledge_base_id not in (None, HOME_SCOPE, base) or (
        allowed is not None and base not in allowed
    ):
        raise ValueError("Stay within the selected library scope")
    sources = set(ctx.source_ids if ctx.allowed_source_ids is None else ctx.allowed_source_ids)
    if any(item["source_id"] not in sources for item in [*plan["filings"], *plan["triage"]]):
        raise ValueError("Stay within the selected source scope")
    state = _state(session, plan)
    ids = set(state["sections"])
    if not plan["sections"] and not state["sources"]:
        raise ValueError("Propose at least one change")
    for item in plan["sections"]:
        if (
            item["id"] in ids
            or not item["title"].strip()
            or ("parent_id" in item and item["parent_id"] not in ids)
        ):
            raise ValueError("Use unique section IDs and list each parent before its children")
        ids.add(item["id"])
    for item in [*plan["filings"], *plan["triage"]]:
        row = state["sources"][item["source_id"]]
        if row["trash"] or (not row["inbox"] if "action" in item else not row["member"]):
            raise ValueError("Source is outside the selected library or Inbox")
        if "section_id" in item and (
            item["section_id"] not in ids or item.get("action") == "trash"
        ):
            raise ValueError("Invalid filing destination")
    return state


def propose_organize(ctx, *, sections=(), filings=(), triage=(), knowledge_base_id=None):
    base = knowledge_base_id or ctx.knowledge_base_id
    plan = {
        "knowledge_base_id": base,
        "sections": [dict(item) for item in sections],
        "filings": [dict(item) for item in filings],
        "triage": [dict(item) for item in triage],
    }
    validate_args(ORGANIZE_SCHEMA, plan)
    with session_scope(ctx.sessions) as session:
        state = _validate(ctx, session, plan)
    titles = {key: entry[1] for key, entry in state["sections"].items()}
    titles.update({item["id"]: item["title"].strip() for item in plan["sections"]})
    for item in [*plan["sections"], *plan["filings"], *plan["triage"]]:
        if destination := item.get("parent_id") or item.get("section_id"):
            item["sectionTitle"] = titles[destination]
    payload = {
        "plan": plan, "before": state["sources"], "state_digest": canonical_digest(state),
        "libraryTitle": state["libraryTitle"],
    }
    return ctx.approval("organize", "Apply these Library changes?", payload, batch_id=uuid4().hex)


def apply_organize_batch(ctx, session, payload, batch_id):
    plan = payload["plan"]
    base = plan["knowledge_base_id"]
    if canonical_digest(_validate(ctx, session, plan)) != payload["state_digest"]:
        raise ValueError("Library changed after review. Review the updated proposal.")
    new = {}
    for spec in plan["sections"]:
        parent = spec.get("parent_id")
        node = TopicNode(
            id=_id("top"),
            knowledge_base_id=base,
            parent_id=new.get(parent, parent),
            title=spec["title"].strip(),
        )
        session.add(node)
        session.flush()
        new[spec["id"]] = node.id
        TopicService._renumber(session, base, node.parent_id, put=[node])
    for spec in [*plan["filings"], *plan["triage"]]:
        sid = spec["source_id"]
        if spec.get("action") == "trash":
            TrashService._mark(session.get(Source, sid), batch_id, utc_now())
            TrashService._record(session, "source", sid, "trashed")
            continue
        if spec.get("action") == "file":
            ctx.knowledge_service._ensure_source_memberships(session, base, [sid])
            session.flush()
        if section_id := spec.get("section_id"):
            node = session.get(TopicNode, new.get(section_id, section_id))
            TopicService._file(session, base, node, [sid])
            node.version += 1
    session.flush()
    return {
        "batchId": batch_id,
        "created": list(new.values()),
        "sourceIds": list(payload["before"]),
        "after": canonical_digest(_state(session, plan)),
    }


def _undo_organize(session, payload, receipt):
    plan = payload["plan"]
    base = plan["knowledge_base_id"]
    if canonical_digest(_state(session, plan)) != receipt["after"]:
        raise ValueError("Library changed since this batch. Undo would replace later edits.")
    previous = []
    for sid, spec in payload["before"].items():
        source = session.get(Source, sid)
        if source.trash_batch_id == receipt["batchId"]:
            source.trashed_at = source.trash_batch_id = None
            TrashService._record(session, "source", sid, "restored")
        if not spec["member"]:
            membership = session.scalar(
                select(KnowledgeBaseSource).where(
                    KnowledgeBaseSource.knowledge_base_id == base,
                    KnowledgeBaseSource.source_id == sid,
                )
            )
            if membership:
                session.delete(membership)
        link = session.scalar(
            select(TopicSourceLink).where(
                TopicSourceLink.knowledge_base_id == base,
                TopicSourceLink.source_id == sid,
            )
        )
        if link:
            session.delete(link)
            session.flush()
            TopicService._renumber(session, base, link.topic_id)
        if spec["placement"]:
            previous.append((*spec["placement"], sid))
    for key in reversed(receipt["created"]):
        node = session.get(TopicNode, key)
        if session.scalar(
            select(TopicEvidenceLink.id).where(TopicEvidenceLink.topic_id == key)
        ) or session.scalar(select(TopicSourceLink.id).where(TopicSourceLink.topic_id == key)):
            raise ValueError("A new section now contains other Library content")
        session.delete(node)
        session.flush()
        TopicService._renumber(session, base, node.parent_id)
    for key, parent, position, sid in sorted(previous, key=lambda row: row[2]):
        link = TopicSourceLink(id=key, topic_id=parent, source_id=sid, knowledge_base_id=base)
        session.add(link)
        session.flush()
        TopicService._renumber(session, base, parent, put=[link], index=position)
    return {
        "undoneSources": len(plan["triage"]),
        "undonePlacements": len(plan["filings"])
        + sum("section_id" in item for item in plan["triage"]),
    }


def undo_batch(session, store, batch_id):
    row = session.scalar(
        select(ToolApproval).where(
            ToolApproval.batch_id == batch_id,
            ToolApproval.kind.in_(["organize", "save_library"]),
            ToolApproval.status.in_(["approved", "consumed"]),
        )
    )
    if not row or not row.run_id:
        raise LookupError("Approved batch not found")
    run = store.get_run(session, row.run_id)
    receipt = json.loads(run.receipt_json)
    if receipt.get("undone"):
        return {"undoneSources": 0, "undonePlacements": 0}
    if row.kind == "organize":
        counts = _undo_organize(session, json.loads(row.payload_json), receipt)
    else:
        counts = store.undo_batch(session, batch_id)
        for sid in receipt["sourceIds"]:
            if sid in receipt.get("reusedSourceIds", ()):
                continue
            source = session.get(Source, sid)
            if not source or source.trashed_at:
                continue
            origin = parse_source_origin(source) or {}
            if origin.get("kind") == "web" and origin.get("batchId") == batch_id:
                TrashService._mark(source, batch_id, utc_now())
                TrashService._record(session, "source", sid, "trashed")
                counts["undoneSources"] += 1
    store.update_run(session, run.id, receipt={**receipt, "undone": True})
    return counts
