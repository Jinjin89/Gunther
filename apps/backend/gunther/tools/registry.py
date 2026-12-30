"""A turn's explicit capabilities, checked calls and durable approval cards."""

from __future__ import annotations

import json
import threading
from collections.abc import Callable, Mapping, Sequence
from contextlib import nullcontext
from dataclasses import dataclass, field
from enum import StrEnum
from functools import cache, lru_cache
from pathlib import Path
from typing import Any, Literal
from uuid import uuid4

from sqlalchemy import update
from sqlalchemy.orm import Session

from gunther.database import session_scope
from gunther.evidence import Evidence, Tool
from gunther.models import ToolApproval

ApprovalMode = Literal["ask", "auto"]
ApprovalDecision = Literal["allow", "review", "deny"]
MAX_WEB_QUERY_CHARS = 400

_AUTO_ALLOW_KINDS = frozenset({"web_search", "web_url", "packages_lookup"})
_CLEAN_READ_KINDS = frozenset({"web_search", "web_url", "packages_lookup", "mcp_call"})


def decide_approval(
    kind: str,
    *,
    mode: ApprovalMode,
    clean: bool,
    is_write: bool = False,
    paired: bool = False,
) -> ApprovalDecision:
    """Return allow, review, or deny for one gated tool action."""
    can_read_clean = clean and kind in _CLEAN_READ_KINDS and not (kind == "mcp_call" and is_write)
    if paired:
        # Paired devices never receive auto elevation and fail closed on review.
        return "allow" if can_read_clean else "deny"
    if mode == "auto":
        if kind in _AUTO_ALLOW_KINDS or (kind == "mcp_call" and not is_write):
            return "allow"
        return "review"
    return "allow" if can_read_clean else "review"


class Reach(StrEnum):
    WORKBENCH = "workbench"
    WEB = "web"
    FOLDER = "folder"
    PACKAGES = "packages"
    COMMAND = "command"
    SERVER = "server"
    LIBRARY_WRITE = "library_write"
    FOLDER_WRITE = "folder_write"
    EXTERNAL_WRITE = "external_write"


@dataclass(frozen=True)
class ToolCall:
    name: str
    args: dict[str, Any] = field(default_factory=dict)


@dataclass
class ToolResult:
    evidence: list[Evidence] = field(default_factory=list)
    note: str = ""
    files: list[dict[str, Any]] = field(default_factory=list)
    receipt: dict[str, Any] = field(default_factory=dict)
    pending_approval: dict[str, Any] | None = None
    error: str | None = None


