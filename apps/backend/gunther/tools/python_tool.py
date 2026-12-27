"""Confined workbench execution, reproducible recipes and Library proposals."""

from __future__ import annotations

import hashlib
import json
import sysconfig
from contextlib import contextmanager
from dataclasses import asdict
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

from packaging.requirements import Requirement
from packaging.utils import canonicalize_name

from gunther.actions_store import canonical_digest, parse_source_origin
from gunther.database import session_scope
from gunther.evidence import Evidence
from gunther.models import Asset, Source, TopicNode
from gunther.schemas import ReproduceResultOut
from gunther.tools.deliverables import compare_outputs, inspect_outputs, output_card, read_output
from gunther.tools.folders_tool import snapshot_folders
from gunther.tools.registry import ToolContext, ToolResult
from gunther.tools.staging import (
    MAX_ORIGINAL,
    copy_inputs,
    put,
    safe_name,
    stage_library_inputs,
    verified_bytes,
)
from gunther.tools.web_tool import load_page
from gunther.web_capture import normalize_web_url, publish_staged_web_page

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


def snapshot_inputs(ctx, run_id):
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
    manifest = json.loads(verified_bytes(frozen / "index.json", expected=pins["index.json"]))
    for item in manifest:
        if any(pins.get(path) != sha for path, sha in item["files"].items()):
            raise ValueError("Library input no longer matches its reading")
    for path, digest in pins.items():
        if path.startswith(("web/", "folders/")):
            manifest.append({"path": path, "content_hash": digest})
    return manifest, pins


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
        (work / "inputs").symlink_to(inputs, target_is_directory=True)
        yield work, inputs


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
    detail = str(exc)[:2000]
    receipt = {"run_id": run_id, "status": status, "stderr_excerpt": detail}
    ctx.update_run(run_id, status=status, stderr_excerpt=detail, receipt=receipt)
    return ToolResult(receipt=receipt, error=detail or "Could not complete the run")


def result_from_run(run):
    receipt = json.loads(run.receipt_json)
    if run.status != "completed":
        return ToolResult(receipt=receipt, error=run.stderr_excerpt or f"Run {run.status}")
    files = json.loads(run.output_manifest_json)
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


def finish_run(ctx, run_id, work, outcome, **extra):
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
    status = "completed" if ok else "stopped" if outcome.killed else "failed"
    stderr = outcome.stderr[-4000:]
    if not ok:
        stderr = outcome.error or stderr or outcome.containment_detail or "Execution blocked"
    receipt = {
        "run_id": run_id,
        "status": status,
        "wall_ms": outcome.wall_ms,
        "stdout_sha256": getattr(outcome, "stdout_sha256", "") or _sha(outcome.stdout),
        "tool_version": ctx.manager().tool_version_info(),
        "stderr_excerpt": stderr,
        "exit_code": outcome.exit_code,
        "containment": outcome.containment_mode,
        "canary_ok": outcome.canary_ok,
        "timed_out": outcome.timed_out,
        **extra,
    }
    ctx.update_run(
        run_id,
        status=status,
        wall_ms=outcome.wall_ms,
        stdout_excerpt=outcome.stdout[:16000],
        stderr_excerpt=stderr,
        output_manifest=files,
        receipt=receipt,
    )
    return result_from_run(_load_run(ctx, run_id))


def _execute(ctx, run, plan):
    args = json.loads(run.args_json)
    pins = args["input_hashes"]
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
    ctx.update_run(run.id, status="running", lock_hash=lock)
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
            for item in json.loads(run.input_manifest_json)
            for w in item.get("extraction_warnings", ())
        ]
        return finish_run(
            ctx,
            run.id,
            work,
            outcome,
            tool_name=run.tool_name,
            inputs_read=reads,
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


def run_python_step(ctx, code, *, packages=(), goal="", timeout_seconds=30):
    requested = _extras(packages)
    if not 1 <= timeout_seconds <= 90 or not code.strip():
        raise ValueError("Supply a script and a timeout of 1 to 90 seconds")
    run_id = ctx.begin_run("run_python", "python", code_text=code, code_hash=_sha(code))
    try:
        manifest, pins = snapshot_inputs(ctx, run_id)
        ctx.update_run(
            run_id,
            input_manifest=manifest,
            args={
                "goal": goal,
                "timeout_seconds": timeout_seconds,
                "packages": requested,
                "input_hashes": pins,
            },
        )
        run = _load_run(ctx, run_id)
        plan = _approved_plan(ctx, requested)
        if requested and plan is None:
            return _package_card(ctx, run, lookup=ctx.tainted_by_external or bool(manifest))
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
        if refresh:
            ctx.source_ids = [item["source_id"] for item in manifest if "source_id" in item]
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
            manifest, args["input_hashes"] = snapshot_inputs(ctx, run_id)
        else:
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
        else:
            pins.append(row)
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
