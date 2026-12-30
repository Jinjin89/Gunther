"""Confined workbench execution, reproducible recipes and Library proposals."""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import subprocess
import sys
import sysconfig
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import asdict
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

from packaging.requirements import Requirement
from packaging.utils import canonicalize_name
from sqlalchemy import select
from sqlalchemy.orm import Session

from gunther.actions_runtime import redact_host_paths
from gunther.actions_store import canonical_digest, parse_source_origin
from gunther.ask_transcript import TranscriptDeps
from gunther.database import session_scope
from gunther.evidence import Evidence
from gunther.models import Asset, ContentBlock, Source, SourceIndexHead, SourceRevision, TopicNode
from gunther.schemas import ReproduceResultOut
from gunther.tools.deliverables import (
    MAX_OUTPUTS,
    MAX_TOTAL,
    compare_outputs,
    inspect_outputs,
    output_card,
    read_output,
)
from gunther.tools.folders_tool import snapshot_folders
from gunther.tools.registry import ToolContext, ToolResult
from gunther.tools.staging import (
    MAX_ORIGINAL,
    _live_inputs,
    copy_inputs,
    put,
    safe_name,
    stage_library_inputs,
    verified_bytes,
)
from gunther.tools.web_tool import load_page
from gunther.web_capture import normalize_web_url, publish_staged_web_page

logger = logging.getLogger(__name__)

# Pin uv's default index so both approval stages describe the actual lookup.
_PACKAGE_INDEX_URL = "https://pypi.org/simple"

# Guest-reported activity is useful for diagnostics only. Security and integrity
# checks always happen in the parent, outside this interpreter.
_AUDIT = """
import sys, os, json
_root = os.path.realpath("inputs")
_log = open("reads.jsonl", "x", encoding="utf-8", buffering=1)
_seen = set()
def _opened(event, args):
    if event != "open" or not isinstance(args[0], (str,bytes)):
        return
    path = os.path.realpath(os.fsdecode(args[0]))
    if path.startswith(_root + os.sep) and path not in _seen:
        _seen.add(path)
        print(json.dumps(os.path.relpath(path, _root).replace(os.sep, "/")), file=_log)
sys.addaudithook(_opened)
"""


def _sha(text):
    return hashlib.sha256(text.encode()).hexdigest()


def _extras(packages):
    from gunther.actions_runtime import STARTER_PACKAGES

    names = {canonicalize_name(name) for name in STARTER_PACKAGES}
    extras = set()
    for requested in packages:
        requirement = Requirement(requested)
        if requirement.url or requirement.marker or requirement.extras:
            raise ValueError("Choose a package name or a version constraint from the registry")
        name = canonicalize_name(requirement.name)
        if name not in names or requirement.specifier:
            extras.add(name + str(requirement.specifier))
    return sorted(extras)


def _approved_plan(ctx, packages, lock_hash=None):
    from gunther.actions_runtime import ResolvedPackagePlan

    if not packages:
        return None
    with session_scope(ctx.sessions) as session:
        for row in ctx.storage().list_approved_locks(session):
            if (
                (not lock_hash or lock_hash == row.lock_hash)
                and sorted(json.loads(row.packages_json)) == sorted(packages)
                and row.target_platform == sysconfig.get_platform()
                and row.python_version == "3.12"
            ):
                return ResolvedPackagePlan(
                    packages=tuple(packages),
                    lock_hash=row.lock_hash,
                    lock_text=row.lock_text,
                    wheel_hashes=json.loads(row.wheel_hashes_json),
                    resolved_versions=dict(
                        line.split(" --hash=", 1)[0].split("==", 1)
                        for line in row.lock_text.splitlines()
                        if line and not line.startswith("#")
                    ),
                )
    if lock_hash:
        raise ValueError("The pinned package lock is unavailable on this system")
    return None


_VISIBLE_INPUTS: ContextVar[TranscriptDeps | None] = ContextVar(
    "ask_tool_inputs", default=None,
)


@contextmanager
def producing_turn(visible: TranscriptDeps) -> Iterator[None]:
    """Bind the model's eligible inputs to server staging, outside model-supplied args."""
    token = _VISIBLE_INPUTS.set(visible)
    try:
        yield
    finally:
        _VISIBLE_INPUTS.reset(token)


def _producer_deps() -> dict | None:
    visible = _VISIBLE_INPUTS.get()
    if visible and (visible.source_ids or visible.block_ids):
        return visible.as_payload()
    return None