@dataclass
class ToolContext:
    work_root: Path
    sessions: Any = None
    knowledge_service: Any = None
    asset_service: Any = None
    runtime: Any = None
    store: Any = None
    settings: Any = None
    session_id: str | None = None
    knowledge_base_id: str | None = None
    message_id: str | None = None
    source_ids: Sequence[str] = ()
    pinned_revisions: Mapping[str, tuple[str | None, str | None]] | None = None
    allowed_source_ids: Sequence[str] | None = None
    allowed_knowledge_base_ids: Sequence[str] | None = None
    given_urls: set[str] = field(default_factory=set)
    tainted_by_external: bool = False
    is_paired_device: bool = False
    approval_mode: ApprovalMode = "ask"
    attached_folder_ids: Sequence[str] = ()
    enabled_mcp_server_ids: Sequence[str] = ()
    use_web: bool = False
    stop_event: threading.Event | None = None
    policy: Any = None
    fetcher: Any = None
    runs_dir: Path | None = None
    forbidden_roots: Sequence[Path] = ()
    run_ids: set[str] = field(default_factory=set)
    # Set by the application, never copied from arguments supplied by a model.
    mcp_tokens: Mapping[str, str] = field(default_factory=dict)
    mcp_clients: Mapping[str, Any] = field(default_factory=dict)

    def __post_init__(self):
        self.work_root = Path(self.work_root)
        if self.sessions is None and self.knowledge_service is not None:
            self.sessions = self.knowledge_service.sessions
        if self.runs_dir is None:
            assets = getattr(self.asset_service, "assets_dir", None)
            self.runs_dir = (Path(assets).parent if assets else self.work_root) / "runs"
        self.given_urls = set(self.given_urls)

    def may_fetch_directly(self, url: str) -> bool:
        """Use only this turn's explicit public URLs, before any private or external input."""
        from gunther.web_capture import WebCaptureError, normalize_web_url

        if not self.use_web or self.is_paired_device or self.tainted_by_external:
            return False
        try:
            normalized = normalize_web_url(url).url
        except (WebCaptureError, ValueError):
            return False
        return any(_same_url(link, normalized) for link in self.given_urls)

    def storage(self):
        if self.store is None:
            from gunther.actions_store import ActionsStore

            self.store = ActionsStore()
        return self.store

    def manager(self):
        if self.runtime is None:
            from gunther.actions_runtime import get_runtime_manager

            self.runtime = get_runtime_manager(self.settings)
        return self.runtime

    def begin_run(self, tool_name, origin_kind, **fields):
        with session_scope(self.sessions) as session:
            run = self.storage().create_run(
                session,
                session_id=self.session_id,
                message_id=self.message_id,
                knowledge_base_id=self.knowledge_base_id,
                tool_name=tool_name,
                origin_kind=origin_kind,
                status="running",
                **fields,
            )
            session.flush()
            run_id = run.id
        self.run_ids.add(run_id)
        return run_id

    def update_run(self, run_id, **fields):
        with session_scope(self.sessions) as session:
            self.storage().update_run(session, run_id, **fields)

    def approval(
        self,
        kind: str,
        title: str,
        payload: dict,
        *,
        run_id=None,
        batch_id=None,
        summary="",
        session: Session | None = None,
    ) -> ToolResult:
        from gunther.actions_store import canonical_digest

        digest = canonical_digest(payload)
        # A checkpoint owner must be able to roll back both writes together.
        with nullcontext(session) if session is not None else session_scope(self.sessions) as db:
            approval = self.storage().create_approval(
                db,
                session_id=self.session_id,
                knowledge_base_id=self.knowledge_base_id,
                run_id=run_id,
                kind=kind,
                title=title,
                summary=summary or title,
                payload=payload,
                batch_id=batch_id,
            )
            db.flush()
            if approval.payload_digest != digest:
                raise ValueError("Approval payload does not match its digest")
            card = approval_card(approval)
        return ToolResult(note=title, pending_approval=card)

    def require_run(self, session, run_id: str):
        row = self.storage().get_run(session, run_id)
        if not row or row.status != "completed" or row.knowledge_base_id != self.knowledge_base_id:
            raise ValueError("This completed run is unavailable")
        if row.session_id != self.session_id or (
            not self.session_id and run_id not in self.run_ids
        ):
            raise ValueError("This run is outside this conversation")
        return row


def approval_card(row) -> dict:
    resolved_at = row.resolved_at.isoformat() if row.resolved_at else None
    return {
        "id": row.id,
        "sessionId": row.session_id,
        "knowledgeBaseId": row.knowledge_base_id,
        "runId": row.run_id,
        "kind": row.kind,
        "status": row.status,
        "title": row.title,
        "summary": row.summary,
        "payload": json.loads(row.payload_json),
        "payloadDigest": row.payload_digest,
        "batchId": row.batch_id,
        "createdAt": row.created_at.isoformat(),
        # Raw decisions and stored turn dictionaries bypass API alias conversion.
        "resolved_at": resolved_at,
        "resolvedAt": resolved_at,
    }


@dataclass(frozen=True)
class ToolSpec:
    name: str
    description: str
    input_schema: dict[str, Any]
    reach: frozenset[Reach]
    handler: Callable[[ToolContext, dict], ToolResult]
    kind: str = "run"
    serial: bool = True
    given_urls_only: bool = False


@lru_cache
def _string_pattern(pattern):
    # A short expression can still require exponential backtracking. Use
    # Pydantic's linear-time engine for untrusted string constraints.
    from pydantic_core import SchemaError, SchemaValidator, core_schema

    try:
        return SchemaValidator(core_schema.str_schema(pattern=pattern, regex_engine="rust-regex"))
    except SchemaError as exc:
        raise ValueError("Unsupported tool schema pattern") from exc


