"""Read-aloud providers, jobs and audio (see tts_service). The desktop owner only.

Laid out like transcription (see speech_api): providers are added, edited and
removed on their own, and each job picks a model and its voice. Keys never
leave the backend.
"""

from collections.abc import Callable
from typing import Any

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import Response

from gunther import tts_providers
from gunther.provider_settings import (
    edit_provider,
    find_provider,
    provider_fingerprint,
    unique_provider_name,
)
from gunther.schemas import ApiModel
from gunther.service_settings import secret_hint
from gunther.settings_api_common import require_desktop_owner, service_settings
from gunther.tts_providers import PROVIDERS, TtsError, repair_wav
from gunther.tts_service import (
    ROLES,
    Clip,
    SpeechNotFound,
    TtsConfigError,
    TtsService,
    clean_config,
    clean_provider,
    find_model,
    key_details,
    key_for,
    model_ref,
    problem_with,
    providers_in_use,
    resolve,
    resolve_model,
)

OWNER_REQUIRED = "Reading aloud can only be set up on the desktop"
router = APIRouter()


class ProviderIn(ApiModel):
    kind: str | None = None
    name: str | None = None
    base_url: str | None = None
    # Left out: keep the saved key. Empty: remove it.
    api_key: str | None = None
    # Each an id, or {id, label}.
    models: list[Any] | None = None


class RolesIn(ApiModel):
    roles: dict[str, dict[str, Any]]


class SampleIn(ApiModel):
    """A short line spoken with the values on screen, saved or not."""

    # A provider being edited, with its unsaved address and key; the Answers job when left out.
    provider_id: str | None = None
    base_url: str | None = None
    api_key: str | None = None
    model: str | None = None
    models: list[Any] | None = None
    options: dict[str, str] | None = None


def _service(request: Request) -> TtsService:
    return request.app.state.tts


def _registries(request: Request) -> tuple[Any, Any]:
    state = request.app.state
    return state.model_registry, state.speech_registry


def _config(saved: dict[str, Any] | None) -> dict[str, Any]:
    try:
        return clean_config(saved)
    except TtsConfigError:
        # Hand-edited settings Gunther cannot read: start over rather than break Settings.
        return clean_config(None)


def _clip_out(clip: Clip) -> dict[str, Any]:
    return {
        "id": clip.id,
        "messageId": clip.message_id,
        "durationSeconds": clip.duration_seconds,
        "bytes": clip.audio_bytes,
        "cached": clip.cached,
        "describedBy": clip.described_by,
        "provider": clip.provider,
        "voice": clip.voice,
    }


def _fingerprint(provider: dict[str, Any], registries: tuple[Any, Any]) -> str:
    return provider_fingerprint(provider, key_for(provider, *registries)[0])


def _record(
    request: Request, provider_id: str, tested: str, error: TtsError | None
) -> None:
    """A sample is evidence only for the exact saved voice connection that produced it."""

    store = service_settings(request)

    def current() -> str | None:
        registries = _registries(request)
        providers = providers_in_use(_config(store.tts()), *registries)
        saved = next((item for item in providers if item["id"] == provider_id), None)
        return _fingerprint(saved, registries) if saved else None

    entry = {"ok": error is None, "message": str(error) if error else "It spoke.", "warning": None}
    store.record_provider_check(
        "tts", provider_id, {**entry, "fingerprint": tested}, current=current,
    )


def _provider_out(
    provider: dict[str, Any], registries: tuple[Any, Any], check: dict[str, Any] | None
) -> dict[str, Any]:
    supplier = PROVIDERS[provider["kind"]]
    _, source, shared = key_details(provider, *registries)
    problem = problem_with(provider, *registries)
    count = len(provider["models"])
    if problem:
        status = {"state": "not_configured", "summary": "Needs an API key."}
    elif check and not check["ok"]:
        status = {"state": "error", "summary": check["message"]}
    elif count == 0:
        status = {"state": "not_configured", "summary": "Add a model to use it."}
    else:
        status = {"state": "configured", "summary": f"{count} model{'s' if count != 1 else ''}"}
    own_key = provider.get("apiKey")
    return {
        "id": provider["id"],
        "name": provider["name"],
        "kind": provider["kind"],
        "baseUrl": provider["baseUrl"],
        "keySet": bool(own_key),
        "keyHint": secret_hint(own_key),
        "keySource": source,
        "sharedFrom": shared,
        "keyShared": shared is not None,
        "keyOptional": supplier.key_optional,
        "readsStructure": supplier.reads_structure,
        "note": supplier.note,
        "models": [
            {"id": model["id"], "ref": model_ref(provider, model), "label": model["label"]}
            for model in provider["models"]
        ],
        "status": {
            **status,
            "check": check,
        },
    }


