"""Short-lived MCP sessions with pinned destinations and tool definitions."""

from __future__ import annotations

import hashlib
import json
import os
import queue
import re
import signal
import tempfile
import threading
import time
from contextlib import contextmanager, suppress
from pathlib import Path
from urllib.parse import urlsplit

import httpx
from sqlalchemy import select

from gunther.actions_store import canonical_digest
from gunther.database import session_scope
from gunther.models import McpServerConfig, ToolRun, utc_now
from gunther.schemas import McpTestOut, ToolDeliverableOut
from gunther.tools.python_tool import result_from_run
from gunther.tools.registry import Reach, ToolResult, ToolSpec, check_schema_limits, validate_args
from gunther.web_capture import (
    PublicWebUrlPolicy,
    SystemWebResolver,
    normalize_web_url,
    system_proxy_for,
)

_PROTOCOL = "2025-06-18"
# MCP carries small structured results and preview text. Binary bulk transfer
# belongs to the file staging path with its own limits.
_MAX_BYTES = 4 * 1024 * 1024
_TIMEOUT = 30


def _env_key(key):
    if not isinstance(key, str) or not re.fullmatch(r"[A-Za-z_][A-Za-z_0-9]*", key):
        raise ValueError("Invalid server environment key")
    upper = key.upper()
    if (
        upper.startswith(("GUNTHER", "PYTHON", "DYLD_", "LD_", "_MEI", "_PYI"))
        or upper.endswith(("_API_KEY", "_SECRET", "_PASSWORD"))
        or upper in {"HOME", "PATH", "LIBRARY_ROOT", "AUTH_TOKEN", "API_KEY"}
    ):
        raise ValueError("Use a dedicated server environment key")
    return key


def _token_key(mode, policy):
    if mode.startswith("oauth"):
        raise ValueError("OAuth is unavailable until PKCE is supported")
    if mode not in {"none", "bearer"}:
        raise ValueError("Unsupported authorization mode")
    key = policy.get("tokenEnv")
    if key is not None and (
        mode != "bearer" or not isinstance(key, str)
        or not re.fullmatch(r"GUNTHER_MCP_TOKEN_[A-Za-z0-9_]+", key)
    ):
        raise ValueError("Use a dedicated GUNTHER_MCP_TOKEN_ environment variable")
    return key


def command_identity(command):
    """Pin the executable and any file used as the launcher's entry point."""
    executable = Path(command[0])
    if not executable.is_absolute() or not os.access(executable, os.X_OK):
        raise ValueError("Select an absolute executable path")

    def digest(path):
        if not path.is_file():
            raise ValueError("The registered MCP program is unavailable")
        with path.open("rb") as stream:
            return hashlib.file_digest(stream, "sha256").hexdigest()

    pins = {"executableSha256": digest(executable)}
    entry = next((Path(arg) for arg in command[1:] if not arg.startswith("-")), None)
    if entry and entry.is_absolute() and entry.is_file():
        pins["entryPointSha256"] = digest(entry)
    return pins


def validate_server(config):
    _token_key(config.auth_mode, config.policy)
    if config.transport == "stdio":
        if not config.command or not Path(config.command[0]).is_absolute() or config.url:
            raise ValueError("Register an absolute executable and argument list")
        if config.auth_mode != "none":
            raise ValueError("Use the environment allowlist for stdio servers")
    else:
        if not config.url or normalize_web_url(config.url).scheme != "https" or config.command:
            raise ValueError("Register a public HTTPS endpoint")
    for key in config.env_keys:
        _env_key(key)
    if any(key in config.policy for key in ("token", "accessToken", "refreshToken", "apiKey")):
        raise ValueError("Use tokenEnv or a credential supplied by the desktop")


def _check_stop(stop_event):
    if stop_event is not None and stop_event.is_set():
        raise InterruptedError("MCP request stopped")