def _library_pins(
    ctx: ToolContext, db: Session, keys: set[str], *, prompt: TranscriptDeps | None = None,
) -> dict:
    """Scope, live membership, revision and content must all agree before a handoff."""
    staged = keys
    prompt = prompt or TranscriptDeps()
    keys = staged.union(prompt.source_ids)
    if not keys:
        if prompt.block_ids:
            raise ValueError("The script's source passages have no eligible reading.")
        return {
            "source_ids": [], "revision_ids": {}, "content_hashes": {}, "block_ids": [],
        }
    allowed = ctx.allowed_source_ids
    if allowed is not None and not staged.issubset(allowed):
        raise ValueError("An artifact's library input is outside the selected sources.")
    if allowed is None and ctx.pinned_revisions is None and not keys.issubset(ctx.source_ids):
        raise ValueError("Select the library readings behind this artifact.")
    if allowed is not None and (passage_only := keys.difference(allowed)):
        # Passage scopes expose pinned fragments without granting whole-document staging.
        visible = _VISIBLE_INPUTS.get()
        if (
            allowed or not visible or not passage_only <= visible.source_ids
            or not prompt.block_ids <= visible.block_ids
        ):
            raise ValueError("The artifact depends on passages outside the current selection.")
    _live_inputs(db, keys, ctx.knowledge_base_id, ctx.allowed_knowledge_base_ids)
    pins = {
        source: (revision, digest)
        for source, revision, digest in db.execute(
            select(Source.id, SourceIndexHead.revision_id, Source.content_hash)
            .join(SourceIndexHead, SourceIndexHead.source_id == Source.id)
            .join(SourceRevision, SourceRevision.id == SourceIndexHead.revision_id)
            .where(
                Source.id.in_(keys), Source.trashed_at.is_(None),
                SourceRevision.source_id == Source.id,
            )
        )
    }
    if pins.keys() != keys or (ctx.pinned_revisions is not None and any(
        ctx.pinned_revisions.get(source) != pin for source, pin in pins.items()
        if source in staged or source in ctx.pinned_revisions
    )):
        raise ValueError("An artifact's source or pinned revision is no longer eligible.")
    revisions = {source: pin[0] for source, pin in pins.items()}
    hashes = {source: pin[1] for source, pin in pins.items()}
    if any(revisions.get(key) != revision for key, revision in prompt.revisions.items()):
        raise ValueError("A reading behind the script has been replaced.")
    # A staged document grants the guest every block. For model-only inputs retain the
    # exact exposed passages, including figures and indirectly observed outputs.
    blocks = set(db.scalars(select(ContentBlock.id).where(
        ContentBlock.revision_id.in_([revisions[key] for key in staged]),
    ))) if staged else set()
    if prompt.block_ids:
        matched = set(db.scalars(select(ContentBlock.id).where(
            ContentBlock.id.in_(prompt.block_ids),
            ContentBlock.revision_id.in_(revisions.values()),
        )))
        if matched != prompt.block_ids:
            raise ValueError("A passage behind the script is no longer eligible.")
        blocks.update(matched)
    result = {
        "source_ids": sorted(keys), "revision_ids": revisions, "content_hashes": hashes,
        "block_ids": sorted(blocks),
    }
    if keys != staged:
        result["staged_source_ids"] = sorted(staged)
    return result


def _validated_deps(ctx: ToolContext, db: Session, deps: object) -> dict:
    if (
        not isinstance(deps, dict) or not isinstance(deps.get("source_ids"), list)
        or not all(isinstance(key, str) and key for key in deps["source_ids"])
    ):
        raise ValueError("This artifact has no traceable input dependencies. Recreate it first.")
    keys = set(deps["source_ids"])
    staged = set(deps.get("staged_source_ids", keys))
    prompt = TranscriptDeps(
        source_ids=frozenset(keys - staged), revisions=deps.get("revision_ids", {}),
        block_ids=frozenset(deps.get("block_ids", ())),
    )
    expected = _library_pins(ctx, db, staged, prompt=prompt)
    if deps != expected:
        raise ValueError("The original artifact inputs changed or are no longer eligible.")
    return expected


def _input_deps(
    ctx: ToolContext, manifest: Sequence[dict], *, producer: dict | None = None,
) -> dict:
    """Pin the producing turn, staged files and each parent artifact's full closure."""
    keys: set[str] = set()
    prompt = TranscriptDeps.from_payload(producer) if producer else TranscriptDeps()
    with session_scope(ctx.sessions) as db:
        for item in manifest:
            # Older saved runs stored the turn pins in a synthetic manifest row.
            if captured := item.get("producer"):
                prompt = prompt.merge(TranscriptDeps.from_payload(captured))
            if source := item.get("source_id"):
                keys.add(source)
            if "artifact_id" in item:
                parent = _validated_deps(ctx, db, item.get("input_deps"))
                keys.update(parent.get("staged_source_ids", parent["source_ids"]))
                prompt = prompt.merge(TranscriptDeps(
                    source_ids=frozenset(parent["source_ids"]), revisions=parent["revision_ids"],
                    block_ids=frozenset(parent["block_ids"]),
                ))
        deps = _library_pins(ctx, db, keys, prompt=prompt)
        for item in manifest:
            if (source := item.get("source_id")) and (
                deps["revision_ids"][source] != item["revision_id"]
                or deps["content_hashes"][source] != item["content_hash"]
            ):
                raise ValueError("A staged input no longer matches its pinned revision.")
    return deps


