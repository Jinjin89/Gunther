"""Desktop Actions endpoints. A decision consumes one frozen proposal."""

from __future__ import annotations

import json
import shutil
from concurrent.futures import Future
from contextlib import asynccontextmanager
from dataclasses import asdict
from pathlib import Path
from typing import Annotated
from urllib.parse import quote

import httpx
from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import Field
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError

from gunther import brief as briefs
from gunther.actions_store import ActionsStore, canonical_digest, parse_source_origin
from gunther.ask_turns import SessionConflict
from gunther.database import session_scope
from gunther.models import (
    AskTranscriptEntry,
    Asset,
    KnowledgeBaseRecord,
    KnowledgeSession,
    McpServerConfig,
    SessionMessage,
    Source,
    SourceIndexHead,
    ToolApproval,
    utc_now,
)
from gunther.schemas import (
    ApiModel,
    AuthorizedFolderInput,
    AuthorizedFolderOut,
    ConversationTurnOut,
    CustomSkillOut,
    McpServerInput,
    McpServerOut,
    McpTestOut,
    RegisteredCommandInput,
    RegisteredCommandOut,
    ReproduceResultOut,
    SourceSummaryOut,
    ToolApprovalDecisionInput,
    ToolApprovalOut,
    ToolRunOut,
    ToolRuntimeStatusOut,
)
from gunther.service_records import HOME_SCOPE
from gunther.skillbook import ask_skills, load_workspace_skills
from gunther.source_api import _assets, _with_origins
from gunther.system_api import _principal, require_sidecar_principal
from gunther.tools import commands_tool, folders_tool, mcp_client, organize_tool, python_tool
from gunther.tools.deliverables import output_card, read_output
from gunther.tools.registry import MAX_WEB_QUERY_CHARS, RESUME_KINDS, ToolContext, approval_card
from gunther.tools.staging import safe_name
from gunther.web_capture import PublicWebUrlPolicy


@asynccontextmanager
async def _recover_actions(app):
    # Only the owning desktop process can conclude that an intent has no worker.
    if getattr(app.state, "allow_sidecar_auth", False):
        with session_scope(app.state.knowledge_service.sessions) as session:
            mcp_client.reconcile_abandoned_intents(session, ActionsStore())
    yield


router = APIRouter(lifespan=_recover_actions)


def _context(request):
    state = request.app.state
    assets = _assets(request)
    return ToolContext(
        work_root=assets.assets_dir.parent / "runs" / "turns",
        knowledge_service=assets.knowledge_service,
        asset_service=assets,
        store=ActionsStore(),
        settings=state.settings,
        policy=PublicWebUrlPolicy(state.web_capture_resolver),
        fetcher=state.web_capture_fetcher,
        mcp_tokens=getattr(state, "mcp_tokens", {}),
    )


def _local(request: Request):
    # Never expose require_workspace_id as a caller-controlled query parameter.
    require_sidecar_principal(request)
    try:
        yield _context(request)
    except LookupError as exc:
        raise HTTPException(404, str(exc)) from exc
    except IntegrityError as exc:
        raise HTTPException(409, "An entry with this name or path already exists") from exc
    except (ValueError, RuntimeError, OSError, httpx.HTTPError) as exc:
        raise HTTPException(409, str(exc)[:600]) from exc


Desktop = Annotated[ToolContext, Depends(_local)]


class _Setup(ApiModel):
    offline_archive: str | None = Field(default=None, min_length=1)


@router.get("/tools/runtime", response_model=ToolRuntimeStatusOut)
def runtime_status(ctx: Desktop, verify: bool = False):
    return asdict(ctx.manager().status(verify=verify))


@router.post("/tools/runtime/setup", response_model=ToolRuntimeStatusOut)
def runtime_setup(ctx: Desktop, body: _Setup | None = None):
    path = Path(body.offline_archive) if body and body.offline_archive else None
    return asdict(ctx.manager().setup_starter_pack(offline_archive=path))


@router.post("/tools/runtime/clear-cache", response_model=ToolRuntimeStatusOut)
def runtime_clear(ctx: Desktop):
    return asdict(ctx.manager().clear_cache())