def _frame(raw):
    if len(raw) > _MAX_BYTES:
        raise ValueError("MCP message exceeds byte limit")
    data = json.loads(raw)
    if not isinstance(data, dict) or data.get("jsonrpc") != "2.0":
        raise ValueError("Expected a JSON-RPC 2.0 message")
    return data


def _response(data, request_id):
    if "method" in data:
        if "id" in data:
            # No sampling, roots or elicitation capabilities are advertised.
            raise ValueError("Unsolicited server requests are disabled")
        return None
    if data.get("id") != request_id:
        raise ValueError("Unexpected MCP response ID")
    if "error" in data:
        raise ValueError("MCP server rejected this request")
    if not isinstance(data.get("result"), dict):
        raise ValueError("Malformed MCP result")
    return data["result"]


class _Stdio:
    def __init__(self, process, stop_event):
        self.process = process
        self.stop_event = stop_event

    def send(self, body):
        _check_stop(self.stop_event)
        raw = json.dumps(body, allow_nan=False).encode() + b"\n"
        if len(raw) > _MAX_BYTES:
            raise ValueError("MCP request exceeds byte limit")
        result = queue.Queue(maxsize=1)

        def exchange():
            try:
                self.process.stdin.write(raw)
                self.process.stdin.flush()
                if "id" not in body:
                    result.put(None)
                    return
                remaining = _MAX_BYTES
                while remaining:
                    line = self.process.stdout.readline(remaining + 1)
                    if not line or len(line) > remaining or not line.endswith(b"\n"):
                        raise ValueError("Incomplete or oversized MCP frame")
                    remaining -= len(line)
                    response = _response(_frame(line), body["id"])
                    if response is not None:
                        result.put(response)
                        return
                raise ValueError("MCP response exceeds byte limit")
            except Exception as error:
                result.put(error)

        threading.Thread(target=exchange, daemon=True).start()
        deadline = time.monotonic() + _TIMEOUT
        while True:
            _check_stop(self.stop_event)
            left = deadline - time.monotonic()
            if left <= 0:
                raise TimeoutError("The MCP server did not respond")
            try:
                reply = result.get(timeout=min(left, 0.1))
                break
            except queue.Empty:
                continue
        if isinstance(reply, Exception):
            raise reply
        return reply


@contextmanager
def _process_tree(process):
    if os.name == "posix":
        # RuntimeManager creates a new session. Kill the group even when its
        # leader exited, as descendants may still own the protocol pipes.
        try:
            yield
        finally:
            with suppress(ProcessLookupError):
                os.killpg(process.pid, signal.SIGKILL)
        return

    # Windows has no killpg. Own the process tree before sending initialize.
    import ctypes
    from ctypes.wintypes import BOOL, DWORD, HANDLE, LPCWSTR, LPVOID

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CreateJobObjectW.argtypes = [LPVOID, LPCWSTR]
    kernel.CreateJobObjectW.restype = HANDLE
    kernel.AssignProcessToJobObject.argtypes = [HANDLE, HANDLE]
    kernel.AssignProcessToJobObject.restype = BOOL
    kernel.TerminateJobObject.argtypes = [HANDLE, DWORD]
    kernel.CloseHandle.argtypes = [HANDLE]
    job = kernel.CreateJobObjectW(None, None)
    try:
        if not job or not kernel.AssignProcessToJobObject(job, int(process._handle)):
            raise ctypes.WinError(ctypes.get_last_error())
        yield
    finally:
        if job:
            kernel.TerminateJobObject(job, 1)
            kernel.CloseHandle(job)


@contextmanager
def _stdio(runtime, command, keys, pins, stop_event):
    env = {key: os.environ[key] for key in keys if _env_key(key) in os.environ}
    with tempfile.TemporaryDirectory(prefix="gunther-mcp-") as directory:
        if command_identity(command) != pins:
            raise ValueError("MCP program changed. Register and test the server again.")
        _check_stop(stop_event)
        process = runtime.run_stdio_process(command=command, env_allowlist=env, cwd=Path(directory))
        try:
            with _process_tree(process):
                yield _Stdio(process, stop_event)
        finally:
            if process.poll() is None:
                process.kill()
            process.wait(timeout=3)
            for stream in (process.stdin, process.stdout, process.stderr):
                if stream:
                    stream.close()