def _stage_artifacts(
    ctx: ToolContext, frozen: Path, artifact_ids: list[str] | None,
) -> list[dict]:
    """Pin the reviewed bytes in this run alone, before a possible package pause."""
    if artifact_ids is None or artifact_ids == []:
        return []
    if not isinstance(artifact_ids, list) or len(artifact_ids) > MAX_OUTPUTS:
        raise ValueError(f"Select at most {MAX_OUTPUTS} inspected outputs")
    inputs = []
    names: set[str] = set()
    remaining = MAX_TOTAL
    with session_scope(ctx.sessions) as db:
        for artifact_id in artifact_ids:
            if not isinstance(artifact_id, str) or artifact_id.count(":") != 1:
                raise ValueError("Expected an artifact ID in run_id:filename form")
            owner, name = map(safe_name, artifact_id.split(":"))
            if name.casefold() in names:
                raise ValueError("Choose artifacts with distinct file names")
            names.add(name.casefold())
            run = ctx.require_run(db, owner)
            card = output_card(run, name)
            if (
                run.tool_name != "run_python" or run.origin_kind != "python"
                or card.get("artifact_id") != artifact_id
            ):
                raise ValueError("The selected file has no verified artifact ID")
            receipt = json.loads(run.receipt_json or "{}")
            if receipt.get("run_id") != owner or receipt.get("status") != "completed":
                raise ValueError("The original artifact has no matching completed receipt.")
            deps = _validated_deps(ctx, db, receipt.get("input_deps"))
            data = read_output(run, ctx.runs_dir, name)
            remaining -= len(data)
            if remaining < 0 or len(data) != card["sizeBytes"]:
                raise ValueError("The artifact size changed or exceeds the combined output limit")
            path = "artifacts/" + name
            digest = put(frozen / path, data)
            inputs.append({
                "artifact_id": artifact_id, "run_id": owner, "name": name,
                "path": path, "sha256": digest, "bytes": len(data), "input_deps": deps,
            })
    return inputs


def snapshot_inputs(ctx, run_id, *, artifact_ids: list[str] | None = None):
    inputs = ctx.work_root / "inputs"
    if not (inputs / "index.json").exists():
        with session_scope(ctx.sessions) as session:
            stage_library_inputs(
                session,
                source_ids=ctx.source_ids,
                knowledge_base_id=ctx.knowledge_base_id,
                work_root=ctx.work_root,
                asset_service=ctx.asset_service,
                pinned_revisions=ctx.pinned_revisions,
                allowed_knowledge_base_ids=ctx.allowed_knowledge_base_ids,
            )
    snapshot_folders(ctx)
    frozen = ctx.runs_dir / run_id / "inputs"
    pins = copy_inputs(inputs, frozen)
    if any(path.startswith("artifacts/") for path in pins):
        raise ValueError("Artifact inputs must come from inspected runs")
    manifest = json.loads(verified_bytes(frozen / "index.json", expected=pins["index.json"]))
    for item in manifest:
        if any(pins.get(path) != sha for path, sha in item["files"].items()):
            raise ValueError("Library input no longer matches its reading")
    for path, digest in pins.items():
        if path.startswith(("web/", "folders/")):
            manifest.append({"path": path, "content_hash": digest})
    for item in _stage_artifacts(ctx, frozen, artifact_ids):
        pins[item["path"]] = item["sha256"]
        manifest.append(item)
    return manifest, pins


def _link_inputs(link: Path, target: Path) -> None:
    root = link.parent.parent
    if target.resolve(strict=True).parent != root or not target.is_dir():
        raise ValueError("Staged inputs must be inside the temporary run directory")
    try:
        link.symlink_to(target, target_is_directory=True)
    except OSError:
        if sys.platform != "win32":
            raise
        # Standard accounts can create junctions without Developer Mode. Pass only the
        # fixed scratch names to cmd, keeping the host's temporary path out of its parser.
        cmd = Path(os.environ["SYSTEMROOT"]) / "System32" / "cmd.exe"
        try:
            subprocess.run(
                [cmd, "/d", "/c", "mklink", "/J", str(link.relative_to(root)), target.name],
                cwd=root, check=True, capture_output=True, stdin=subprocess.DEVNULL,
            )
        except (OSError, subprocess.CalledProcessError) as exc:
            raise RuntimeError("Could not link the staged inputs.") from exc


@contextmanager
def guest_directory(ctx, run_id, pins):
    """Only this disposable working directory is writable by a guest."""
    with TemporaryDirectory(prefix="gunther-work-") as temp:
        root = Path(temp).resolve()
        work = root / "work"
        (work / "outputs").mkdir(parents=True)
        inputs = root / "inputs"
        copy_inputs(ctx.runs_dir / safe_name(run_id) / "inputs", inputs, expected=pins)
        # A scratch-only directory alias gives the code the documented relative
        # path. The files are independent copies under a read-only runner grant.
        link = work / "inputs"
        try:
            _link_inputs(link, inputs)
            yield work, inputs
        finally:
            if link.is_junction():
                link.rmdir()
            elif link.is_symlink():
                link.unlink()


