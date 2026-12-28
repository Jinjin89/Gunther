"""Shared provider edits and fingerprints used by the settings routes."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Iterable, Mapping
from typing import Any

from fastapi import HTTPException

from gunther.model_profiles import provider_origin


def find_provider(
    providers: Iterable[dict[str, Any]], provider_id: str
) -> tuple[list[dict[str, Any]], int]:
    drafts = [dict(provider) for provider in providers]
    for index, provider in enumerate(drafts):
        if provider["id"] == provider_id:
            return drafts, index
    raise HTTPException(404, "There is no such provider")


def unique_provider_name(name: str, providers: list[dict[str, Any]]) -> str:
    names = {provider["name"] for provider in providers}
    if name not in names:
        return name
    number = 2
    while f"{name} {number}" in names:
        number += 1
    return f"{name} {number}"


def edit_provider(
    current: dict[str, Any], changes: Mapping[str, Any], *, key_required: bool = False,
) -> dict[str, Any]:
    fields = {
        "name": "name", "base_url": "baseUrl", "api_key": "apiKey",
        "models": "models", "api": "api",
    }
    draft = {**current, **{saved: changes[key] for key, saved in fields.items() if key in changes}}
    if "base_url" in changes and current.get("apiKey"):
        origin = provider_origin(str(draft.get("baseUrl") or "").strip())
        if origin is None or origin != provider_origin(current["baseUrl"]):
            # An omitted secret only means "keep" on the same origin.
            draft["apiKey"] = changes.get("api_key")
            if key_required and not draft["apiKey"]:
                raise HTTPException(422, "Enter an API key for the new server address.")
    return draft


def provider_fingerprint(provider: dict[str, Any], key: str | None) -> str:
    """The saved fingerprint format for model and transcription checks."""

    fields = {
        "kind": provider["kind"],
        "baseUrl": provider["baseUrl"],
        "key": key,
        "models": [model["id"] for model in provider["models"]],
    }
    # Speech shares this helper and has no wire API or thinking dialect.
    if "api" in provider:
        fields["api"] = provider["api"]
        fields["dialects"] = [model.get("dialect") for model in provider["models"]]
    return hashlib.sha256(json.dumps(fields, sort_keys=True).encode()).hexdigest()