@cache
def _tool_validator():
    from jsonschema import Draft202012Validator, ValidationError, validators

    def pattern(validator, expression, instance, schema):
        if isinstance(instance, str) and not _string_pattern(expression).isinstance_python(
            instance
        ):
            yield ValidationError("String does not match the required pattern")

    return validators.extend(Draft202012Validator, {"pattern": pattern})


def check_schema_limits(schema: dict) -> None:
    """Bound work before compiling any planner-facing schema or regular expression."""
    pending = [(schema, 1)]
    remaining = 500
    while pending:
        value, depth = pending.pop()
        remaining -= 1
        if depth > 12 or remaining < 0:
            raise ValueError("Tool argument schema is too complex")
        if isinstance(value, dict):
            for key in ("$ref", "$dynamicRef"):
                if key in value and not str(value[key]).startswith("#/"):
                    raise ValueError("Only local schema references are supported")
            patterns = value.get("patternProperties", {})
            if not isinstance(patterns, dict):
                raise ValueError("Invalid tool schema pattern properties")
            # jsonschema evaluates property-name patterns in several paths
            # including additionalProperties. Only allow fixed-width keys.
            for key in patterns:
                if len(key) > 256 or any(token in key for token in "()*+?{|"):
                    raise ValueError("Unsupported tool schema property pattern")
            pattern = value.get("pattern")
            if isinstance(pattern, str):
                if len(pattern) > 256:
                    raise ValueError("Tool schema pattern is too long")
                _string_pattern(pattern)
            children = value.values()
        elif isinstance(value, list):
            children = value
        else:
            continue
        if len(children) + len(pending) > remaining:
            raise ValueError("Tool argument schema is too complex")
        pending.extend((child, depth + 1) for child in children)


def validate_args(schema: dict, args: dict) -> None:
    """Validate locally. A schema from a server must never fetch a remote reference."""
    from jsonschema import Draft202012Validator
    from jsonschema.exceptions import SchemaError
    from referencing import Registry
    from referencing.exceptions import Unresolvable

    if not isinstance(args, dict):
        raise ValueError("Pass an object with named arguments")
    json.dumps(args, allow_nan=False)
    check_schema_limits(schema)
    try:
        Draft202012Validator.check_schema(schema)
        validator_type = _tool_validator()
        validator = validator_type(schema, registry=Registry())
        issue = next(validator.iter_errors(args), None)
    except (SchemaError, RecursionError, Unresolvable) as exc:
        raise ValueError("The tool's argument schema is invalid") from exc
    if issue:
        raise ValueError(f"Correct {issue.json_path}: {issue.message[:400]}")


class ToolRegistry:
    def __init__(self, context: ToolContext):
        self.context = context
        self.specs: dict[str, ToolSpec] = {}
        self._lock = threading.Lock()

    def register(self, spec: ToolSpec):
        if spec.name in self.specs:
            raise ValueError("Duplicate tool name")
        self.specs[spec.name] = spec

    def call(self, call: ToolCall) -> ToolResult:
        with self._lock:
            spec = self.specs.get(call.name)
            if spec is None:
                return ToolResult(error="Select a tool enabled for this turn")
            ctx = self.context
            if ctx.stop_event and ctx.stop_event.is_set():
                return ToolResult(error="Stopped")
            try:
                validate_args(spec.input_schema, call.args)
                if spec.given_urls_only:
                    from gunther.web_capture import normalize_web_url

                    if not ctx.use_web:
                        return ToolResult(error="Web access is off for this turn.")
                    url = normalize_web_url(call.args["url"]).url
                    decision = decide_approval(
                        "web_url",
                        mode=ctx.approval_mode,
                        clean=ctx.may_fetch_directly(url),
                        paired=ctx.is_paired_device,
                    )
                    if decision == "deny":
                        return ToolResult(error="Reviewed web fetches require the desktop.")
                    if decision == "review":
                        run_id = ctx.begin_run(spec.name, "web", args={"url": url})
                        ctx.update_run(run_id, status="paused")
                        return ctx.approval(
                            "web_url", "Fetch this URL?", {"url": url}, run_id=run_id
                        )
                result = spec.handler(ctx, call.args)
                if not result.pending_approval and spec.reach & {Reach.WEB, Reach.SERVER}:
                    ctx.tainted_by_external = True
                return result
            except (ValueError, TypeError, OSError, RuntimeError, LookupError) as exc:
                return ToolResult(error=str(exc)[:600])

    def as_evidence_tools(self) -> tuple[Tool, ...]:
        def structured_only(_query: str):
            raise ValueError("Use a structured tool call for this action")

        return tuple(
            Tool(
                name=spec.name,
                about=spec.description,
                run=structured_only,
                where="workbench",
                kind=spec.kind,
                reach=frozenset(r.value for r in spec.reach),
                serial=spec.serial,
                input_schema=spec.input_schema,
                run_call=lambda args, name=spec.name: self.call(ToolCall(name, args)),
            )
            for spec in self.specs.values()
        )