class _Http:
    def __init__(self, client, url, token, local_dev, stop_event, *, target=None):
        self.client = client
        self.stop_event = stop_event
        self.headers = {
            "Accept": "application/json, text/event-stream",
            "Accept-Encoding": "identity",
        }
        self.extensions = {}
        parsed = urlsplit(url)
        if local_dev and parsed.hostname in {"127.0.0.1", "::1"} and parsed.scheme == "http":
            self.url = httpx.URL(url)
        else:
            if parsed.scheme != "https":
                raise ValueError("MCP requires a public HTTPS endpoint")
            if target is None:
                target = PublicWebUrlPolicy(SystemWebResolver()).resolve(url)
            if target.via_proxy:
                self.url = httpx.URL(target.url)
            else:
                self.url = httpx.URL(target.url).copy_with(host=target.address)
                self.headers["Host"] = target.host_header
                self.extensions["sni_hostname"] = target.host
        if token:
            self.headers["Authorization"] = f"Bearer {token}"

    def send(self, body):
        _check_stop(self.stop_event)
        start = time.monotonic()
        with self.client.stream(
            "POST", self.url, headers=self.headers, json=body, extensions=self.extensions
        ) as response:
            if not response.is_success:
                raise ValueError(f"MCP HTTP request failed ({response.status_code})")
            if session := response.headers.get("mcp-session-id"):
                if body["method"] != "initialize" and session != self.headers.get("Mcp-Session-Id"):
                    raise ValueError("The server changed the MCP session")
                self.headers["Mcp-Session-Id"] = session
            if "id" not in body:
                return None
            media = response.headers.get("content-type", "").partition(";")[0].strip().lower()
            if (
                media not in {"application/json", "text/event-stream"}
                or response.headers.get("content-encoding", "identity") != "identity"
            ):
                raise ValueError("Unsupported MCP response encoding")
            buffer = bytearray()
            event = []
            remaining = _MAX_BYTES
            for chunk in response.iter_bytes():
                _check_stop(self.stop_event)
                remaining -= len(chunk)
                if remaining < 0 or time.monotonic() - start > _TIMEOUT:
                    raise ValueError("MCP response exceeded its time or byte limit")
                buffer.extend(chunk)
                if media == "text/event-stream":
                    while b"\n" in buffer:
                        line, _, buffer = buffer.partition(b"\n")
                        line = line.rstrip(b"\r")
                        if line.startswith(b"data:"):
                            event.append(line[5:].lstrip())
                        elif not line and event:
                            value = _response(_frame(b"\n".join(event)), body["id"])
                            event = []
                            if value is not None:
                                return value
            if media == "application/json":
                value = _response(_frame(buffer), body["id"])
                if value is not None:
                    return value
            raise ValueError("Missing MCP response")


