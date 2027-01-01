"""Transcription providers and jobs, set up in Settings → Models & Voice (see speech_registry).

The desktop owner sets them up. Keys never leave the backend.
"""

from collections.abc import Callable
from typing import Any

import httpx
from fastapi import APIRouter, HTTPException, Request
from pydantic import Field

from gunther import speech_registry
from gunther.provider_settings import (
    edit_provider,
    find_provider,
    provider_fingerprint,
    unique_provider_name,
)
from gunther.realtime import try_qwen_live
from gunther.schemas import ApiModel
from gunther.service_settings import CheckResult, list_models, secret_hint
from gunther.settings_api_common import require_desktop_owner, service_settings
from gunther.speech_registry import PRESETS, ROLES, Registry, SpeechError
from gunther.transcription import (
    ASR_HTTP_ERRORS,
    qwen_root,
    sensevoice_health,
    try_deepseek_asr,
    try_multipart_asr,
    try_qwen_model,
)

OWNER_REQUIRED = "Transcription can only be set up on the desktop"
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
    roles: dict[str, dict[str, Any]] = Field(default_factory=dict)
    vocabulary: list[str] | None = None


def _registry(request: Request) -> Registry:
    return request.app.state.speech_registry


def _model_out(provider: dict[str, Any], model: dict[str, Any]) -> dict[str, Any]:
    caps = speech_registry.resolve_capabilities(provider["kind"], model["id"])
    return {
        "id": model["id"],
        "ref": speech_registry.model_ref(provider, model),
        "label": model["label"],
        "supportsLive": caps.supports_live,
        "hintMode": caps.hint_mode,
        "maxClipMs": caps.max_clip_ms,
        "maxUploadBytes": caps.max_upload_bytes,
        "defaultLanguages": list(caps.default_languages),
        "audioProblem": caps.audio_problem,
        "acceptsHints": caps.accepts_hints,
        "acceptsLanguage": caps.accepts_language,
        "supportsUpload": caps.supports_upload,
        "supportsRecheck": caps.supports_recheck,
    }


def _provider_out(provider: dict[str, Any], request: Request) -> dict[str, Any]:
    registry = _registry(request)
    preset = PRESETS[provider["kind"]]
    key = provider.get("apiKey")
    effective_key, source, shared = speech_registry.key_details(
        provider, registry.shared, from_environment=registry.from_environment
    )
    check = service_settings(request).provider_check(
        "speech", provider["id"], provider_fingerprint(provider, effective_key)
    )
    problem = speech_registry.problem_with(provider, registry.shared)
    if problem:
        status = {"state": "not_configured", "summary": "Needs an API key."}
    elif check and not check["ok"]:
        status = {"state": "error", "summary": check["message"]}
    else:
        count = len(provider["models"])
        status = {
            "state": "configured" if count else "not_configured",
            "summary": f"{count} model{'s' if count != 1 else ''}"
            if count
            else "Add a model to use it.",
        }
    return {
        "id": provider["id"],
        "name": provider["name"],
        "kind": provider["kind"],
        "baseUrl": provider["baseUrl"],
        "keySet": bool(key),
        "keyHint": secret_hint(key),
        "keySource": source,
        "sharedFrom": shared,
        "keyShared": shared is not None,
        "allowsCustomModels": preset.fixed_model is None,
        "acceptsApiKey": preset.accepts_api_key,
        "keyOptional": preset.key_optional,
        "note": preset.note,
        "models": [_model_out(provider, model) for model in provider["models"]],
        "status": {
            **status,
            "check": check,
        },
    }


def _roles_out(request: Request) -> list[dict[str, Any]]:
    registry = _registry(request)
    out = []
    for role in ROLES:
        choice = registry.roles.get(role.id) or {}
        resolved, problem = speech_registry.resolve(registry, role.id)
        disabled = choice.get("disabled") is True and not choice.get("model")
        out.append(
            {
                "id": role.id,
                "label": role.label,
                "description": role.description,
                "model": choice.get("model"),
                "stream": bool(choice.get("stream", role.stream)),
                "language": choice.get("language") or "",
                "disabled": disabled,
                "problem": None if resolved or disabled else problem,
                **(
                    {"checkAgain": speech_registry.check_again(registry)}
                    if role.id == "recording"
                    else {}
                ),
            }
        )
    return out


def speech_overview(request: Request) -> dict[str, Any]:
    registry = _registry(request)
    return {
        "persisted": service_settings(request).persisted,
        "fromEnvironment": registry.from_environment,
        "providers": [_provider_out(provider, request) for provider in registry.providers],
        "roles": _roles_out(request),
        "vocabulary": list(registry.vocabulary),
        "presets": [
            {
                "kind": kind,
                "name": preset.name,
                "baseUrl": preset.base_url,
                "models": list(preset.models),
                "keyOptional": preset.key_optional,
                "note": preset.note,
            }
            for kind, preset in PRESETS.items()
        ],
    }