def _read_log(work, pins):
    try:
        lines = verified_bytes(work / "reads.jsonl", limit=1024 * 1024).splitlines()
        return sorted(
            {
                name
                for line in lines
                if isinstance(name := json.loads(line), str)
                and name in pins
                and name != "index.json"
            }
        )
    except (ValueError, OSError, RecursionError):
        return []


def _load_run(ctx, run_id):
    with session_scope(ctx.sessions) as session:
        run = ctx.storage().get_run(session, run_id)
        if (
            not run
            or run.session_id != ctx.session_id
            or run.knowledge_base_id != ctx.knowledge_base_id
        ):
            raise ValueError("Unknown run in this conversation")
        return run


def fail_run(ctx, run_id, exc):
    status = "stopped" if ctx.stop_event and ctx.stop_event.is_set() else "failed"
    detail = redact_host_paths(
        str(exc), ctx.work_root, getattr(ctx.runtime, "runtime_dir", None),
    )[:2000]
    receipt = {"run_id": run_id, "status": status, "stderr_excerpt": detail}
    ctx.update_run(run_id, status=status, stderr_excerpt=detail, receipt=receipt)
    return ToolResult(receipt=receipt, error=detail or "Could not complete the run")


def result_from_run(run):
    receipt = json.loads(run.receipt_json)
    if run.status != "completed":
        return ToolResult(receipt=receipt, error=run.stderr_excerpt or f"Run {run.status}")
    files = json.loads(run.output_manifest_json)
    artifacts = {item["artifact_id"]: item for item in receipt.get("artifacts", [])}
    for card in files:
        if artifact := artifacts.get(card.get("artifact_id")):
            # Keep existing image fingerprints and workbook notices on desktop file cards.
            previous = card.get("preview") or {}
            artifact = {k: v for k, v in artifact.items() if k != "bytes"}
            if artifact["preview"] is None:
                artifact = {k: v for k, v in artifact.items() if k != "preview"}
            elif "formula_count" in previous:
                artifact = {
                    **artifact,
                    "preview": {
                        **artifact["preview"],
                        "formula_count": previous["formula_count"],
                        "formula_notice": previous.get("formula_notice"),
                    },
                }
            card.update(artifact)
    summary = run.stdout_excerpt
    if files:
        summary += "\n" + "\n".join(f"{file['name']} ({file['sizeBytes']} bytes)" for file in files)
    label = "Computed" if run.origin_kind == "python" else f"From {run.tool_name}"
    warnings = tuple(
        w if isinstance(w, dict) else {"message": str(w)}
        for w in receipt.get("extraction_warnings", ())
    )
    ungrounded = receipt.get("ungrounded_script", False)
    note = (
        "No staged input reads were observed. Check the script before relying on its results."
        if ungrounded
        else "Completed"
    )
    return ToolResult(
        receipt=receipt,
        files=files,
        note=note,
        evidence=[
            Evidence(
                kind="run",
                title=run.tool_name,
                text=summary.strip() or note,
                run_id=run.id,
                tool_name=run.tool_name,
                epistemic_label=label,
                extraction_warnings=warnings,
            )
        ],
    )


# Bound the persisted observation even when the guest emits an unbounded stream.
STDOUT_EXCERPT_CHARS = 16_000


def _run_error(outcome, stderr: str) -> str:
    """Only a guest command failure has a traceback suitable for the model."""
    if outcome.error == "memory_limit":
        return "The script exceeded the memory limit."
    if outcome.error == "timeout" or outcome.timed_out:
        return "The script timed out."
    if outcome.error == "cancelled":
        return "The run was stopped."
    if outcome.error == "invalid_arguments":
        detail = getattr(outcome, "containment_detail", "") or outcome.stderr
        logger.warning("Invalid containment request: %s", detail)
        return "The run request was invalid."
    if outcome.error in {"containment_unavailable", "containment_breach", "launch_failed"}:
        stage = getattr(outcome, "failure_stage", None)
        launch = outcome.error == "launch_failed"
        if isinstance(stage, str) and re.fullmatch(r"[A-Za-z0-9_():]+", stage):
            action = "launch" if launch else "check"
            return f"Sandbox {action} failed ({stage})."
        return "The script could not be started." if launch else "The sandbox check failed."
    if outcome.error == "command_failed":
        return stderr or outcome.error
    if outcome.killed:
        return "The run was stopped."
    return "Execution blocked"