class McpClient:
    def __init__(
        self, *, runtime=None, command=(), env_keys=(), url=None, token=None, local_dev=False,
        pins=None, stop_event=None,
    ):
        self.runtime, self.command, self.keys = runtime, command, env_keys
        self.url, self.token, self.local_dev = url, token, local_dev
        self.pins, self.stop_event = pins, stop_event
        self.schema_drifted = False
        self.schema_digest = None

    @contextmanager
    def connect(self):
        if self.url:
            parsed = urlsplit(self.url)
            local = (
                self.local_dev
                and parsed.hostname in {"127.0.0.1", "::1"}
                and parsed.scheme == "http"
            )
            target = None
            proxy_url = None
            if not local:
                if parsed.scheme != "https":
                    raise ValueError("MCP requires a public HTTPS endpoint")
                target = PublicWebUrlPolicy(SystemWebResolver()).resolve(self.url)
                if target.via_proxy:
                    proxy_url = system_proxy_for(target.scheme, target.host)
                    if not proxy_url:
                        raise ValueError("The configured system proxy is unavailable")
            with httpx.Client(
                proxy=proxy_url,
                trust_env=False,
                follow_redirects=False,
                timeout=_TIMEOUT,
            ) as client:
                yield _Http(
                    client, self.url, self.token, self.local_dev, self.stop_event, target=target,
                )
        else:
            with _stdio(
                self.runtime, self.command, self.keys, self.pins, self.stop_event
            ) as connection:
                yield connection

    def _discover(self, transport, pin):
        def request(number, method, params):
            return transport.send(
                {"jsonrpc": "2.0", "id": number, "method": method, "params": params}
            )

        init = request(
            1,
            "initialize",
            {
                "protocolVersion": _PROTOCOL,
                "capabilities": {},
                "clientInfo": {"name": "Gunther", "version": "2"},
            },
        )
        version = init.get("protocolVersion")
        if version not in {_PROTOCOL, "2025-03-26", "2024-11-05", "2025-11-25"}:
            raise ValueError("Unsupported MCP protocol version")
        if isinstance(transport, _Http):
            transport.headers["MCP-Protocol-Version"] = version
        transport.send({"jsonrpc": "2.0", "method": "notifications/initialized"})
        tools, names, params, n = [], set(), {}, 2
        remaining = _MAX_BYTES
        while True:
            page = request(n, "tools/list", params)
            remaining -= len(json.dumps(page).encode())
            if remaining < 0 or n > 100 or not isinstance(page.get("tools"), list):
                raise ValueError("Invalid or excessive MCP tools list")
            for tool in page["tools"]:
                name = tool.get("name") if isinstance(tool, dict) else None
                if (
                    not isinstance(name, str)
                    or not name
                    or name in names
                    or not isinstance(tool.get("inputSchema"), dict)
                    or not isinstance(tool.get("annotations", {}), dict)
                ):
                    raise ValueError("Invalid MCP tool definition")
                check_schema_limits(tool["inputSchema"])
                names.add(name)
                tools.append(tool)
            n += 1
            if not (cursor := page.get("nextCursor")):
                break
            params = {"cursor": cursor}
        self.schema_digest = canonical_digest(tools)
        self.schema_drifted = bool(pin and pin != self.schema_digest)
        return tools, n

    def test(self, pinned_schema_digest=None):
        with self.connect() as transport:
            tools, _ = self._discover(transport, pinned_schema_digest)
        return McpTestOut(
            ok=not self.schema_drifted,
            tools=tools,
            schema_digest=self.schema_digest,
            schema_drifted=self.schema_drifted,
            detail="Review changed tool definitions" if self.schema_drifted else "",
        )

    def call(self, name, arguments, *, pinned_schema_digest, before_send):
        with self.connect() as transport:
            tools, number = self._discover(transport, pinned_schema_digest)
            if not pinned_schema_digest or self.schema_drifted:
                raise ValueError("MCP schema changed. Review it in Settings before running tools.")
            spec = next((tool for tool in tools if tool["name"] == name), None)
            if not spec:
                raise ValueError("Unknown MCP tool")
            validate_args(spec["inputSchema"], arguments)
            before_send()
            return transport.send(
                {
                    "jsonrpc": "2.0",
                    "id": number,
                    "method": "tools/call",
                    "params": {"name": name, "arguments": arguments},
                }
            )


def server_client(ctx, row):
    policy = json.loads(row.policy_json)
    key = _token_key(row.auth_mode, policy)
    if row.id in ctx.mcp_clients:
        return ctx.mcp_clients[row.id]
    token = None
    if row.auth_mode != "none":
        token = ctx.mcp_tokens.get(row.id)
        if not token and key:
            token = os.environ.get(key)
        if not token:
            raise ValueError("Configure the server's bearer token")
    return McpClient(
        runtime=ctx.manager(),
        command=json.loads(row.command_json),
        env_keys=json.loads(row.env_keys_json),
        url=row.url,
        token=token,
        pins={k: policy[k] for k in ("executableSha256", "entryPointSha256") if k in policy},
        stop_event=ctx.stop_event,
    )


