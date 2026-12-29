"""Run the real service with a test model for the headless desktop journey."""

import json
from typing import Any

from fake_models import (
    FakeProvider,
    _audit_report,
    _body,
    _json_dicts,
    _messages,
    _passages,
    agent_replies,
)
from fastapi import FastAPI

from gunther.config import Settings
from gunther.main import create_app
from gunther.model_registry import ROLES, clean_provider
from gunther.service_settings import ServiceSettingsStore


def _cite_available_evidence(request: dict[str, Any]) -> str:
    refs = _passages(request)
    if not refs:
        return "No evidence found."
    return "Retrieved evidence " + "".join(f"[{ref}]" for ref in sorted(refs)) + "."


def _smoke_reply(fallback: Any):
    def reply(request: dict[str, Any]) -> Any:
        messages = _messages(request)
        system = _body(messages[0].get("content")) if messages else ""
        if 'or {"answer":"..."}' in system:
            last = messages[-1]
            if last["role"] == "user":
                for data in _json_dicts(_body(last.get("content"))):
                    if "draftHash" in data and "claims" in data:
                        args = _audit_report(request, data, None)
                        return json.dumps({"calls": [{"name": "report_checks", "args": args}]})
            return json.dumps({"answer": _cite_available_evidence(request)})
        return fallback(request)

    return reply


def create_smoke_app() -> FastAPI:
    settings = Settings(_env_file=None, auth_token=None)
    provider = clean_provider({
        "kind": "compatible",
        "name": "Browser smoke provider with a long name",
        "baseUrl": "https://fixture.invalid/v1",
        "apiKey": "smoke-test-key",
        "models": [{"id": "smoke", "label": "A model with a long display name"}],
    })
    model_ref = f"{provider['id']}/smoke"
    store = ServiceSettingsStore(settings.service_settings_file)
    store.save_models(
        providers=[provider],
        roles={
            role.id: {"model": model_ref if role.id == "ask" else None, "effort": role.effort}
            for role in ROLES
        },
    )
    fallback = agent_replies(_cite_available_evidence, {"action": "answer"})
    fake = FakeProvider(_smoke_reply(fallback))
    return create_app(settings, service_settings=store, model_client_factory=fake.factory)