def finish_run(ctx, run_id, work, outcome, *, lock_venv: Path | None = None, **extra):
    ok = (
        outcome.ok
        and outcome.canary_ok
        and not outcome.killed
        and not outcome.timed_out
        and outcome.containment_mode != "unavailable"
    )
    files = (
        inspect_outputs(work, export_dir=ctx.runs_dir / run_id / "outputs", run_id=run_id)
        if ok
        else []
    )
    artifacts = []
    verified_cells = []
    for card in files:
        # Only the inspected sample data can prove a value. File metadata is display-only.
        preview = card.pop("artifactPreview", None)
        if preview:
            verified_cells.extend(preview.get("sampleRows", []))
        artifact_id = f"{run_id}:{card['name']}"
        card["artifact_id"] = card["artifactId"] = artifact_id
        artifacts.append({
            "artifact_id": artifact_id, "name": card["name"], "sha256": card["sha256"],
            "bytes": card["sizeBytes"], "preview": preview,
        })
    status = "completed"
    manager = ctx.manager()
    stderr = redact_host_paths(
        outcome.stderr, work, getattr(manager, "runtime_dir", None), venv=lock_venv,
    )[-4000:]
    if not ok:
        stopped = outcome.error == "cancelled" or (
            outcome.killed and not outcome.error and not outcome.timed_out
        )
        status = "stopped" if stopped else "failed"
        stderr = _run_error(outcome, stderr)
    if "input_deps" not in extra:
        run = _load_run(ctx, run_id)
        args = json.loads(run.args_json or "{}")
        manifest = json.loads(run.input_manifest_json or "[]")
        # Approved commands bind their producing turn when the signed action resumes.
        extra["input_deps"] = _input_deps(
            ctx, manifest, producer=args.get("producer_deps") or _producer_deps(),
        )
    excerpt = outcome.stdout[:STDOUT_EXCERPT_CHARS]
    digest = getattr(outcome, "stdout_sha256", "") or _sha(outcome.stdout)
    receipt = {
        "run_id": run_id,
        "status": status,
        "wall_ms": outcome.wall_ms,
        "stdout_excerpt": excerpt,
        "stdout_truncated": len(outcome.stdout) > len(excerpt) or digest != _sha(excerpt),
        "stdout_sha256": digest,
        "tool_version": manager.tool_version_info(),
        "stderr_excerpt": stderr,
        "exit_code": outcome.exit_code,
        "containment": outcome.containment_mode,
        "canary_ok": outcome.canary_ok,
        "timed_out": outcome.timed_out,
        "artifacts": artifacts,
        **extra,
        "verified_output_cells": verified_cells,
    }
    ctx.update_run(
        run_id,
        status=status,
        wall_ms=outcome.wall_ms,
        stdout_excerpt=excerpt,
        stderr_excerpt=stderr,
        output_manifest=files,
        receipt=receipt,
    )
    return result_from_run(_load_run(ctx, run_id))


def _execute(ctx, run, plan):
    args = json.loads(run.args_json)
    pins = args["input_hashes"]
    manifest = json.loads(run.input_manifest_json)
    deps = _input_deps(ctx, manifest, producer=args.get("producer_deps"))
    if not run.code_text or _sha(run.code_text) != run.code_hash:
        raise ValueError("The saved script changed")
    manager = ctx.manager()
    starter = None if plan else manager._starter()
    lock = (
        plan.lock_hash
        if plan
        else (
            hashlib.sha256(verified_bytes(starter / "requirements.txt")).hexdigest()
            if starter
            else None
        )
    )
    if run.lock_hash and lock != run.lock_hash:
        raise ValueError("The resolved lock differs from the recipe")
    ctx.update_run(
        run.id, status="running", lock_hash=lock,
    )
    venv = manager.ensure_lock_venv(plan, stop_event=ctx.stop_event) if plan else starter
    with guest_directory(ctx, run.id, pins) as (work, inputs):
        script = work / "job.py"
        put(
            script,
            (
                _AUDIT + f"\nexec(compile({run.code_text!r}, 'script.py', 'exec'), "
                "{'__name__':'__main__', '__file__':'script.py'})\n"
            ).encode(),
        )
        outcome = manager.run_python(
            script_path=script,
            work_dir=work,
            input_dirs=[inputs],
            lock_venv=venv,
            timeout_seconds=args["timeout_seconds"],
            stop_event=ctx.stop_event,
        )
        reads = _read_log(work, pins)
        warnings = [
            w
            for item in manifest
            for w in item.get("extraction_warnings", ())
        ]
        return finish_run(
            ctx,
            run.id,
            work,
            outcome,
            lock_venv=venv,
            tool_name=run.tool_name,
            inputs_read=reads, input_deps=deps,
            input_artifacts=[item for item in manifest if "artifact_id" in item],
            inputs_read_reported_by_script=True,
            ungrounded_script=bool(set(pins) - {"index.json"}) and not reads,
            extraction_warnings=warnings,
            code_hash=run.code_hash,
            lock_hash=lock,
        )