def _config_digest(row):
    return canonical_digest(
        [
            row.id,
            row.transport,
            row.command_json,
            row.url,
            row.env_keys_json,
            row.enabled,
            row.auth_mode,
            row.pinned_schema_digest,
            row.policy_json,
        ]
    )


def _tools(row, policy):
    tools = policy.get("tools", [])
    if (
        not row.enabled
        or policy.get("schemaDrifted")
        or canonical_digest(tools) != row.pinned_schema_digest
    ):
        return []
    return tools


def _write(server, spec, policy):
    return not (
        spec.get("annotations", {}).get("readOnlyHint") is True
        and policy.get("trustedReadSchemaDigest") == server.pinned_schema_digest
        and spec["name"] in policy.get("trustedReadTools", [])
    )


def _propose(ctx, server, spec, write, args):
    payload = {
        "server_id": server.id,
        "server": server.name,
        "destination": server.url or json.loads(server.command_json),
        "configuration": _config_digest(server),
        "name": spec["name"],
        "arguments": args,
        "write": write,
        "schema_digest": server.pinned_schema_digest,
    }
    from gunther.tools.registry import decide_approval

    run_id = ctx.begin_run(f"{server.name}.{spec['name']}"[:160], "mcp", args=payload)
    decision = decide_approval(
        "mcp_call",
        mode=ctx.approval_mode,
        clean=not ctx.tainted_by_external,
        is_write=write,
        paired=ctx.is_paired_device,
    )
    if decision == "deny":
        ctx.update_run(run_id, status="stopped")
        return ToolResult(error="MCP approvals require the desktop.")
    if decision == "review":
        ctx.update_run(run_id, status="paused")
        return ctx.approval(
            "mcp_call", f"Send this request to {server.name}?", payload, run_id=run_id
        )
    return execute(ctx, run_id, payload)


def mcp_result(run):
    """Present the committed receipt on both direct calls and approval resumes."""
    result = result_from_run(run)
    if run.status != "completed":
        return result
    args = json.loads(run.args_json)
    # A receipt is inline metadata, never a downloadable or exportable output.
    card = ToolDeliverableOut(
        run_id=run.id,
        name=f"{run.tool_name} receipt",
        media_type="application/json",
        size_bytes=len(run.receipt_json.encode()),
        sha256=canonical_digest(result.receipt),
        download_url="",
        preview={
            "kind": "mcp_receipt",
            "server": args["server"],
            "tool": args["name"],
            "summary": "Write completed." if result.receipt["write"] else "Read completed.",
            "receipt": result.receipt,
        },
    )
    result.files.append(card.model_dump(mode="json", by_alias=True))
    return result


_UNCERTAIN = "Write outcome is uncertain. Check the destination before retrying."


def reconcile_abandoned_intents(session, store):
    """At desktop startup there are no live senders. Never resend a lost write."""
    abandoned = session.scalars(
        select(ToolRun).where(
            ToolRun.status == "running", ToolRun.origin_kind.in_(("mcp", "folder"))
        )
    )
    count = 0
    for run in abandoned:
        receipt = json.loads(run.receipt_json)
        intent = receipt.get("intent") or json.loads(run.args_json)
        if not (
            intent.get("write") is True or receipt.get("write") is True
            or run.tool_name == "folder.export"
        ):
            continue
        store.update_run(
            session, run.id, status="uncertain", stderr_excerpt=_UNCERTAIN,
            receipt={**receipt, "run_id": run.id, "status": "uncertain", "write": True},
        )
        count += 1
    return count