@router.get("/tools/runs/{run_id}", response_model=ToolRunOut)
def get_run(run_id: str, ctx: Desktop):
    with session_scope(ctx.sessions) as session:
        row = ctx.store.get_run(session, run_id)
        if not row:
            raise LookupError("Run not found")
        return ToolRunOut.model_validate(row).model_copy(
            update={
                key: json.loads(getattr(row, key + "_json"))
                for key in ("input_manifest", "output_manifest", "args", "receipt")
            }
        )


@router.post("/tools/runs/{run_id}/rerun", response_model=ReproduceResultOut)
def rerun(run_id: str, ctx: Desktop):
    with ctx.sessions() as session:
        return python_tool.rerun_tool_run(
            session, run_id, ctx.manager(), ctx.store, ctx.asset_service
        )


def _published(session, run, card):
    if run.session_id:
        messages = session.scalars(
            select(SessionMessage).where(
                SessionMessage.session_id == run.session_id,
                SessionMessage.role == "assistant",
            )
        )
        for message in messages:
            data = json.loads(message.context_json)
            if (
                data.get("pending_approval") is not None or data.get("action_resume")
                or data.get("interrupted") or data.get("ask_failure")
            ):
                continue
            if any(
                f.get("runId") == run.id
                and f.get("name") == card["name"]
                and f.get("sha256") == card["sha256"]
                for f in data.get("deliverables", [])
            ):
                return True
    candidates = session.scalars(
        select(Source)
        .join(Asset, Source.asset_id == Asset.id)
        .where(
            Source.trashed_at.is_(None),
            Source.origin_json.is_not(None),
            Asset.content_hash == card["sha256"],
        )
    )
    for source in candidates:
        origin = parse_source_origin(source) or {}
        if (
            origin.get("kind") == "tool_run"
            and origin.get("runId") == run.id
            and origin.get("name") == card["name"]
        ):
            return True
    return False


@router.get("/tools/runs/{run_id}/files/{name}")
def download(run_id: str, name: str, request: Request):
    device = _principal(request).kind == "device"
    if not device:
        require_sidecar_principal(
            request, require_workspace_id="ticket" not in request.query_params
        )
    ctx = _context(request)
    try:
        with session_scope(ctx.sessions) as session:
            row = ctx.store.get_run(session, run_id)
            if not row or row.status != "completed":
                raise ValueError("Run unavailable")
            card = output_card(row, name)
            if device and not _published(session, row, card):
                raise HTTPException(403, "This file has not been published")
        data = read_output(row, ctx.runs_dir, name)
    except (ValueError, OSError, LookupError) as exc:
        raise HTTPException(404, "File not found or no longer matches the receipt") from exc
    return Response(
        data,
        media_type=card["mediaType"],
        headers={
            "Content-Disposition": f"attachment; filename*=UTF-8''{quote(name)}",
            "Cache-Control": "no-store",
            "X-Content-Type-Options": "nosniff",
            "Content-Security-Policy": "default-src 'none'; sandbox",
        },
    )


@router.get("/tools/approvals", response_model=list[ToolApprovalOut])
def approvals(ctx: Desktop, session_id: str | None = None):
    with session_scope(ctx.sessions) as session:
        return [
            approval_card(row)
            for row in ctx.store.list_pending_approvals(session, session_id=session_id)
        ]


_BATCH_TOOLS = {
    "save_library": ("library.save", "save"),
    "organize": ("library.organize", "organize"),
    "export_folder": ("folder.export", "folder"),
}


def _begin_write(session):
    if session.get_bind().dialect.name == "sqlite":
        session.connection().exec_driver_sql("BEGIN IMMEDIATE")


def _owner_message(session, approval):
    if not approval.session_id:
        return None
    return session.scalar(
        select(SessionMessage).where(
            SessionMessage.session_id == approval.session_id,
            SessionMessage.role == "assistant",
            func.json_extract(SessionMessage.context_json, "$.pending_approval.id") == approval.id,
        )
    )