def _package_card(ctx, run, *, lookup):
    args = json.loads(run.args_json)
    payload = {
        "packages": args["packages"],
        "index_url": _PACKAGE_INDEX_URL,
        "code_hash": run.code_hash,
        "inputs_digest": canonical_digest(args["input_hashes"]),
    }
    if lookup:
        kind, title = "packages_lookup", "Look up these package names?"
    else:
        from gunther.actions_runtime import STARTER_PACKAGES

        # A lock environment replaces the starter environment for this run.
        extras = args["packages"]
        selected = {canonicalize_name(Requirement(req).name) for req in extras}
        base = [pkg for pkg in STARTER_PACKAGES if canonicalize_name(pkg) not in selected]
        plan = ctx.manager().resolve_packages(
            [*base, *extras], index_url=payload["index_url"], stop_event=ctx.stop_event
        )
        payload["plan"] = asdict(plan)
        kind, title = "packages", "Install these exact versions and wheel hashes?"
    ctx.update_run(run.id, status="paused")
    return ctx.approval(kind, title, payload, run_id=run.id)


def continue_packages(ctx, run_id, kind, payload):
    from gunther.actions_runtime import ResolvedPackagePlan

    run = _load_run(ctx, run_id)
    args = json.loads(run.args_json)
    if (
        run.status != "paused"
        or run.code_hash != payload["code_hash"]
        or args["packages"] != payload["packages"]
        or payload.get("index_url", _PACKAGE_INDEX_URL) != _PACKAGE_INDEX_URL
        or canonical_digest(args["input_hashes"]) != payload["inputs_digest"]
    ):
        raise ValueError("This paused recipe has changed")
    try:
        if kind == "packages_lookup":
            return _package_card(ctx, run, lookup=False)
        fields = dict(payload["plan"])
        fields["packages"] = tuple(fields["packages"])
        plan = ResolvedPackagePlan(**fields)
        with session_scope(ctx.sessions) as session:
            ctx.storage().record_approved_lock(
                session,
                target_platform=sysconfig.get_platform(),
                python_version="3.12",
                packages=payload["packages"],
                lock_text=plan.lock_text,
                lock_hash=plan.lock_hash,
                wheel_hashes=plan.wheel_hashes,
            )
        return _execute(ctx, run, plan)
    except Exception as exc:
        return fail_run(ctx, run_id, exc)


def run_python_step(
    ctx, code, *, packages=(), goal="", timeout_seconds=30, artifact_ids: list[str] | None = None,
):
    requested = _extras(packages)
    if not 1 <= timeout_seconds <= 90 or not code.strip():
        raise ValueError("Supply a script and a timeout of 1 to 90 seconds")
    run_id = ctx.begin_run("run_python", "python", code_text=code, code_hash=_sha(code))
    try:
        manifest, pins = snapshot_inputs(ctx, run_id, artifact_ids=artifact_ids)
        producer = _producer_deps()
        ctx.update_run(
            run_id,
            input_manifest=manifest,
            args={
                "goal": goal,
                "timeout_seconds": timeout_seconds,
                "packages": requested,
                "input_hashes": pins,
                "artifact_ids": artifact_ids or [],
                "producer_deps": producer,
            },
        )
        run = _load_run(ctx, run_id)
        plan = _approved_plan(ctx, requested)
        if requested and plan is None:
            from gunther.tools.registry import decide_approval

            clean_lookup = not (ctx.tainted_by_external or bool(manifest or producer))
            decision = decide_approval(
                "packages_lookup",
                mode=ctx.approval_mode,
                clean=clean_lookup,
                paired=ctx.is_paired_device,
            )
            if decision == "deny":
                ctx.update_run(run_id, status="stopped")
                return ToolResult(error="Package lookups require the desktop.")
            return _package_card(ctx, run, lookup=decision == "review")
        return _execute(ctx, run, plan)
    except Exception as exc:
        return fail_run(ctx, run_id, exc)


def write_file(ctx, name, content):
    name = safe_name(name)
    run_id = ctx.begin_run("write_file", "python", args={"name": name})
    try:
        with TemporaryDirectory() as temp:
            work = Path(temp).resolve()
            put(work / "outputs" / name, content.encode())
            files = inspect_outputs(
                work, export_dir=ctx.runs_dir / run_id / "outputs", run_id=run_id
            )
        ctx.update_run(
            run_id,
            status="completed",
            output_manifest=files,
            receipt={"run_id": run_id, "tool_name": "write_file", "status": "completed"},
        )
        return result_from_run(_load_run(ctx, run_id))
    except Exception as exc:
        return fail_run(ctx, run_id, exc)


