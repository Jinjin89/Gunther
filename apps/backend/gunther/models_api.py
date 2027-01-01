"""Language model providers and jobs, set up in Settings → Models (see model_registry).

The desktop owner sets them up; any signed-in device may list the models that
are ready, to pick one in Ask. Keys never leave the backend.
"""

import asyncio
from collections.abc import Callable
from dataclasses import replace
from typing import Any

from fastapi import APIRouter, HTTPException, Request

from gunther import model_registry
from gunther.model_profiles import (
    DIALECTS,
    EFFORT_LABELS,
    EFFORTS,
    Effort,
    ResolvedWireApi,
    WireApi,
    profile_for,
    resolve_wire_api,
)
from gunther.model_registry import PRESETS, ROLES, Registry, RegistryError
from gunther.provider_settings import (
    edit_provider,
    find_provider,
    provider_fingerprint,
    unique_provider_name,
)
from gunther.schemas import ApiModel
from gunther.service_settings import list_models, probe_provider_tools, secret_hint
from gunther.settings_api_common import require_desktop_owner, service_settings

OWNER_REQUIRED = "Models can only be set up on the desktop"
router = APIRouter()


class ProviderIn(ApiModel):
    kind: str | None = None
    name: str | None = None
    base_url: str | None = None
    api: WireApi = "auto"
    wire_api: ResolvedWireApi | None = None
    probe_tools: bool = False
    effort: Effort | None = None
    # Omitted keeps the saved key only on the same origin. Empty removes it.
    api_key: str | None = None
    # Each an id, or {id, label, vision, dialect}.
    models: list[Any] | None = None


class RolesIn(ApiModel):
    roles: dict[str, dict[str, Any]]


def _registry(request: Request) -> Registry:
    return request.app.state.model_registry


def _settings(request: Request):
    return request.app.state.settings


def _levels(dialect_id: str) -> list[dict[str, str]]:
    dialect = DIALECTS[dialect_id]
    return [{"id": level, "label": dialect.name(level)} for level in dialect.levels]


def _provider_out(provider: dict[str, Any], request: Request) -> dict[str, Any]:
    registry, settings = _registry(request), _settings(request)
    preset = PRESETS[provider["kind"]]
    key, source = model_registry.provider_key(provider, settings)
    if registry.from_environment and source == "saved":
        source = "environment"
    ready = bool(key) or preset.key_optional
    check = service_settings(request).provider_check(
        "provider", provider["id"], provider_fingerprint(provider, key)
    )
    api = provider.get("api", "auto")
    probe = (check or {}).get("toolProbe") or {}
    verified = probe.get("wireApi") if probe.get("ok") else None
    wire = resolve_wire_api(provider["kind"], provider["baseUrl"], api, verified)
    if not ready:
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
    models = []
    for model in provider["models"]:
        built_in = profile_for(provider["kind"], model["id"])
        profile = profile_for(
            provider["kind"], model["id"], dialect=model["dialect"], vision=model["vision"]
        )
        models.append(
            {
                "id": model["id"],
                "ref": f"{provider['id']}/{model['id']}",
                "label": model["label"],
                "vision": profile.vision,
                "visionBuiltIn": built_in.vision,
                "dialect": profile.dialect.id,
                "dialectBuiltIn": built_in.dialect.id,
                "levels": _levels(profile.dialect.id),
            }
        )
    return {
        "id": provider["id"],
        "name": provider["name"],
        "kind": provider["kind"],
        "baseUrl": provider["baseUrl"],
        "api": api,
        "wireApi": wire,
        "keySet": bool(key),
        "keyHint": secret_hint(key),
        "keySource": source,
        "keyOptional": preset.key_optional,
        "note": preset.note,
        "models": models,
        "status": {
            **status,
            "check": check,
        },
    }


def _roles_out(request: Request) -> list[dict[str, Any]]:
    registry, settings = _registry(request), _settings(request)
    infos = {
        info.ref: (info, problem)
        for info, problem in model_registry.model_infos(registry, settings)
    }
    out = []
    for role in ROLES:
        choice = registry.roles.get(role.id, {"model": None, "effort": role.effort})
        found = infos.get(choice["model"] or "")
        if choice["model"] is None:
            problem = "Choose a model."
        elif found is None:
            problem = "Its model was removed. Choose another."
        else:
            problem = found[1]
            if problem is None and role.needs_vision and not found[0].vision:
                problem = f"{found[0].label} cannot see images; photos will be read as text."
        out.append(
            {
                "id": role.id,
                "label": role.label,
                "description": role.description,
                "needsVision": role.needs_vision,
                "model": choice["model"],
                "effort": choice["effort"],
                "problem": problem,
            }
        )
    return out