def _save_card(message, card, *, terminal=False, switch_to_auto=False):
    if message is None:
        return
    context = json.loads(message.context_json)
    context["pending_approval"] = card
    if terminal:
        if context.pop("action_resume", None) is not None:
            # An in-turn proposal ends without publishing the model's working answer.
            context["terminal_decision"] = True
            message.citations_json = "[]"
        context.pop("search_operations", None)
    else:
        if card["kind"] == "web_search":
            checkpoint = context["action_resume"]["checkpoint"]
            checkpoint["card"] = card
            checkpoint["operation_ids"] = card["payload"]["operation_ids"]
            checkpoint["pending_call_args"]["queries"] = card["payload"]["queries"]
        if switch_to_auto and "action_resume" in context:
            context["action_resume"]["checkpoint"]["approval_mode"] = "auto"
            context["action_resume"]["request"]["approval_mode"] = "auto"
            context["action_resume"]["request"].pop("approvalMode", None)
    message.context_json = json.dumps(context, ensure_ascii=False)


def _current_turn(ctx, session, approval, message):
    """Resolve authorization from the saved turn, never from the proposed operation."""
    if not approval.session_id:
        return True
    conversation = session.get(KnowledgeSession, approval.session_id)
    if not conversation or conversation.archived or not message:
        return False
    latest = session.scalar(
        select(SessionMessage.id).where(SessionMessage.session_id == conversation.id)
        .order_by(SessionMessage.created_at.desc(), SessionMessage.id.desc()).limit(1)
    )
    if latest != message.id or conversation.knowledge_base_id != approval.knowledge_base_id:
        return False
    base = conversation.knowledge_base_id
    if base != HOME_SCOPE:
        library = session.get(KnowledgeBaseRecord, base)
        if library is None or library.trashed_at:
            return False
    data = json.loads(message.context_json)
    card = data["pending_approval"]
    if card.get("payloadDigest", approval.payload_digest) != approval.payload_digest:
        return False
    state = data.get("action_resume") or {}
    if approval.kind == "web_search":
        head = session.scalar(
            select(AskTranscriptEntry.integrity_digest)
            .where(AskTranscriptEntry.session_id == conversation.id)
            .order_by(
                AskTranscriptEntry.created_at.desc(), AskTranscriptEntry.seq.desc(),
            ).limit(1)
        )
        if (
            not head or state.get("head") != head or state.get("branch_tip") != message.id
            or state["checkpoint"].get("pending_call_id") != approval.batch_id
            or card.get("payloadDigest") != approval.payload_digest
            or canonical_digest(card.get("payload")) != approval.payload_digest
        ):
            return False
    selected = json.loads(conversation.selected_source_ids_json)
    if state and (
        state.get("selected") != selected or state.get("focus") != conversation.focus_chapter_id
        or (
            "scope_generation" in state
            and state["scope_generation"] != briefs.load(conversation.brief_json).scope_generation
        )
    ):
        return False
    request = state.get("request", {})
    libraries = request.get("knowledge_base_ids")
    ctx.allowed_knowledge_base_ids = [base] if base != HOME_SCOPE else libraries or None
    ctx.attached_folder_ids = request.get("attached_folder_ids", [])
    ctx.allowed_source_ids = state.get("sources", selected)
    if state:
        try:
            live, blocks = ctx.knowledge_service._ask_selection(
                session, conversation, selected, libraries, reading=True,
            )
        except SessionConflict:
            return False
        if not set(ctx.allowed_source_ids).issubset(live) or state.get("blocks") != blocks:
            return False
        if blocks is not None:
            ctx.allowed_source_ids = []
        pins = state.get("pins") or {}
        if pins:
            current = session.execute(
                select(Source.id, SourceIndexHead.revision_id, Source.content_hash)
                .outerjoin(SourceIndexHead, SourceIndexHead.source_id == Source.id)
                .where(Source.id.in_(pins))
            ).all()
            if len(current) != len(pins):
                return False
            for key, revision, digest in current:
                # Older checkpoints have only a revision ID.
                expected = pins[key]
                if expected != ([revision, digest] if isinstance(expected, list) else revision):
                    return False
    return True


