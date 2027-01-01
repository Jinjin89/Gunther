import ipaddress
import os
import stat
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import idna
from fastapi import APIRouter, HTTPException, Query, Request
from sqlalchemy.engine import make_url

from gunther import tts_service
from gunther.config import Settings
from gunther.library_folders import LibraryFolders
from gunther.schemas import ApiModel
from gunther.service_settings import FIELD_BY_KEY
from gunther.settings_api_common import require_desktop_owner, service_settings
from gunther.storage_budget import StorageBudgetError

router = APIRouter()
_OWNER_ONLY = "Storage settings are only on the desktop"


class RevealOut(ApiModel):
    opened: bool


class StorageStatusOut(ApiModel):
    """Where this workspace keeps its libraries on disk."""

    library_root: str | None
    folders_enabled: bool
    # Why a configured library root is not in use, in words a person can act on.
    problem: str | None = None
    last_synced_at: str | None = None
    last_error: str | None = None
    used_bytes: int | None = None
    quota_bytes: int | None = None
    trash_retention_days: int | None = None
    last_backup_at: str | None = None


def workspace_directory(settings: Settings) -> Path | None:
    """The desktop keeps backups and workspace data beside the SQLite database."""
    url = make_url(settings.database_url)
    if url.get_backend_name() != "sqlite" or not url.database or url.database == ":memory:":
        return None
    return Path(url.database).absolute().parent


def _last_backup_at(root: Path | None) -> str | None:
    """Use the most recent scheduled snapshot, excluding migration and manual copies."""
    if root is None:
        return None
    backups = root / "backups"
    latest = None
    try:
        if root.is_symlink() or backups.is_symlink():
            return None
        with os.scandir(backups) as entries:
            for entry in entries:
                if not entry.name.endswith("-auto.sqlite"):
                    continue
                try:
                    info = entry.stat(follow_symlinks=False)
                except FileNotFoundError:
                    continue
                if stat.S_ISREG(info.st_mode) and (latest is None or info.st_mtime > latest):
                    latest = info.st_mtime
    except OSError:
        return None
    return datetime.fromtimestamp(latest, UTC).isoformat() if latest is not None else None


def open_folder(path: Path) -> None:
    """Show a folder in the system file manager. The path is never user input."""

    if os.name == "nt":
        os.startfile(path)  # type: ignore[attr-defined]  # Windows only
        return
    command = ["open", str(path)] if sys.platform == "darwin" else ["xdg-open", str(path)]
    subprocess.Popen(
        command,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )


def _folders(request: Request) -> LibraryFolders | None:
    return request.app.state.library_folders


@router.get("/storage", response_model=StorageStatusOut)
def storage_status(request: Request, measure: bool = Query(False)) -> StorageStatusOut:
    require_desktop_owner(request, _OWNER_ONLY)
    folders = _folders(request)
    settings = request.app.state.settings
    root = folders.root if folders else settings.library_root
    status = folders.status if folders else None
    used, backup_at = None, None
    if measure:
        try:
            used = request.app.state.storage_budget.managed_bytes()
        except (OSError, StorageBudgetError):
            # An unreadable managed path makes the quota measurement unavailable.
            used = None
        backup_at = _last_backup_at(workspace_directory(settings))
    return StorageStatusOut(
        library_root=str(root) if root else None,
        folders_enabled=folders is not None,
        problem=request.app.state.storage_problem if folders is None else None,
        last_synced_at=(
            f"{status.last_synced_at.isoformat(timespec='seconds')}Z"
            if status and status.last_synced_at
            else None
        ),
        last_error=status.last_error if status else None,
        used_bytes=used,
        quota_bytes=settings.storage_quota_bytes,
        trash_retention_days=settings.trash_retention_days,
        last_backup_at=backup_at,
    )