def _mutate_providers(
    request: Request, mutate: Callable[[list[dict[str, Any]]], None]
) -> dict[str, Any]:
    registry = _registry(request)
    try:
        service_settings(request).mutate_speech_providers(
            mutate, fallback_providers=registry.providers, fallback_roles=registry.roles,
            shared=registry.shared,
        )
    except SpeechError as error:
        raise HTTPException(422, str(error)) from error
    except OSError as error:
        raise HTTPException(503, "The settings could not be saved to disk") from error
    return speech_overview(request)


# Routes ------------------------------------------------------------------------


@router.get("/settings/speech")
def get_speech(request: Request) -> dict[str, Any]:
    require_desktop_owner(request, OWNER_REQUIRED)
    return speech_overview(request)


@router.post("/settings/speech/providers", status_code=201)
def create_provider(payload: ProviderIn, request: Request) -> dict[str, Any]:
    require_desktop_owner(request, OWNER_REQUIRED)
    preset = PRESETS.get(payload.kind or "")
    if preset is None:
        raise HTTPException(422, "Choose a kind of provider.")

    def add(providers: list[dict[str, Any]]) -> None:
        provider = speech_registry.clean_provider(
            {
                "kind": payload.kind,
                "name": unique_provider_name(payload.name or preset.name, providers),
                "baseUrl": payload.base_url or preset.base_url,
                "apiKey": payload.api_key,
                "models": payload.models if payload.models is not None else list(preset.models),
            },
            {provider["id"] for provider in providers},
        )
        providers.append(provider)

    return _mutate_providers(request, add)


@router.put("/settings/speech/providers/{provider_id}")
def update_provider(provider_id: str, payload: ProviderIn, request: Request) -> dict[str, Any]:
    require_desktop_owner(request, OWNER_REQUIRED)
    changes = payload.model_dump(exclude_unset=True)

    def update(providers: list[dict[str, Any]]) -> None:
        _, index = find_provider(providers, provider_id)
        draft = edit_provider(providers[index], changes)
        providers[index] = speech_registry.clean_provider(draft)

    return _mutate_providers(request, update)


@router.delete("/settings/speech/providers/{provider_id}")
def delete_provider(provider_id: str, request: Request) -> dict[str, Any]:
    require_desktop_owner(request, OWNER_REQUIRED)

    def remove(providers: list[dict[str, Any]]) -> None:
        _, index = find_provider(providers, provider_id)
        del providers[index]

    return _mutate_providers(request, remove)


@router.put("/settings/speech/roles")
def save_roles(payload: RolesIn, request: Request) -> dict[str, Any]:
    require_desktop_owner(request, OWNER_REQUIRED)
    cleaned_vocab: list[str] | None = None
    try:
        changes = speech_registry.clean_roles(payload.roles)
        if payload.vocabulary is not None:
            cleaned_vocab = speech_registry.clean_vocabulary(payload.vocabulary)
    except SpeechError as error:
        raise HTTPException(422, str(error)) from error
    registry = _registry(request)
    try:
        service_settings(request).save_speech_roles(
            changes,
            fallback_providers=registry.providers,
            fallback_roles=registry.roles,
            vocabulary=cleaned_vocab,
        )
    except SpeechError as error:
        raise HTTPException(422, str(error)) from error
    except OSError as error:
        raise HTTPException(503, "The settings could not be saved to disk") from error
    return speech_overview(request)


_CONNECTION_ERROR = "Could not reach the speech service. Check your proxy and address settings."


async def _test(provider: dict[str, Any], api_key: str | None) -> dict[str, Any]:
    """Report the final state of every selected model in configuration order."""

    chosen = [item["id"] for item in provider.get("models", [])]
    checks: dict[str, CheckResult] = {}
    for model in chosen:
        if problem := speech_registry.model_problem(provider["kind"], model):
            checks[model] = CheckResult(False, problem)
    ready = [model for model in chosen if model not in checks]
    try:
        if chosen and not ready:
            service = next(iter(checks.values()))
        else:
            service = await _check_speech(provider, api_key, ready, checks)
    except ASR_HTTP_ERRORS:
        # Keep completed probes and replace transport details with a safe failure.
        service = CheckResult(False, _CONNECTION_ERROR)

    results = [(model, checks.get(model, service)) for model in chosen]
    working = any(check.ok for _, check in results) if results else service.ok
    issues = [
        check.warning if check.ok else check.message
        for _, check in results
        if not check.ok or check.warning
    ]
    details = " ".join(dict.fromkeys(issues)) if issues else service.warning
    return {
        "ok": working,
        "message": service.message if working else details or service.message,
        "warning": details if working else None,
        "models": [
            {"id": model, "ok": check.ok, "message": check.message, "warning": check.warning}
            for model, check in results
        ],
    }