def _finish_batch(ctx, session, approval, message, receipt):
    receipt["run_id"] = approval.run_id
    status = receipt.setdefault("status", "completed")
    # A partially written export failed its batch goal. The receipt retains
    # the exact partial outcome and each published or refused filename.
    ctx.store.update_run(
        session, approval.run_id, status="failed" if status == "partial" else status,
        receipt=receipt,
    )
    approval.status = "consumed"
    card = {**approval_card(approval), "receipt": receipt}
    _save_card(message, card, terminal=True)
    return card


def _apply_batch(ctx, session, approval, message):
    payload = json.loads(approval.payload_json)
    ctx.run_ids.update(file["run_id"] for file in payload.get("files", []))
    name, origin = _BATCH_TOOLS[approval.kind]
    run = ctx.store.create_run(
        session, tool_name=name, session_id=ctx.session_id,
        message_id=message.id if message else None, knowledge_base_id=ctx.knowledge_base_id,
        status="running", origin_kind=origin, args=payload,
    )
    approval.run_id = run.id
    if approval.kind == "export_folder":
        # Commit the one-shot intent before touching the external destination.
        _save_card(message, approval_card(approval))
        return None
    if approval.kind == "save_library":
        receipt = python_tool.apply_save(ctx, session, payload, approval.batch_id)
    else:
        receipt = organize_tool.apply_organize_batch(ctx, session, payload, approval.batch_id)
    return _finish_batch(ctx, session, approval, message, receipt)


def _review_queries(
    approval: ToolApproval, message: SessionMessage, edited: list[str] | None,
) -> dict:
    """Bind edits to the original reviewed slots. The transcript keeps the original call."""
    payload = json.loads(approval.payload_json)
    checkpoint = json.loads(message.context_json)["action_resume"]["checkpoint"]
    card = checkpoint["card"]
    if (
        card.get("id") != approval.id
        or card.get("payloadDigest") != approval.payload_digest
        or canonical_digest(card.get("payload")) != approval.payload_digest
    ):
        raise ValueError("The paused search changed. Reopen the conversation.")
    original = payload["queries"]
    requested = original if edited is None else edited
    if not 1 <= len(requested) <= len(original):
        raise ValueError("Select one or more queries within the proposed batch size.")
    # The same per-tool identity is used by the durable budget and native dispatch.
    seen = {
        " ".join(query.casefold().split())
        for tool, query in checkpoint.get("seen", []) if tool == "search_web"
    }
    queries = []
    for raw in requested:
        query = raw.strip()
        key = " ".join(query.casefold().split())
        if not key or "\n" in raw or "\r" in raw or len(raw.splitlines()) != 1:
            raise ValueError("Each search needs one nonempty line.")
        if len(query) > MAX_WEB_QUERY_CHARS:
            raise ValueError(
                f"Each search must be at most {MAX_WEB_QUERY_CHARS} characters."
            )
        if key in seen:
            raise ValueError("Each search must be distinct and new to this turn.")
        seen.add(key)
        queries.append(query)
    if queries != original:
        payload["queries"] = queries
        # Unticking another row must keep the operation IDs for unchanged queries.
        slots = dict(zip(original, payload["operation_ids"], strict=True))
        retained = {slots[q] for q in queries if q in slots}
        spare = iter(key for key in slots.values() if key not in retained)
        payload["operation_ids"] = [slots[q] if q in slots else next(spare) for q in queries]
    return payload