def execute(ctx, run_id, payload):
    sent = False
    client = None
    write = payload["write"]

    def before_send():
        nonlocal sent
        _check_stop(ctx.stop_event)
        with session_scope(ctx.sessions) as session:
            if session.get_bind().dialect.name == "sqlite":
                session.connection().exec_driver_sql("BEGIN IMMEDIATE")
            current = session.get(McpServerConfig, payload["server_id"])
            if (
                not current or not current.enabled
                or current.id not in ctx.enabled_mcp_server_ids
                or _config_digest(current) != payload["configuration"]
            ):
                raise ValueError("MCP permission changed during discovery")
            ctx.storage().update_run(
                session, run_id, status="running",
                receipt={"run_id": run_id, "intent": payload, "write": write},
            )
        _check_stop(ctx.stop_event)
        sent = True

    try:
        _check_stop(ctx.stop_event)
        with session_scope(ctx.sessions) as session:
            server = session.get(McpServerConfig, payload["server_id"])
            run = ctx.storage().get_run(session, run_id)
            if (
                not server
                or server.id not in ctx.enabled_mcp_server_ids
                or not run
                or run.session_id != ctx.session_id
                or json.loads(run.args_json) != payload
                or _config_digest(server) != payload["configuration"]
            ):
                raise ValueError("MCP server registration changed")
            policy = json.loads(server.policy_json)
            spec = next(
                (t for t in _tools(server, policy) if t["name"] == payload["name"]), None
            )
            if not spec or _write(server, spec, policy) != write:
                raise ValueError("MCP tool is disabled pending schema review")
        client = server_client(ctx, server)
        ctx.tainted_by_external = True
        result = client.call(
            payload["name"],
            payload["arguments"],
            pinned_schema_digest=payload["schema_digest"],
            before_send=before_send,
        )
        text = json.dumps(result, ensure_ascii=False, allow_nan=False)[:16000]
        failed = bool(result.get("isError"))
        receipt = {
            "run_id": run_id,
            "tool_name": run.tool_name,
            "write": write,
            "result_sha256": canonical_digest(result),
            "status": "failed" if failed else "completed",
        }
        ctx.update_run(
            run_id,
            status=receipt["status"],
            stdout_excerpt=text,
            receipt=receipt,
            stderr_excerpt="MCP tool reported an error" if failed else "",
        )
        with session_scope(ctx.sessions) as session:
            return mcp_result(ctx.storage().get_run(session, run_id))
    except Exception as exc:
        stopped = ctx.stop_event and ctx.stop_event.is_set()
        status = "uncertain" if write and sent else "stopped" if stopped else "failed"
        message = _UNCERTAIN if status == "uncertain" else str(exc)[:500]
        receipt = {"run_id": run_id, "status": status, "write": write}
        ctx.update_run(run_id, status=status, stderr_excerpt=message, receipt=receipt)
        if client and getattr(client, "schema_drifted", False):
            with session_scope(ctx.sessions) as session:
                row = session.get(McpServerConfig, payload["server_id"])
                if row and _config_digest(row) == payload["configuration"]:
                    policy = json.loads(row.policy_json)
                    policy.pop("trustedReadSchemaDigest", None)
                    policy.pop("trustedReadTools", None)
                    row.policy_json = json.dumps({**policy, "schemaDrifted": True})
                    row.last_checked_at = utc_now()
        return ToolResult(error=message, receipt=receipt)


def register_tools(ctx, registry):
    with session_scope(ctx.sessions) as session:
        for row in ctx.storage().list_mcp_servers(session):
            if row.id not in ctx.enabled_mcp_server_ids:
                continue
            policy = json.loads(row.policy_json)
            for tool in _tools(row, policy):
                check_schema_limits(tool["inputSchema"])
                reach = {Reach.SERVER}
                write = _write(row, tool, policy)
                if write:
                    reach.add(Reach.EXTERNAL_WRITE)
                registry.register(
                    ToolSpec(
                        f"mcp.{row.id}.{tool['name']}",
                        str(tool.get("description") or tool["name"])[:1000],
                        tool["inputSchema"],
                        frozenset(reach),
                        lambda ctx, args, s=row, t=tool, w=write: _propose(ctx, s, t, w, args),
                        "mcp",
                    )
                )