def _same_url(link: str, normalized: str) -> bool:
    from gunther.web_capture import WebCaptureError, normalize_web_url

    try:
        return normalize_web_url(link).url == normalized
    except (WebCaptureError, ValueError):
        return False


def schema(fields: dict, *required: str) -> dict:
    return {
        "type": "object",
        "properties": fields,
        "required": list(required),
        "additionalProperties": False,
    }


def build_tool_registry(context: ToolContext) -> ToolRegistry:
    from gunther.tools import commands_tool, folders_tool, mcp_client, organize_tool, python_tool
    from gunther.tools.deliverables import MAX_OUTPUTS
    from gunther.tools.web_tool import fetch_web

    registry = ToolRegistry(context)
    string = {"type": "string", "minLength": 1}
    strings = {"type": "array", "items": string, "uniqueItems": True}
    work = frozenset({Reach.WORKBENCH})
    registry.register(
        ToolSpec(
            "run_python",
            "Run isolated Python over staged inputs. Save files under outputs/.",
            schema(
                {
                    "code": string,
                    "packages": strings,
                    "artifact_ids": {
                        **strings,
                        "maxItems": MAX_OUTPUTS,
                        "description": (
                            "Verified IDs from this conversation. Each file is copied to "
                            "inputs/artifacts/<name> for this run."
                        ),
                    },
                    "goal": string,
                    "timeout_seconds": {"type": "integer", "minimum": 1, "maximum": 90},
                },
                "code",
            ),
            work | {Reach.PACKAGES},
            lambda ctx, args: python_tool.run_python_step(ctx, **args),
        )
    )
    registry.register(
        ToolSpec(
            "write_file",
            "Write a text deliverable in the workbench.",
            schema({"name": string, "content": {"type": "string"}}, "name", "content"),
            work,
            lambda ctx, args: python_tool.write_file(ctx, **args),
        )
    )
    if context.use_web:
        registry.register(
            ToolSpec(
                "web.fetch",
                "Read a public link. New destinations require approval.",
                schema({"url": string}, "url"),
                frozenset({Reach.WEB}),
                lambda ctx, args: fetch_web(ctx, **args),
                "fetch",
                given_urls_only=True,
            )
        )
    file = schema({"run_id": string, "name": string, "title": string}, "run_id", "name")
    files = {"type": "array", "items": file, "minItems": 1, "maxItems": 64}
    registry.register(
        ToolSpec(
            "library.save",
            "Propose saving reviewed files or fetched pages to the library.",
            schema({"files": files, "section_id": string}, "files"),
            frozenset({Reach.LIBRARY_WRITE}),
            lambda ctx, args: python_tool.propose_save(ctx, batch_id=uuid4().hex, **args),
            "stage",
        )
    )
    registry.register(
        ToolSpec(
            "library.organize",
            "Propose sections and source filings as one reviewable batch.",
            organize_tool.ORGANIZE_SCHEMA,
            frozenset({Reach.LIBRARY_WRITE}),
            lambda ctx, args: organize_tool.propose_organize(ctx, **args),
            "stage",
        )
    )
    if context.attached_folder_ids:
        registry.register(
            ToolSpec(
                "folder.export",
                "Propose a no-overwrite export to an attached folder.",
                schema({"folder_id": string, "files": files}, "folder_id", "files"),
                frozenset({Reach.FOLDER_WRITE}),
                lambda ctx, args: folders_tool.stage_folder_export(ctx, **args),
                "stage",
            )
        )
    if context.sessions:
        commands_tool.register_tools(context, registry)
        mcp_client.register_tools(context, registry)
    return registry