def decide(ctx, approval_id, body):
    approving = body.decision == "approve"
    result = None
    with session_scope(ctx.sessions) as session:
        _begin_write(session)
        approval = ctx.store.get_approval(session, approval_id)
        if not approval:
            raise LookupError("Approval not found")
        if approval.status != "pending":
            raise ValueError("This approval is no longer pending")
        if approval.payload_digest != body.expected_digest:
            raise ValueError("Approval payload digest mismatch")
        resume = approval.kind in RESUME_KINDS
        ctx.knowledge_base_id, ctx.session_id = approval.knowledge_base_id, approval.session_id
        message = _owner_message(session, approval)
        message_id = message.id if message else None
        stale = not _current_turn(ctx, session, approval, message)
        run = ctx.store.get_run(session, approval.run_id) if approval.run_id else None
        if run and run.message_id and message_id != run.message_id:
            stale = True
        if stale:
            approval.status, approval.resolved_at = "expired", utc_now()
            _save_card(message, approval_card(approval), terminal=True)
            if run and run.status == "paused" and run.session_id == ctx.session_id:
                ctx.store.update_run(session, run.id, status="stopped")
        else:
            reviewed = None
            if approval.kind == "web_search":
                if not message or run:
                    raise ValueError("The paused search is unavailable")
                if approving:
                    reviewed = _review_queries(approval, message, body.approved_queries)
            approval = ctx.store.consume_approval(
                session, approval_id, expected_digest=body.expected_digest,
                decision="approved" if approving else "rejected",
            )
            if reviewed is not None:
                approval.payload_json = json.dumps(reviewed, ensure_ascii=False)
                approval.payload_digest = canonical_digest(reviewed)
                approval.summary = ""
            if approval.kind != "web_search" and resume and (
                not run or run.status != "paused" or run.session_id != ctx.session_id
                or run.knowledge_base_id != ctx.knowledge_base_id
            ):
                raise ValueError("This paused action is no longer available")
            if resume or not approving:
                if run and not approving:
                    ctx.store.update_run(session, run.id, status="stopped")
                payload_data = json.loads(approval.payload_json)
                auto_eligible = (
                    approval.kind in {"web_search", "web_url", "packages_lookup"}
                    or (approval.kind == "mcp_call" and not payload_data.get("write"))
                )
                escalate = bool(approving and resume and body.switch_to_auto and auto_eligible)
                result = approval_card(approval)
                _save_card(message, result, terminal=not resume, switch_to_auto=escalate)
            else:
                result = _apply_batch(ctx, session, approval, message)
    if not stale and result is None:
        # External writes cannot be rolled back by the database. Publish the
        # per-file outcomes and the final card together in a short transaction.
        try:
            receipt = folders_tool.apply_folder_export(ctx, json.loads(approval.payload_json))
        except (OSError, LookupError, ValueError) as exc:
            receipt = {"status": "failed", "error": str(exc), "saved": [], "failed": []}
        with session_scope(ctx.sessions) as session:
            _begin_write(session)
            approval = ctx.store.get_approval(session, approval_id)
            result = _finish_batch(
                ctx, session, approval, _owner_message(session, approval), receipt
            )
    if message_id and (stale or not approving or not resume):
        shutil.rmtree(ctx.runs_dir / "turns" / safe_name(message_id), ignore_errors=True)
    if stale:
        raise HTTPException(409, "This approval no longer belongs to the current turn.")
    return result


@router.post("/tools/approvals/{approval_id}/decision")
def decision(approval_id: str, body: ToolApprovalDecisionInput, ctx: Desktop, request: Request):
    with ctx.sessions() as db:
        card = ctx.store.get_approval(db, approval_id)
        if not card:
            raise LookupError("Approval not found")
        session_id = card.session_id
    if not session_id or card.kind in RESUME_KINDS:
        return decide(ctx, approval_id, body)

    state = request.app.state
    response = Future()

    def execute(run):
        try:
            ctx.stop_event = run.stop_requested
            run.track_activity(
                state.activity.track(
                    f"answer:{session_id}", "answer", "Applying decision", card.title,
                    open=None, stop=run.stop,
                ),
                done="Decision saved", failed="Decision failed",
            )
            result = decide(ctx, approval_id, body)
            saved = ctx.knowledge_service.get_knowledge_session(session_id)
            turn = ConversationTurnOut(
                session=saved, user_message=saved.messages[-2], assistant_message=saved.messages[-1]
            )
            run.publish("done", turn.model_dump(mode="json", by_alias=True))
        except Exception as exc:
            run.publish("error", {"status": 409, "detail": "Could not apply the decision."})
            response.set_exception(exc)
        else:
            response.set_result(result)

    if state.answer_runs.start(session_id, "", execute) is None:
        raise HTTPException(409, "This session is already running an answer.")
    return response.result()