def models_overview(request: Request) -> dict[str, Any]:
    registry = _registry(request)
    return {
        "persisted": service_settings(request).persisted,
        "fromEnvironment": registry.from_environment,
        "providers": [_provider_out(provider, request) for provider in registry.providers],
        "roles": _roles_out(request),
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
        "dialects": [
            {"id": dialect.id, "label": dialect.label, "levels": _levels(dialect.id)}
            for dialect in DIALECTS.values()
        ],
        "efforts": [{"id": effort, "label": EFFORT_LABELS[effort]} for effort in EFFORTS],
    }


def _mutate_providers(
    request: Request,
    mutate: Callable[[list[dict[str, Any]]], None] | None = None,
    *,
    role_changes: dict[str, dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Resolve provider IDs and job selections against one locked settings draft."""

    def apply(providers: list[dict[str, Any]], roles: dict[str, dict[str, Any]]) -> None:
        if mutate:
            mutate(providers)
        refs = {f"{p['id']}/{m['id']}" for p in providers for m in p["models"]}
        if role_changes is not None:
            for role_id, choice in role_changes.items():
                if choice["model"] is not None and choice["model"] not in refs:
                    label = model_registry.ROLE_BY_ID[role_id].label
                    raise RegistryError(f"{label}: that model is not set up.")
            roles.update(role_changes)
            return

        # Keep the existing first-model fallback, including the vision requirement.
        defaults = model_registry.default_roles(providers)
        for role_id, choice in roles.items():
            if choice.get("model") not in refs:
                roles[role_id] = {**defaults[role_id], "effort": choice["effort"]}

    registry = _registry(request)
    try:
        service_settings(request).mutate_model_providers(
            apply, fallback_providers=registry.providers, fallback_roles=registry.roles
        )
    except RegistryError as error:
        raise HTTPException(422, str(error)) from error
    except OSError as error:
        raise HTTPException(503, "The settings could not be saved to disk") from error
    return models_overview(request)


# Routes ------------------------------------------------------------------------


@router.get("/models")
def list_ready_models(request: Request) -> dict[str, Any]:
    """The models Ask can use now, for the model menu. No keys, no addresses."""

    models = request.app.state.models
    ask = models.for_role("ask")
    return {
        "models": [
            {
                "ref": info.ref,
                "provider": info.provider_name,
                "label": info.label,
                "display": info.display,
                "vision": info.vision,
                "levels": _levels(info.profile.dialect.id),
            }
            for info in models.models
        ],
        "default": {"model": ask[0].ref, "effort": ask[1]} if ask else None,
        "efforts": [{"id": effort, "label": EFFORT_LABELS[effort]} for effort in EFFORTS],
    }


@router.get("/settings/models")
def get_models(request: Request) -> dict[str, Any]:
    require_desktop_owner(request, OWNER_REQUIRED)
    return models_overview(request)


@router.post("/settings/providers", status_code=201)
def create_provider(payload: ProviderIn, request: Request) -> dict[str, Any]:
    require_desktop_owner(request, OWNER_REQUIRED)
    preset = PRESETS.get(payload.kind or "")
    if preset is None:
        raise HTTPException(422, "Choose a kind of provider.")

    def add(providers: list[dict[str, Any]]) -> None:
        raw = {
            "kind": payload.kind,
            "name": payload.name or unique_provider_name(preset.name, providers),
            "baseUrl": payload.base_url or preset.base_url,
            "api": payload.api,
            "apiKey": payload.api_key,
            "models": payload.models if payload.models is not None else list(preset.models),
        }
        provider = model_registry.clean_provider(raw, {p["id"] for p in providers})
        providers.append(provider)

    return _mutate_providers(request, add)


def _edited_provider(current: dict[str, Any], payload: ProviderIn) -> dict[str, Any]:
    """Test and Save must use the same URL and inherited credential."""
    changes = payload.model_dump(exclude_unset=True)
    if changes.get("models") is None:
        changes.pop("models", None)
    draft = edit_provider(
        current, changes, key_required=not PRESETS[current["kind"]].key_optional,
    )
    try:
        return model_registry.clean_provider(draft)
    except RegistryError as error:
        raise HTTPException(422, str(error)) from error


@router.put("/settings/providers/{provider_id}")
def update_provider(provider_id: str, payload: ProviderIn, request: Request) -> dict[str, Any]:
    require_desktop_owner(request, OWNER_REQUIRED)

    def update(providers: list[dict[str, Any]]) -> None:
        _, index = find_provider(providers, provider_id)
        providers[index] = _edited_provider(providers[index], payload)

    return _mutate_providers(request, update)


@router.delete("/settings/providers/{provider_id}")
def delete_provider(provider_id: str, request: Request) -> dict[str, Any]:
    require_desktop_owner(request, OWNER_REQUIRED)

    def remove(providers: list[dict[str, Any]]) -> None:
        _, index = find_provider(providers, provider_id)
        del providers[index]

    return _mutate_providers(request, remove)


@router.put("/settings/model-roles")
def save_roles(payload: RolesIn, request: Request) -> dict[str, Any]:
    require_desktop_owner(request, OWNER_REQUIRED)
    try:
        changes = model_registry.clean_roles(payload.roles)
    except RegistryError as error:
        raise HTTPException(422, str(error)) from error
    return _mutate_providers(request, role_changes=changes)


async def _test(
    request: Request, provider: dict[str, Any], payload: ProviderIn,
) -> dict[str, Any]:
    key, _ = model_registry.provider_key(provider, _settings(request))
    optional = PRESETS[provider["kind"]].key_optional
    fingerprint = provider_fingerprint(provider, key)
    checked = service_settings(request).provider_check("provider", provider["id"], fingerprint)
    probe = (checked or {}).get("toolProbe") or {}
    candidate = probe.get("wireApi") if probe.get("ok") or probe.get("models") else None
    if payload.probe_tools and payload.wire_api:
        candidate = payload.wire_api
    wire = resolve_wire_api(provider["kind"], provider["baseUrl"], provider["api"], candidate)
    arguments = (provider["baseUrl"], key, provider["name"])
    if wire == "messages":
        result, available = await list_models(*arguments, key_optional=optional, wire_api=wire)
    else:
        result, available = await list_models(*arguments, key_optional=optional)
    chosen = [model["id"] for model in provider["models"]]
    missing = [model for model in chosen if available and model not in available]
    warning = result.warning
    if result.ok and missing:
        warning = f"{', '.join(missing)} is not in this account's model list."
    outcome: dict[str, Any] = {
        "ok": result.ok,
        "message": result.message,
        "warning": warning,
        "available": available,
        "fingerprint": fingerprint,
    }
    if payload.probe_tools and result.ok:
        if not chosen:
            outcome["warning"] = "Choose a model to verify tools."
        else:
            registry = Registry([provider], {}, False)
            effort = payload.effort or _registry(request).roles.get("ask", {}).get("effort", "high")
            results = {}
            # Each model must demonstrate its own call ID and nonce replay on this API.
            for info, _ in model_registry.model_infos(registry, _settings(request)):
                target = replace(info, api=wire, capabilities=None)
                tested = await asyncio.to_thread(probe_provider_tools, target, effort=effort)
                results[info.model_id] = tested
            passed = all(entry["ok"] for entry in results.values())
            probe = {"ok": passed, "wireApi": wire, "nativeTools": passed, "models": results}
            outcome["toolProbe"] = probe
            if not passed:
                outcome["warning"] = "Some models could not verify tool calls and replay."
    outcome["wireApi"] = wire
    outcome["probedApi"] = probe.get("wireApi") if probe.get("ok") else None
    if probe:
        outcome["probe"] = probe
        outcome["nativeTools"] = probe["ok"]
        outcome["models"] = probe.get("models", {})
    return outcome


def _check_entry(outcome: dict[str, Any]) -> dict[str, Any]:
    # Keep only the fingerprint-bound evidence, excluding the account's model directory.
    return {
        field: outcome[field]
        for field in ("ok", "message", "warning", "fingerprint", "toolProbe")
        if field in outcome
    }


@router.post("/settings/providers/test")
async def test_new_provider(payload: ProviderIn, request: Request) -> dict[str, Any]:
    """Try a provider before adding it; lists the models it offers."""

    require_desktop_owner(request, OWNER_REQUIRED)
    preset = PRESETS.get(payload.kind or "")
    if preset is None:
        raise HTTPException(422, "Choose a kind of provider.")
    try:
        provider = model_registry.clean_provider(
            {
                "kind": payload.kind,
                "name": payload.name or preset.name,
                "baseUrl": payload.base_url or preset.base_url,
                "api": payload.api,
                "apiKey": payload.api_key,
                "models": payload.models if payload.models is not None else list(preset.models),
            }
        )
    except RegistryError as error:
        raise HTTPException(422, str(error)) from error
    outcome = await _test(request, provider, payload)
    if "toolProbe" in outcome:
        service_settings(request).remember_model_probe(_check_entry(outcome))
    outcome.pop("fingerprint")
    return outcome


@router.post("/settings/providers/{provider_id}/test")
async def test_provider(provider_id: str, payload: ProviderIn, request: Request) -> dict[str, Any]:
    """Try a provider with the values on screen; a saved one's result is kept."""

    require_desktop_owner(request, OWNER_REQUIRED)
    providers, index = find_provider(_registry(request).providers, provider_id)
    draft = _edited_provider(providers[index], payload)
    outcome = await _test(request, draft, payload)
    store = service_settings(request)

    def current() -> str | None:
        saved, _ = store.models()
        providers = _registry(request).providers if saved is None else saved
        active = next((item for item in providers if item["id"] == provider_id), None)
        return provider_fingerprint(active, active.get("apiKey")) if active else None

    store.record_provider_check(
        "provider", provider_id, _check_entry(outcome), current=current,
    )
    outcome.pop("fingerprint")
    return {**outcome, "overview": models_overview(request)}
