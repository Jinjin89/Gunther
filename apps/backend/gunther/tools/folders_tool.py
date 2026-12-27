"""User-granted snapshots and individually atomic, no-clobber exports."""

import json
import os
from contextlib import suppress
from pathlib import Path
from uuid import uuid4

from gunther.database import session_scope
from gunther.models import AuthorizedFolder, RegisteredCommand
from gunther.tools.deliverables import output_card, read_output
from gunther.tools.staging import (
    check_components,
    directory,
    safe_name,
    stage_folder_inputs,
)


def protected_roots(ctx):
    paths = list(ctx.forbidden_roots)
    for attr in ("library_root", "config_dir", "runtime_dir"):
        if root := getattr(ctx.settings, attr, None):
            paths.append(Path(root))
    if settings_file := getattr(ctx.settings, "service_settings_file", None):
        paths.append(Path(settings_file).parent)
    if assets := getattr(ctx.asset_service, "assets_dir", None):
        paths.append(Path(assets).parent)
    if runtime := getattr(ctx.manager(), "runtime_dir", None):
        paths.append(Path(runtime))
    paths.extend([ctx.runs_dir, ctx.work_root])
    return paths


def validate_authorized_folder(path, *, forbidden_roots):
    root = Path(path).expanduser()
    if not root.is_absolute():
        raise ValueError("Select an absolute folder path")
    root = check_components(root)
    home = Path.home().resolve()
    if (
        not root.is_dir()
        or root == root.parent
        or root == home
        or root in home.parents
        or any(p.casefold() == ".gunther" for p in root.parts)
        or os.path.lexists(root / ".gunther")
    ):
        raise ValueError("Choose an ordinary folder outside protected locations")
    for protected in forbidden_roots:
        base = Path(protected).expanduser().resolve()
        if root.is_relative_to(base) or base.is_relative_to(root):
            raise ValueError("Folder overlaps a protected location")
    return root


def _folder(ctx, folder_id, *, write=False):
    if folder_id not in ctx.attached_folder_ids:
        raise ValueError("Attach this folder first")
    with session_scope(ctx.sessions) as session:
        row = session.get(AuthorizedFolder, folder_id)
        if row is None or (write and row.read_only):
            raise ValueError("Folder permission is unavailable")
        path = row.root_path
    return validate_authorized_folder(path, forbidden_roots=protected_roots(ctx))


def snapshot_folders(ctx):
    for folder_id in dict.fromkeys(ctx.attached_folder_ids):
        root = _folder(ctx, folder_id)
        target = ctx.work_root / "inputs" / "folders" / safe_name(folder_id)
        if not target.exists():
            stage_folder_inputs(root, target, forbidden_roots=protected_roots(ctx))


def _candidate(name, n):
    if n == 0:
        return safe_name(name)
    path = Path(name)
    return safe_name(f"{path.stem}-{n}{path.suffix}")


def _exportable(ctx, session, run_id):
    run = ctx.require_run(session, run_id)
    if run.origin_kind == "command":
        receipt = json.loads(run.receipt_json)
        command_id = receipt.get("command_id")
        command = session.get(RegisteredCommand, command_id) if command_id else None
        if (
            receipt.get("allow_write_export") is not True
            or not command
            or not command.allow_write_export
            or command.executable_sha256 != receipt.get("executable_sha256")
        ):
            raise ValueError("This command does not allow folder export")
    return run


def stage_folder_export(ctx, folder_id, files):
    root = _folder(ctx, folder_id, write=True)
    info = root.stat()
    selected = []
    reserved = set()
    with session_scope(ctx.sessions) as session:
        for file in files:
            run = _exportable(ctx, session, file["run_id"])
            name = file["name"]
            card = output_card(run, name)
            read_output(run, ctx.runs_dir, name)
            i = 0
            while True:
                dest = _candidate(name, i)
                if dest.casefold() not in reserved and not os.path.lexists(root / dest):
                    break
                i += 1
            reserved.add(dest.casefold())
            selected.append(
                {
                    "run_id": run.id,
                    "name": name,
                    "filename": dest,
                    "sha256": card["sha256"],
                    "size": card["sizeBytes"],
                }
            )
    return ctx.approval(
        "export_folder",
        "Export these files?",
        {
            "folder_id": folder_id,
            "root": str(root),
            "device": info.st_dev,
            "inode": info.st_ino,
            "files": selected,
        },
        batch_id=uuid4().hex,
    )


def _export(root, fd, name, data):
    temp = f".export-{uuid4().hex}"
    tmp = temp if fd is not None else root / temp
    flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, "O_BINARY", 0)
    fh = os.open(tmp, flags, 0o600, dir_fd=fd)
    try:
        with os.fdopen(fh, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        # Only the filename on the approved card may be published.
        if fd is None:
            if os.name != "nt":
                raise ValueError("Atomic export is unavailable on this system")
            os.rename(tmp, root / name)
        else:
            os.link(tmp, name, src_dir_fd=fd, dst_dir_fd=fd, follow_symlinks=False)
    finally:
        with suppress(FileNotFoundError):
            os.unlink(tmp, dir_fd=fd)


def apply_folder_export(ctx, payload):
    root = _folder(ctx, payload["folder_id"], write=True)
    saved, failed = [], []
    with directory(root) as fd:
        info = root.stat() if fd is None else os.fstat(fd)
        if (str(root), info.st_dev, info.st_ino) != (
            payload["root"],
            payload["device"],
            payload["inode"],
        ):
            raise ValueError("Destination changed after approval")
        for item in payload["files"]:
            try:
                if ctx.stop_event and ctx.stop_event.is_set():
                    raise ValueError("Export stopped")
                with session_scope(ctx.sessions) as session:
                    run = _exportable(ctx, session, item["run_id"])
                    if output_card(run, item["name"])["sha256"] != item["sha256"]:
                        raise ValueError("The reviewed output changed")
                    data = read_output(run, ctx.runs_dir, item["name"])
                filename = safe_name(item["filename"])
                _export(root, fd, filename, data)
                saved.append({"filename": filename, "sha256": item["sha256"]})
            except FileExistsError:
                failed.append({"filename": item["filename"], "error": "File already exists"})
            except (OSError, ValueError) as exc:
                failed.append({"filename": item["filename"], "error": str(exc)})
    status = "failed" if not saved else "partial" if failed else "completed"
    return {"saved": saved, "failed": failed, "partial": status == "partial", "status": status}