@router.post("/tools/batches/{batch_id}/undo")
def undo(batch_id: str, ctx: Desktop):
    with session_scope(ctx.sessions) as session:
        _begin_write(session)
        result = organize_tool.undo_batch(session, ctx.store, batch_id)
        approval = session.scalar(select(ToolApproval).where(ToolApproval.batch_id == batch_id))
        if message := _owner_message(session, approval):
            card = json.loads(message.context_json)["pending_approval"]
            _save_card(message, {**card, "undone": True}, terminal=True)
        return result


@router.get("/tools/folders", response_model=list[AuthorizedFolderOut])
def folders(ctx: Desktop):
    with session_scope(ctx.sessions) as session:
        return ctx.store.list_folders(session)


@router.post("/tools/folders", response_model=AuthorizedFolderOut)
def add_folder(body: AuthorizedFolderInput, ctx: Desktop):
    root = folders_tool.validate_authorized_folder(
        body.root_path,
        forbidden_roots=folders_tool.protected_roots(ctx),
    )
    with session_scope(ctx.sessions) as session:
        return ctx.store.add_folder(
            session, alias=body.alias, root_path=str(root), read_only=body.read_only
        )


def _remove(ctx, delete, key):
    with session_scope(ctx.sessions) as session:
        if not delete(session, key):
            raise LookupError("Registration not found")
        return {"deleted": True}


@router.delete("/tools/folders/{folder_id}")
def delete_folder(folder_id: str, ctx: Desktop):
    return _remove(ctx, ctx.store.delete_folder, folder_id)


def _command(row):
    return RegisteredCommandOut.model_validate(row).model_copy(
        update={"argv_template": json.loads(row.argv_template_json)}
    )


@router.get("/tools/commands", response_model=list[RegisteredCommandOut])
def commands(ctx: Desktop):
    with session_scope(ctx.sessions) as session:
        return [_command(row) for row in ctx.store.list_commands(session)]


@router.post("/tools/commands", response_model=RegisteredCommandOut)
def add_command(body: RegisteredCommandInput, ctx: Desktop):
    with session_scope(ctx.sessions) as session:
        return _command(commands_tool.register_command(session, ctx.store, **body.model_dump()))


@router.delete("/tools/commands/{command_id}")
def delete_command(command_id: str, ctx: Desktop):
    return _remove(ctx, ctx.store.delete_command, command_id)


def _server(row):
    return McpServerOut.model_validate(row).model_copy(
        update={
            "command": json.loads(row.command_json),
            "env_keys": json.loads(row.env_keys_json),
            "policy": json.loads(row.policy_json),
        }
    )


@router.get("/tools/mcp", response_model=list[McpServerOut])
def servers(ctx: Desktop):
    with session_scope(ctx.sessions) as session:
        return [_server(row) for row in ctx.store.list_mcp_servers(session)]