async def _check_speech(
    provider: dict[str, Any], api_key: str | None, chosen: list[str], checks: dict[str, CheckResult]
) -> CheckResult:
    """One provider-wide result supplies the default for models without a separate probe."""

    preset = PRESETS[provider["kind"]]
    wire = preset.wire_format
    base_url = provider["baseUrl"]
    if wire == "sensevoice":
        status = await sensevoice_health(base_url, timeout=4.0)
        if status is None:
            return CheckResult(
                False, "SenseVoice is not answering. Check the server address and service."
            )
        model = str(status.get("model", "sensevoice-small"))
        return CheckResult(True, f"SenseVoice is running ({model}).")
    if wire == "deepseek_asr":
        if not api_key:
            return CheckResult(False, "Add an API key first.")
        async with httpx.AsyncClient(timeout=30.0) as client:
            problem = await try_deepseek_asr(client, base_url, api_key)
        return CheckResult(problem is None, problem or "DeepSeek ASR accepted the test audio.")

    address = f"{qwen_root(base_url)}/compatible-mode/v1" if wire == "dashscope" else base_url
    result, listed = await list_models(
        address, api_key, provider["name"], key_optional=preset.key_optional
    )
    if not chosen or result.key_rejected:
        return result
    can_probe = bool(api_key) and (wire == "dashscope" or preset.probe_missing_models)
    if not can_probe:
        if not result.ok:
            return result
        if not listed:
            return CheckResult(
                True, "Connected to the server.",
                warning="The server listed no models. The selected models could not be verified.",
            )
        for model in chosen:
            if model not in listed:
                checks[model] = CheckResult(
                    False, f"{model} is not in this account's model list."
                )
        return result

    connected = CheckResult(True, "Connected to the selected transcription service.")
    async with httpx.AsyncClient(timeout=30.0) as client:
        for model in chosen:
            try:
                if wire == "dashscope":
                    caps = speech_registry.resolve_capabilities(provider["kind"], model)
                    checks[model] = await _probe_pair(client, base_url, api_key, model, caps)
                elif model not in listed:
                    problem = await try_multipart_asr(client, base_url, api_key, model)
                    if problem:
                        checks[model] = CheckResult(False, problem)
            except ASR_HTTP_ERRORS:
                checks[model] = CheckResult(False, _CONNECTION_ERROR)
    return connected


async def _probe_pair(
    client: httpx.AsyncClient, base_url: str, api_key: str, model: str,
    caps: speech_registry.SpeechCapabilities,
) -> CheckResult:
    """Both transports get a chance. A working half of a pair carries a warning."""

    issues: list[str] = []
    upload_ok = False
    if caps.upload_id:
        failure = await try_qwen_model(client, base_url, api_key, caps.upload_id)
        upload_ok = failure is None
        if failure:
            issues.append(failure)
    live_ok = False
    if caps.live_id:
        failure = await try_qwen_live(base_url, api_key, caps.live_id)
        live_ok = failure is None
        if failure and upload_ok:
            issues.append(
                f"{model}: live text isn't available for this model; "
                "recording will send short pieces instead."
            )
        elif failure:
            issues.append(
                f"{model}: live transcription failed. Check the model and key region."
            )
    details = " ".join(dict.fromkeys(issues)) or None
    if not (live_ok or upload_ok):
        return CheckResult(False, details or "The transcription model did not respond.")
    if live_ok and upload_ok:
        message = "Live transcription and upload both worked."
    elif live_ok:
        message = "Live transcription started."
    else:
        message = "The model accepted the test audio."
    return CheckResult(True, message, warning=details)


@router.post("/settings/speech/providers/{provider_id}/test")
async def test_provider(provider_id: str, payload: ProviderIn, request: Request) -> dict[str, Any]:
    """Try a provider with the values on screen; a saved one's result is kept."""

    require_desktop_owner(request, OWNER_REQUIRED)
    providers, index = find_provider(_registry(request).providers, provider_id)
    current = providers[index]
    changes = payload.model_dump(exclude_unset=True)
    draft = edit_provider(current, changes)
    try:
        draft = speech_registry.clean_provider(draft, for_test=True)
    except SpeechError as error:
        raise HTTPException(422, str(error)) from error
    effective_key = speech_registry.key_for(draft, _registry(request).shared)[0]
    tested = provider_fingerprint(draft, effective_key)
    outcome = await _test(draft, effective_key)
    entry = {k: outcome[k] for k in ("ok", "message", "warning", "models")}
    store = service_settings(request)

    def current_fingerprint() -> str | None:
        saved, _ = store.speech()
        registry = _registry(request)
        providers = registry.providers if saved is None else saved
        active = next((item for item in providers if item["id"] == provider_id), None)
        if active is None:
            return None
        return provider_fingerprint(active, speech_registry.key_for(active, registry.shared)[0])

    store.record_provider_check(
        "speech", provider_id, {**entry, "fingerprint": tested}, current=current_fingerprint,
    )
    return {**outcome, "overview": speech_overview(request)}