RESUME_KINDS = frozenset({
    "packages_lookup", "packages", "web_url", "web_search", "command", "mcp_call",
})


def _resume(context, approval):
    from gunther.tools import commands_tool, mcp_client, python_tool, web_tool

    kind, run_id = approval.kind, approval.run_id
    payload = json.loads(approval.payload_json)
    try:
        if context.stop_event and context.stop_event.is_set():
            raise ValueError("Stopped")
        if kind in {"packages", "packages_lookup"}:
            return python_tool.continue_packages(context, run_id, kind, payload)
        if kind == "web_url":
            if not context.use_web:
                raise ValueError("Web access is disabled")
            return web_tool.fetch_web(context, payload["url"], run_id=run_id)
        if kind == "command":
            return commands_tool.run_registered_command(context, run_id, payload)
        if kind == "mcp_call":
            return mcp_client.execute(context, run_id, payload)
        raise ValueError("This approval does not resume a turn")
    except Exception as exc:
        return python_tool.fail_run(context, run_id, exc)


def approved_result(context: ToolContext, card: dict) -> ToolResult:
    """Claim a paused step once inside AnswerRun, or return the committed result."""
    from gunther.actions_store import canonical_digest
    from gunther.tools.python_tool import result_from_run
    from gunther.tools.web_tool import load_page, web_result

    store = context.storage()
    dispatch = False
    with session_scope(context.sessions) as db:
        if db.get_bind().dialect.name == "sqlite":
            db.connection().exec_driver_sql("BEGIN IMMEDIATE")
        approval = store.get_approval(db, card["id"])
        if (
            not approval
            or approval.status not in {"approved", "consumed"}
            or approval.kind not in RESUME_KINDS
            or approval.kind != card["kind"]
            or approval.run_id != card["runId"]
            or approval.knowledge_base_id != context.knowledge_base_id
            or approval.session_id != context.session_id
            or approval.payload_digest != canonical_digest(card["payload"])
            or approval.payload_digest != canonical_digest(json.loads(approval.payload_json))
        ):
            raise ValueError("The reviewed action is unavailable")
        run = store.get_run(db, approval.run_id) if approval.run_id else None
        if (
            not run
            or run.session_id != context.session_id
            or run.knowledge_base_id != context.knowledge_base_id
            or (run.message_id and run.message_id != context.message_id)
        ):
            raise ValueError("No result recorded for this approval")
        if run.status == "paused" and approval.kind == "packages_lookup":
            for row in store.list_pending_approvals(db, session_id=context.session_id):
                if row.kind == "packages" and row.run_id == run.id:
                    return ToolResult(pending_approval=approval_card(row), note=row.title)
        if run.status == "paused" and approval.status == "approved":
            # Persist the claim before releasing the DB for a subprocess or
            # network call. A retry cannot repeat an outbound write.
            dispatch = bool(db.scalar(
                update(ToolApproval).where(
                    ToolApproval.id == approval.id, ToolApproval.status == "approved",
                    ToolApproval.payload_digest == approval.payload_digest,
                ).values(status="consumed").returning(ToolApproval.id)
            ))
        if not dispatch and run.status in {"paused", "running"}:
            raise ValueError("The approved action is still running")
    context.run_ids.add(run.id)
    if dispatch:
        return _resume(context, approval)
    if run.origin_kind in {"web", "mcp"}:
        context.tainted_by_external = True
    if run.origin_kind == "web" and run.status == "completed":
        return web_result(json.loads(run.receipt_json), load_page(context.runs_dir, run))
    if run.origin_kind == "mcp":
        from gunther.tools.mcp_client import mcp_result

        return mcp_result(run)
    return result_from_run(run)