@router.post("/tools/mcp", response_model=McpServerOut)
def register_server(body: McpServerInput, ctx: Desktop):
    mcp_client.validate_server(body)
    fields = body.model_dump()
    policy = fields["policy"]
    digest = policy.pop("approvedSchemaDigest", None)
    trusted = policy.pop("trustedReadTools", [])
    if not isinstance(trusted, list) or any(not isinstance(name, str) for name in trusted):
        raise ValueError("Choose tool names from the tested server")
    discovery = ("tools", "schemaDrifted", "checkedSchemaDigest")
    managed = (*discovery, "trustedReadTools", "trustedReadSchemaDigest")
    for key in (*managed, "executableSha256", "entryPointSha256"):
        policy.pop(key, None)
    if body.transport == "stdio":
        policy.update(mcp_client.command_identity(body.command))
    with session_scope(ctx.sessions) as session:
        _begin_write(session)
        current = (
            session.get(McpServerConfig, body.id)
            if body.id
            else session.scalar(select(McpServerConfig).where(McpServerConfig.name == body.name))
        )
        if body.id and not current:
            raise LookupError("Unknown MCP server")
        pin = None
        if current:
            before = _server(current)
            # Changing the endpoint, credentials or launch identity revokes
            # schema approval and all trust granted to individual tools.
            previous = {k: v for k, v in before.policy.items() if k not in managed}
            if previous == policy and all(
                getattr(before, key) == getattr(body, key)
                for key in ("transport", "command", "url", "auth_mode", "env_keys")
            ):
                pin = current.pinned_schema_digest
                for key in discovery:
                    if key in before.policy:
                        policy[key] = before.policy[key]
        if digest:
            if not policy.get("tools") or digest != canonical_digest(policy["tools"]):
                raise ValueError("Test this server and review its current tool definitions first")
            pin = digest
            policy["schemaDrifted"] = False
        if trusted and pin and not policy.get("schemaDrifted"):
            tools = policy.get("tools", [])
            names = {
                tool["name"] for tool in tools
                if tool.get("annotations", {}).get("readOnlyHint") is True
            }
            if canonical_digest(tools) != pin or not set(trusted) <= names:
                raise ValueError("Review these tools against the tested read-only definitions")
            policy["trustedReadTools"] = sorted(set(trusted))
            policy["trustedReadSchemaDigest"] = pin
        return _server(ctx.store.upsert_mcp_server(session, **fields, pinned_schema_digest=pin))


@router.delete("/tools/mcp/{server_id}")
def delete_server(server_id: str, ctx: Desktop):
    return _remove(ctx, ctx.store.delete_mcp_server, server_id)


@router.post("/tools/mcp/{server_id}/test", response_model=McpTestOut)
def check_server(server_id: str, ctx: Desktop):
    with session_scope(ctx.sessions) as session:
        row = session.get(McpServerConfig, server_id)
        if not row:
            raise LookupError("Unknown MCP server")
        config = mcp_client._config_digest(row)
    try:
        result = mcp_client.server_client(ctx, row).test(row.pinned_schema_digest)
    except (ValueError, RuntimeError, OSError, httpx.HTTPError) as exc:
        return McpTestOut(ok=False, detail=str(exc)[:500])
    with session_scope(ctx.sessions) as session:
        row = session.get(McpServerConfig, server_id)
        if not row or mcp_client._config_digest(row) != config:
            raise ValueError("Server configuration changed during testing")
        row.last_checked_at = utc_now()
        policy = json.loads(row.policy_json)
        if policy.get("schemaDrifted"):
            result = result.model_copy(
                update={
                    "schema_drifted": True,
                    "ok": False,
                    "detail": "Review and approve the current tool definitions",
                }
            )
        if result.schema_drifted or not row.pinned_schema_digest:
            policy.pop("trustedReadTools", None)
            policy.pop("trustedReadSchemaDigest", None)
        row.policy_json = json.dumps(
            {
                **policy,
                "tools": result.tools,
                "schemaDrifted": result.schema_drifted,
                "checkedSchemaDigest": result.schema_digest,
            }
        )
        if not row.pinned_schema_digest:
            row.pinned_schema_digest = result.schema_digest
    return result


@router.get("/tools/skills", response_model=list[CustomSkillOut])
def skills(ctx: Desktop):
    custom, errors = load_workspace_skills(ctx.settings.library_root)
    items = [
        CustomSkillOut(
            command=skill.command,
            title=skill.title,
            description=skill.description,
            budgets=list(skill.budgets),
            reach=list(skill.reach),
            tools=list(skill.tools),
            custom=skill.source == "workspace",
        )
        for skill in (*ask_skills().values(), *custom.values())
    ]
    return [
        *items,
        *(
            CustomSkillOut(
                command=item["name"],
                title=item["name"],
                description="",
                custom=True,
                error=item["error"],
            )
            for item in errors
        ),
    ]


@router.post("/sources/{source_id}/refresh-derived", response_model=SourceSummaryOut)
def refresh(source_id: str, request: Request, ctx: Desktop):
    return _with_origins(request, [python_tool.refresh_derived(ctx, source_id)])[0]
