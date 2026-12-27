"""Settings-defined, typed command templates for the confined runner."""

import hashlib
import json
import os
from pathlib import Path, PurePosixPath

from gunther.database import session_scope
from gunther.models import RegisteredCommand
from gunther.tools.python_tool import fail_run, finish_run, guest_directory, snapshot_inputs
from gunther.tools.registry import Reach, ToolSpec, schema, validate_args
from gunther.tools.staging import MAX_ORIGINAL, put, safe_name, verified_bytes

_SLOT_TYPES = {"string", "number", "input_file", "output_file"}


def _argument(value):
    if (
        not isinstance(value, str)
        or not value
        or any(c in value for c in "\0\r\n;&|\x60$><*?[]{}()!\"'\\")
    ):
        raise ValueError("Command arguments cannot contain shell metacharacters")
    return value


def _template(slots):
    fields = {}
    for slot in slots:
        kind = slot.get("type")
        if kind == "literal" and set(slot) == {"type", "value"}:
            _argument(slot["value"])
        elif kind in _SLOT_TYPES and set(slot) == {"type", "name"}:
            name = slot["name"]
            if not isinstance(name, str) or not name.isidentifier() or name in fields:
                raise ValueError("Each argument requires a unique slot name")
            fields[name] = (
                {"type": "number"} if kind == "number" else {"type": "string", "minLength": 1}
            )
        else:
            raise ValueError("Expected a typed argument slot or literal")
    return schema(fields, *fields)


def _executable(path, expected=None):
    executable = Path(path)
    if not executable.is_absolute() or not os.access(executable, os.X_OK):
        raise ValueError("Select an absolute path to an executable")
    return verified_bytes(executable, limit=MAX_ORIGINAL, expected=expected)


def register_command(
    session,
    store,
    *,
    name,
    executable_path,
    argv_template,
    description="",
    allow_write_export=False,
):
    _template(argv_template)
    data = _executable(executable_path)
    return store.add_command(
        session,
        name=name,
        description=description,
        executable_path=executable_path,
        executable_sha256=hashlib.sha256(data).hexdigest(),
        argv_template=argv_template,
        allow_write_export=allow_write_export,
    )


def _argv(command, args, pins):
    slots = json.loads(command.argv_template_json)
    validate_args(_template(slots), args)
    argv = []
    for slot in slots:
        kind = slot["type"]
        value = slot["value"] if kind == "literal" else str(args[slot["name"]])
        _argument(value)
        if kind == "input_file":
            name = value.removeprefix("inputs/")
            if name not in pins or PurePosixPath(name).is_absolute() or ".." in name.split("/"):
                raise ValueError("Choose a staged input")
            value = f"inputs/{name}"
        elif kind == "output_file":
            value = "outputs/" + safe_name(value.removeprefix("outputs/"))
        elif kind == "string" and (value.startswith("-") or "/" in value):
            raise ValueError("Use typed file arguments and fixed literal flags")
        argv.append(value)
    return argv


def _propose(ctx, command_id, args):
    with session_scope(ctx.sessions) as session:
        command = session.get(RegisteredCommand, command_id)
        if not command:
            raise ValueError("Command was removed")
    _executable(command.executable_path, command.executable_sha256)
    run_id = ctx.begin_run(command.name, "command")
    try:
        manifest, pins = snapshot_inputs(ctx, run_id)
        payload = {
            "command_id": command_id,
            "allow_write_export": command.allow_write_export,
            "executable": command.executable_path,
            "sha256": command.executable_sha256,
            "argv": _argv(command, args, pins),
            "arguments": args,
            "input_hashes": pins,
        }
        ctx.update_run(run_id, status="paused", args=payload, input_manifest=manifest)
        return ctx.approval("command", f"Run {command.name}?", payload, run_id=run_id)
    except Exception as exc:
        return fail_run(ctx, run_id, exc)


def run_registered_command(ctx, run_id, payload):
    from gunther.actions_runtime import RunnerSpec

    with session_scope(ctx.sessions) as session:
        command = session.get(RegisteredCommand, payload["command_id"])
        run = ctx.storage().get_run(session, run_id)
        if (
            not command
            or not run
            or run.status != "paused"
            or run.session_id != ctx.session_id
            or json.loads(run.args_json) != payload
            or command.executable_path != payload["executable"]
            or command.executable_sha256 != payload["sha256"]
            or command.allow_write_export != payload["allow_write_export"]
            or _argv(command, payload["arguments"], payload["input_hashes"]) != payload["argv"]
        ):
            raise ValueError("The registered command changed since approval")
    binary = _executable(command.executable_path, command.executable_sha256)
    ctx.update_run(run_id, status="running")
    with guest_directory(ctx, run_id, payload["input_hashes"]) as (work, inputs):
        # Launch exactly the bytes read from the verified handle. A subsequent
        # replacement at the registered path cannot change this invocation.
        executable = work.parent / "command" / safe_name(Path(command.executable_path).name)
        put(executable, binary)
        executable.chmod(0o500)
        spec = RunnerSpec(
            executable=str(executable),
            args=tuple(payload["argv"]),
            work_dir=str(work),
            runtime_dirs=(str(executable.parent),),
            input_dirs=(str(inputs),),
            allow_network=False,
        )
        outcome = ctx.manager().run_confined(spec, stop_event=ctx.stop_event)
        return finish_run(
            ctx,
            run_id,
            work,
            outcome,
            tool_name=command.name,
            command_id=command.id,
            allow_write_export=command.allow_write_export,
            executable_sha256=payload["sha256"],
            argv=payload["argv"],
        )


def register_tools(ctx, registry):
    with session_scope(ctx.sessions) as session:
        for command in ctx.storage().list_commands(session):
            registry.register(
                ToolSpec(
                    "command." + command.id,
                    f"{command.name}: {command.description}",
                    _template(json.loads(command.argv_template_json)),
                    frozenset({Reach.COMMAND, Reach.WORKBENCH}),
                    lambda context, args, key=command.id: _propose(context, key, args),
                )
            )