def _replay(ctx, old, *, refresh=False):
    args = json.loads(old.args_json)
    if old.tool_name != "run_python" or old.status != "completed" or not old.code_text:
        raise ValueError("Only completed Python recipes can be reproduced")
    if args["packages"] and not old.lock_hash:
        raise ValueError("Missing package lock")
    plan = _approved_plan(ctx, args["packages"], old.lock_hash)
    run_id = ctx.begin_run(
        "run_python",
        "python",
        code_text=old.code_text,
        code_hash=old.code_hash,
        parent_run_id=old.id,
        lock_hash=old.lock_hash,
    )
    try:
        source = ctx.runs_dir / old.id / "inputs"
        manifest = json.loads(old.input_manifest_json)
        if manifest and "producer" in manifest[-1]:
            # Move the legacy trailing metadata into the saved recipe on reproduction.
            args["producer_deps"] = manifest.pop()["producer"]
        ctx.source_ids = [item["source_id"] for item in manifest if "source_id" in item]
        if refresh:
            if not ctx.source_ids:
                raise ValueError("There are no Library revisions to refresh")
            for name, sha in args["input_hashes"].items():
                if name.startswith(("web/", "folders/")):
                    put(
                        ctx.work_root / "inputs" / name,
                        verified_bytes(source / name, expected=sha, limit=MAX_ORIGINAL),
                    )
            with session_scope(ctx.sessions) as session:
                stage_library_inputs(
                    session,
                    source_ids=ctx.source_ids,
                    knowledge_base_id=ctx.knowledge_base_id,
                    work_root=ctx.work_root,
                    asset_service=ctx.asset_service,
                    include_originals=any("original" in item for item in manifest),
                )
            manifest, args["input_hashes"] = snapshot_inputs(
                ctx, run_id, artifact_ids=args.get("artifact_ids"),
            )
        else:
            # Desktop reproduction starts from the recipe's saved selection. Revalidate
            # its full closure before copying even an indirect artifact into the new run.
            original = json.loads(old.receipt_json or "{}").get("input_deps")
            if original:
                ctx.source_ids = original["source_ids"]
            _input_deps(ctx, manifest, producer=args.get("producer_deps"))
            copy_inputs(source, ctx.runs_dir / run_id / "inputs", expected=args["input_hashes"])
        ctx.update_run(run_id, input_manifest=manifest, args=args)
        result = _execute(ctx, _load_run(ctx, run_id), plan)
    except Exception as exc:
        fail_run(ctx, run_id, exc)
        raise
    if result.error:
        raise ValueError(result.error)
    return _load_run(ctx, run_id)


def rerun_tool_run(session, run_id, runtime, store, asset_service):
    old = store.get_run(session, run_id)
    if not old:
        raise LookupError("Run not found")
    session.expunge(old)
    session.close()
    with TemporaryDirectory() as temp:
        ctx = ToolContext(
            work_root=Path(temp),
            sessions=asset_service.sessions,
            asset_service=asset_service,
            runtime=runtime,
            store=store,
            session_id=old.session_id,
            knowledge_base_id=old.knowledge_base_id,
        )
        new = _replay(ctx, old)
    diffs = compare_outputs(old, new)
    return ReproduceResultOut(
        status="differs" if diffs else "reproduced", diffs=diffs, new_run_id=new.id
    )


def _selection(ctx, session, file):
    run = ctx.require_run(session, file["run_id"])
    name = file["name"]
    if run.origin_kind == "web" and name == "web":
        page = load_page(ctx.runs_dir, run)
        return {
            "run_id": run.id,
            "name": name,
            "sha256": page.content_hash,
            "metadata_digest": canonical_digest(json.loads(run.args_json)),
            "url": page.final_url,
            "original_url": page.original_url,
            "title": page.title,
        }
    card = output_card(run, name)
    read_output(run, ctx.runs_dir, name)
    return {
        "run_id": run.id,
        "name": name,
        "title": (file.get("title") or name)[:160],
        "sha256": card["sha256"],
        "media_type": card["mediaType"],
    }


def propose_save(ctx, files, *, section_id=None, batch_id=None):
    with session_scope(ctx.sessions) as session:
        if section_id:
            section = session.get(TopicNode, section_id)
            if not section or section.knowledge_base_id != ctx.knowledge_base_id:
                raise ValueError("Unknown destination section")
        reviewed = []
        seen_urls, seen_hashes = set(), set()
        for file in files:
            item = _selection(ctx, session, file)
            if "url" in item:
                urls = {normalize_web_url(item[key]).url for key in ("original_url", "url")}
                duplicate = bool(seen_urls & urls) or item["sha256"] in seen_hashes
                seen_urls.update(urls)
                seen_hashes.add(item["sha256"])
                if duplicate:
                    continue
            reviewed.append(item)
    if not reviewed or len({(f["run_id"], f["name"]) for f in reviewed}) != len(reviewed):
        raise ValueError("Choose one or more distinct outputs")
    return ctx.approval(
        "save_library",
        "Save these items to the Library?",
        {
            "files": reviewed,
            "section_id": section_id,
            "knowledge_base_id": ctx.knowledge_base_id,
        },
        batch_id=batch_id or uuid4().hex,
    )