def overview(request: Request) -> dict[str, Any]:
    config = _config(service_settings(request).tts())
    registries = _registries(request)
    providers = providers_in_use(config, *registries)
    roles = []
    for role in ROLES:
        choice = config["roles"].get(role.id) or {}
        _, problem = resolve(config, *registries, role=role.id)
        found = find_model(providers, choice.get("model"))
        roles.append(
            {
                "id": role.id,
                "label": role.label,
                "description": role.description,
                "model": choice.get("model"),
                # The voice and language of the chosen model's supplier.
                "kind": found[0]["kind"] if found else None,
                "options": choice.get("options") or {},
                "autoRead": bool(choice.get("autoRead")),
                "problem": problem if choice.get("model") else None,
            }
        )
    answers = next(role for role in roles if role["id"] == "answers")
    _, answers_problem = resolve(config, *registries)
    store = service_settings(request)
    return {
        "persisted": store.persisted,
        # For the Listen button: read by itself, and why it cannot read (null when it can).
        "autoRead": answers["autoRead"],
        "problem": answers_problem,
        "providers": [
            _provider_out(
                provider, registries,
                store.provider_check("tts", provider["id"], _fingerprint(provider, registries)),
            )
            for provider in providers
        ],
        "roles": roles,
        "presets": [tts_providers.describe(supplier) for supplier in PROVIDERS.values()],
        "cache": _service(request).stats(),
    }


def _mutate_providers(
    request: Request,
    mutate: Callable[[list[dict[str, Any]]], None] | None = None,
    *,
    role_changes: dict[str, dict[str, Any]] | None = None,
) -> dict[str, Any]:
    registries = _registries(request)

    def apply(saved: dict[str, Any] | None) -> dict[str, Any]:
        config = _config(saved)
        previous = providers_in_use(config, *registries)
        providers = list(previous)
        roles = config["roles"]
        changes = dict(role_changes or {})
        if mutate:
            mutate(providers)
            # A removed model moves to the first remaining voice, or turns off.
            first = next((model_ref(p, m) for p in providers for m in p["models"]), None)
            for role_id, choice in roles.items():
                if choice.get("model") and not find_model(providers, choice["model"]):
                    changes[role_id] = {"model": first}

        for role_id, change in changes.items():
            current = roles.get(role_id) or {}
            merged = {**current, **change}
            if "model" in change and change["model"] != current.get("model"):
                before = find_model(previous, current.get("model"))
                after = find_model(providers, change["model"])
                if "options" not in change and not (
                    before and after and before[0]["kind"] == after[0]["kind"]
                ):
                    # Voice settings belong to the supplier that defines them.
                    merged["options"] = {}
            roles[role_id] = merged
        return clean_config({"providers": providers, "roles": roles})

    try:
        service_settings(request).mutate_tts_providers(apply)
    except TtsConfigError as error:
        raise HTTPException(422, str(error)) from error
    except OSError as error:
        raise HTTPException(503, "The settings could not be saved to disk") from error
    return overview(request)


# Routes ------------------------------------------------------------------------


@router.get("/settings/tts")
def get_tts(request: Request) -> dict[str, Any]:
    require_desktop_owner(request, OWNER_REQUIRED)
    return overview(request)


@router.post("/settings/tts/providers", status_code=201)
def create_provider(payload: ProviderIn, request: Request) -> dict[str, Any]:
    require_desktop_owner(request, OWNER_REQUIRED)
    supplier = PROVIDERS.get(payload.kind or "")
    if supplier is None:
        raise HTTPException(422, "Choose a kind of provider.")

    def add(providers: list[dict[str, Any]]) -> None:
        provider = clean_provider(
            {
                "kind": payload.kind,
                "name": unique_provider_name(payload.name or supplier.name, providers),
                "baseUrl": payload.base_url or supplier.base_url,
                "apiKey": payload.api_key,
                "models": payload.models,
            },
            {provider["id"] for provider in providers},
        )
        providers.append(provider)

    return _mutate_providers(request, add)


@router.put("/settings/tts/providers/{provider_id}")
def update_provider(provider_id: str, payload: ProviderIn, request: Request) -> dict[str, Any]:
    require_desktop_owner(request, OWNER_REQUIRED)
    changes = payload.model_dump(exclude_unset=True)

    def update(providers: list[dict[str, Any]]) -> None:
        _, index = find_provider(providers, provider_id)
        providers[index] = clean_provider(edit_provider(providers[index], changes))

    return _mutate_providers(request, update)


@router.delete("/settings/tts/providers/{provider_id}")
def delete_provider(provider_id: str, request: Request) -> dict[str, Any]:
    require_desktop_owner(request, OWNER_REQUIRED)

    def remove(providers: list[dict[str, Any]]) -> None:
        _, index = find_provider(providers, provider_id)
        del providers[index]

    return _mutate_providers(request, remove)


@router.put("/settings/tts/roles")
def save_roles(payload: RolesIn, request: Request) -> dict[str, Any]:
    require_desktop_owner(request, OWNER_REQUIRED)
    return _mutate_providers(request, role_changes=payload.roles)