def _public_origin(value: Any) -> str | None:
    """Rebuild the origin so credentials in other URL components cannot be exported."""
    if not isinstance(value, str):
        return None
    try:
        parts = urlsplit(value)
        host = parts.hostname
        port = parts.port
        if parts.scheme not in ("http", "https") or not host or "%" in host or port == 0:
            return None
        if ":" in host:
            host = f"[{ipaddress.IPv6Address(host)}]"
        else:
            host = idna.encode(host, uts46=True).decode("ascii")
    except ValueError:
        return None
    return f"{parts.scheme}://{host}{f':{port}' if port else ''}"


def _public_providers(providers: list[dict[str, Any]] | None) -> list[dict[str, Any]]:
    """Export validated scalar metadata only, including for older provider formats."""
    result = []
    for provider in providers or ():
        if not isinstance(provider, dict):
            continue
        public = {
            key: provider[key] for key in ("id", "kind", "name", "api")
            if isinstance(provider.get(key), str)
        }
        origin = _public_origin(provider.get("baseUrl"))
        if origin is not None:
            public["baseUrl"] = origin
        models = provider.get("models")
        ids = []
        if isinstance(models, list):
            for model in models:
                model_id = model.get("id") if isinstance(model, dict) else model
                if isinstance(model_id, str):
                    ids.append(model_id)
        result.append({**public, "keySet": bool(provider.get("apiKey")), "models": ids})
    return result


def _public_roles(
    roles: dict[str, dict[str, Any]] | None, *, cleaned_tts: bool = False
) -> dict[str, dict[str, Any]]:
    fields = ("model", "effort", "disabled", "stream", "language", "check_again", "autoRead")
    result = {}
    if not isinstance(roles, dict):
        return result
    for role, choice in roles.items():
        if not isinstance(role, str) or not isinstance(choice, dict):
            continue
        public = {
            key: value for key, value in choice.items()
            if key in fields and isinstance(value, (str, bool, type(None)))
        }
        # Only the TTS validator selects which supplier options are public.
        options = choice.get("options")
        if cleaned_tts and isinstance(options, dict):
            safe = {
                key: value for key, value in options.items()
                if isinstance(key, str) and isinstance(value, str)
            }
            if safe:
                public["options"] = safe
        result[role] = public
    return result


@router.get("/storage/settings-export")
def settings_export(request: Request) -> dict[str, Any]:
    require_desktop_owner(request, _OWNER_ONLY)
    store = service_settings(request)
    providers, roles = store.models()
    speech_providers, speech_roles, vocabulary = store.speech_snapshot()
    try:
        tts = tts_service.clean_config(store.tts())
    except (tts_service.TtsConfigError, TypeError, AttributeError, ValueError):
        # Old hand-edited files can also have invalid container types.
        tts = tts_service.default_config()
    values = {
        key: value for key, value in store.values().items()
        if key in FIELD_BY_KEY and FIELD_BY_KEY[key].kind in ("toggle", "select", "number")
    }
    return {
        "exportedAt": datetime.now(UTC).isoformat(),
        "version": store.VERSION,
        "settings": {
            "values": values,
            "providers": _public_providers(providers),
            "roles": _public_roles(roles),
            "speechProviders": _public_providers(speech_providers),
            "speechRoles": _public_roles(speech_roles),
            "speechVocabulary": vocabulary,
            "tts": {
                "providers": _public_providers(tts["providers"]),
                "roles": _public_roles(tts["roles"], cleaned_tts=True),
            },
            "relay": store.relay_public(),
            "developer": store.developer(),
            "feeds": store.feeds_preferences(),
        },
    }


@router.post("/storage/reveal", response_model=RevealOut)
def reveal_library_root(request: Request) -> RevealOut:
    require_desktop_owner(request, _OWNER_ONLY)
    folders = _folders(request)
    if folders is None:
        raise HTTPException(409, "No library folder is in use")
    try:
        open_folder(folders.root)
    except OSError as error:
        raise HTTPException(503, "No file manager could open the library folder") from error
    return RevealOut(opened=True)