def _origin(run, card, batch_id):
    pins = []
    for row in json.loads(run.input_manifest_json):
        if "source_id" in row:
            pins.append(
                {
                    "sourceId": row["source_id"],
                    "revisionId": row["revision_id"],
                    "contentHash": row["content_hash"],
                }
            )
        elif "producer" not in row:
            pins.append({key: value for key, value in row.items() if key != "input_deps"})
    return {
        "kind": "tool_run",
        "runId": run.id,
        "name": card["name"],
        "sha256": card["sha256"],
        "codeHash": run.code_hash,
        "lockHash": run.lock_hash,
        "inputs": pins,
        "batchId": batch_id,
    }


def _reading(run, card):
    preview = card.get("preview") or {}
    text = preview.get("text") or json.dumps(preview, ensure_ascii=False)[:32000]
    return f"# {card['name']}\n\nComputed by {run.tool_name} (run {run.id})\n\n{text}"


def apply_save(ctx, session, payload, batch_id):
    from gunther.topics import TopicService

    if ctx.knowledge_base_id != payload["knowledge_base_id"]:
        raise ValueError("Destination library changed")
    result = []
    reused = []
    for file in payload["files"]:
        if _selection(ctx, session, file) != file:
            raise ValueError("The selected file changed after review")
        run = ctx.require_run(session, file["run_id"])
        if run.origin_kind == "web":
            published = publish_staged_web_page(
                session,
                ctx.knowledge_service,
                ctx.asset_service,
                load_page(ctx.runs_dir, run),
                knowledge_base_id=ctx.knowledge_base_id,
                client_capture_id=uuid4().hex,
            )
            source = session.get(Source, published.import_result.source.id)
            if published.reused:
                if source.id not in result:
                    reused.append(source.id)
                    result.append(source.id)
                continue
            source.origin_json = json.dumps({"kind": "web", "batchId": batch_id, "runId": run.id})
            if payload["section_id"]:
                section = session.get(TopicNode, payload["section_id"])
                if not section or section.knowledge_base_id != ctx.knowledge_base_id:
                    raise ValueError("Unknown destination section")
                TopicService._file(session, ctx.knowledge_base_id, section, [source.id])
        else:
            card = output_card(run, file["name"])
            source = ctx.storage().save_derived_source(
                session,
                knowledge_base_id=ctx.knowledge_base_id,
                title=file["title"],
                file_path=ctx.runs_dir / run.id / "outputs" / card["name"],
                media_type=card["mediaType"],
                content_md=_reading(run, card),
                origin=_origin(run, card, batch_id),
                section_id=payload["section_id"],
                asset_service=ctx.asset_service,
                batch_id=batch_id,
            )
        if session.get(Asset, source.asset_id).content_hash != file["sha256"]:
            raise ValueError("The published asset failed integrity verification")
        result.append(source.id)
    return {"batchId": batch_id, "sourceIds": result, "reusedSourceIds": reused}


def refresh_derived(ctx, source_id):
    from gunther.actions_store import _store_asset, compute_upstream_stale

    with session_scope(ctx.sessions) as session:
        source = session.get(Source, source_id)
        origin = parse_source_origin(source) if source and not source.trashed_at else None
        if not origin or origin.get("kind") != "tool_run":
            raise ValueError("Select a live derived source")
        old = ctx.storage().get_run(session, origin["runId"])
        if (
            not old
            or old.code_hash != origin.get("codeHash")
            or old.lock_hash != origin.get("lockHash")
        ):
            raise ValueError("This recipe is no longer available")
        original_hash = source.content_hash
        ctx.session_id, ctx.knowledge_base_id = old.session_id, old.knowledge_base_id
    with TemporaryDirectory() as temp:
        ctx.work_root = Path(temp).resolve()
        new = _replay(ctx, old, refresh=True)
    card = output_card(new, origin["name"])
    read_output(new, ctx.runs_dir, card["name"])
    with session_scope(ctx.sessions) as session:
        if session.get_bind().dialect.name == "sqlite":
            session.connection().exec_driver_sql("BEGIN IMMEDIATE")
        source = session.get(Source, source_id)
        if not source or source.trashed_at or source.content_hash != original_hash:
            raise ValueError("The destination changed during refresh")
        asset = _store_asset(
            session,
            ctx.runs_dir / new.id / "outputs" / card["name"],
            card["mediaType"],
            ctx.asset_service,
            expected_hash=card["sha256"],
        )
        if asset.content_hash != card["sha256"]:
            raise ValueError("Refreshed output failed integrity verification")
        source.asset_id = asset.id
        lineage = _origin(new, card, origin.get("batchId"))
        source.origin_json = json.dumps(lineage)
        source.content = _reading(new, card)
        source.content_hash = canonical_digest({"origin": lineage, "content": source.content})
        if compute_upstream_stale(session, source):
            raise ValueError("An upstream source changed during refresh")
        ctx.knowledge_service.index.add_source(session, source)
        session.flush()
        return ctx.knowledge_service._source_summary(session, source)