@router.post("/settings/tts/sample")
async def sample(payload: SampleIn, request: Request) -> Response:
    """Hear a voice before keeping it: a provider being edited, or the Answers job."""

    require_desktop_owner(request, OWNER_REQUIRED)
    registries = _registries(request)
    config = _config(service_settings(request).tts())
    providers = providers_in_use(config, *registries)
    answers = config["roles"].get("answers") or {}
    chosen = find_model(providers, answers.get("model"))
    if payload.provider_id:
        provider = next((p for p in providers if p["id"] == payload.provider_id), None)
        if provider is None:
            raise HTTPException(404, "There is no such provider")
        changes = payload.model_dump(exclude_unset=True, include={"base_url", "api_key", "models"})
        draft = edit_provider(provider, changes)
        try:
            provider = clean_provider(draft)
        except TtsConfigError as error:
            raise HTTPException(422, str(error)) from error
        model = payload.model or (provider["models"][0]["id"] if provider["models"] else None)
        same = chosen is not None and chosen[0]["kind"] == provider["kind"]
        options = payload.options or (answers.get("options") if same else None)
    elif chosen is not None:
        provider, found = chosen
        model = payload.model or found["id"]
        options = {**(answers.get("options") or {}), **(payload.options or {})}
    else:
        raise HTTPException(422, "Choose a voice in Settings → Models & Voice.")
    if not model:
        raise HTTPException(422, f"{provider['name']} has no model yet. Add one first.")
    try:
        resolved, problem = resolve_model(provider, model, options, *registries)
    except TtsConfigError as error:
        raise HTTPException(422, str(error)) from error
    if resolved is None:
        raise HTTPException(422, problem)
    # Freeze both the clip's real credential and its model directory before the network call.
    # A model typed for this preview alone has no saved connection to credit.
    tested = provider_fingerprint(provider, resolved.config.api_key)
    configured = any(item["id"] == model for item in provider["models"])
    try:
        audio = await _service(request).sample(resolved)
    except TtsError as error:
        if configured:
            _record(request, provider["id"], tested, error)
        raise HTTPException(502, str(error)) from error
    if configured:
        _record(request, provider["id"], tested, None)
    return Response(audio, media_type="audio/wav")


@router.delete("/settings/tts/cache")
def clear_cache(request: Request) -> dict[str, Any]:
    require_desktop_owner(request, OWNER_REQUIRED)
    _service(request).clear()
    return overview(request)


@router.post("/sessions/{session_id}/messages/{message_id}/speech/begin")
async def begin_speech(
    session_id: str, message_id: str, request: Request, fresh: bool = False
) -> dict[str, Any]:
    """Find the kept clip or start a reading whose parts play as they arrive."""

    require_desktop_owner(request, OWNER_REQUIRED)
    resolved, problem = resolve(_config(service_settings(request).tts()), *_registries(request))
    if resolved is None:
        raise HTTPException(409, problem)
    try:
        begun = await _service(request).begin(
            session_id, message_id, resolved, request.app.state.models, fresh
        )
    except SpeechNotFound as error:
        raise HTTPException(404, str(error)) from error
    except TtsError as error:
        raise HTTPException(502, str(error)) from error
    if begun.clip is not None:
        return {"clip": _clip_out(begun.clip), "jobId": None, "parts": 1}
    assert begun.job is not None
    return {"clip": None, "jobId": begun.job.id, "parts": len(begun.job.pieces)}


@router.get("/speech/jobs/{job_id}/parts/{index}")
async def job_part(job_id: str, index: int, request: Request) -> Response:
    """One part of an answer being made; waits until it exists."""

    require_desktop_owner(request, OWNER_REQUIRED)
    try:
        audio = await _service(request).job_part(job_id, index)
    except SpeechNotFound as error:
        raise HTTPException(404, str(error)) from error
    except TtsError as error:
        raise HTTPException(502, str(error)) from error
    return Response(audio, media_type="audio/wav")


@router.get("/speech/jobs/{job_id}/script")
def job_script(job_id: str, request: Request) -> dict[str, str]:
    """What is being spoken, while the answer is still being made."""

    require_desktop_owner(request, OWNER_REQUIRED)
    try:
        return {"script": _service(request).job_script(job_id)}
    except SpeechNotFound as error:
        raise HTTPException(404, str(error)) from error


@router.get("/speech/clips/{clip_id}/audio")
def clip_audio(clip_id: str, request: Request) -> Response:
    require_desktop_owner(request, OWNER_REQUIRED)
    try:
        path = _service(request).audio_path(clip_id)
    except SpeechNotFound as error:
        raise HTTPException(404, str(error)) from error
    # Clips kept before Gunther repaired Qwen's sizes are repaired as they are sent.
    return Response(repair_wav(path.read_bytes()), media_type="audio/wav")


@router.get("/speech/clips/{clip_id}/script")
def clip_script(clip_id: str, request: Request) -> dict[str, str]:
    """What was spoken, for people who want to check how a table was described."""

    require_desktop_owner(request, OWNER_REQUIRED)
    try:
        return {"script": _service(request).script_of(clip_id)}
    except SpeechNotFound as error:
        raise HTTPException(404, str(error)) from error
