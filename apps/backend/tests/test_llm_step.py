"""Offline wire fixtures for one streamed model step, with no network or credentials."""

from __future__ import annotations

import asyncio
import json
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import openai
import pytest
from fake_models import api_error, model
from fastapi.testclient import TestClient
from openai import OpenAI
from test_models import SIDECAR, settings_for

from gunther import models_api
from gunther.llm import (
    REQUEST_ADMISSION,
    REQUEST_CHARGE,
    Image,
    ModelError,
    ModelGateway,
    ModelInfo,
    StepCall,
    StepEvent,
    StepRequest,
    StepResult,
    ToolSpecWire,
    TruncatedOutputError,
    WireItem,
)
from gunther.main import create_app
from gunther.model_profiles import (
    capabilities_for,
    normalize_provider_base_url,
    profile_for,
    provider_origin,
    resolve_wire_api,
)
from gunther.model_registry import PRESETS, Registry, clean_provider, model_infos
from gunther.provider_settings import edit_provider, provider_fingerprint
from gunther.service_settings import (
    CheckResult,
    ServiceSettingsStore,
    list_models,
    probe_provider_tools,
)

TOOL = ToolSpecWire("lookup", "Fetch one record.", {
    "type": "object", "properties": {"id": {"type": "integer"}},
})
REQUEST = StepRequest(
    "Fixed policy.", (WireItem("user", "Find a record."),), (TOOL,), cache_key="scope",
)
OPENAI = "https://api.openai.com/v1"
ANTHROPIC = "https://api.anthropic.com/v1"


class Streams:
    """Record SDK bodies and deliver exactly one explicit stream per send."""

    def __init__(self, *streams: list[dict[str, Any]] | Exception) -> None:
        self.streams = iter(streams)
        self.sent: list[dict[str, Any]] = []
        self.responses = self
        self.chat = SimpleNamespace(completions=self)

    def create(self, **body: Any) -> list[dict[str, Any]]:
        self.sent.append(body)
        stream = next(self.streams)
        if isinstance(stream, Exception):
            raise stream
        return stream


def chat(delta: dict[str, Any], finish: str | None = None) -> dict[str, Any]:
    return {"choices": [{"delta": delta, "finish_reason": finish}]}


def fragment(index: int, arguments: str, identifier: str | None = None) -> dict[str, Any]:
    part: dict[str, Any] = {"index": index, "function": {"arguments": arguments}}
    if identifier is not None:
        part["id"] = identifier
        part["function"]["name"] = TOOL.name
    return part


def test_profiles_and_exact_official_roots() -> None:
    profile = profile_for("openai", "gpt-6.2-sol")
    assert profile.vision and profile.dialect.id == "reasoning_effort"
    assert normalize_provider_base_url("HTTPS://API.OPENAI.COM:443/v1/") == OPENAI
    assert normalize_provider_base_url("HTTP://LOCALHOST:80/v1///") == "http://localhost/v1"
    assert resolve_wire_api("openai", OPENAI + "/") == "responses"
    assert resolve_wire_api("anthropic", ANTHROPIC) == "messages"
    for url in (
        "http://api.openai.com/v1", "https://api.openai.com.example/v1",
        "https://proxy@api.openai.com/v1", OPENAI + "/proxy", OPENAI + "?a", OPENAI + "#",
        "https://api.openai.com:444/v1", "https://sub.api.openai.com/v1",
    ):
        assert resolve_wire_api("openai", url) == "chat"
    assert resolve_wire_api("compatible", OPENAI) == "chat"
    assert resolve_wire_api("openai", OPENAI, "chat", "messages") == "chat"
    assert resolve_wire_api("openai", OPENAI, probed_api="messages") == "responses"
    assert resolve_wire_api("openai", "https://proxy/v1", probed_api="responses") == "responses"
    core = capabilities_for("compatible", "any", "https://custom/v1")
    assert core.tier == "core" and not core.native_tools and not core.parallel_tools
    probed = capabilities_for("compatible", "any", "https://custom", probed="chat")
    assert probed.native_tools and probed.parallel_tools and probed.tier == "extended"
    assert capabilities_for("compatible", "any", "https://custom", "chat").native_tools
    assert capabilities_for("deepseek", "deepseek-flash", "https://custom").cache_min_tokens == 64
    assert capabilities_for("openai", "gpt-6", OPENAI).cache_ttl_seconds == 1800
    assert capabilities_for("anthropic", "claude", ANTHROPIC).cache_ttl_seconds == 300


def test_api_default_override_and_probe_fingerprint() -> None:
    provider = clean_provider({"kind": "compatible", "models": ["local"]})
    assert provider["api"] == "auto"
    native = clean_provider(edit_provider(provider, {"api": "messages"}))
    assert native["api"] == "messages"
    assert provider_fingerprint(native, None) != provider_fingerprint(provider, None)
    assert provider_fingerprint(native, "key") != provider_fingerprint(native, None)


def test_chat_textless_tool_batch_and_reasoning_round_trip() -> None:
    first = [
        chat({"content": None, "reasoning_content": "keep ", "tool_calls": [
            fragment(0, '{"id":', "a"), fragment(1, '{"id":', "b"),
        ]}),
        chat({"reasoning_content": "this", "tool_calls": [
            fragment(1, "2}"), fragment(0, " 1}"),
        ]}, "tool_calls"),
        {"choices": [], "usage": {"prompt_tokens": 32, "completion_tokens": 13}},
    ]
    sdk = Streams(first, [chat({"content": "Done"}, "stop")])
    chosen = model()
    gateway = ModelGateway([chosen], client_factory=lambda _: sdk)
    result = gateway.step(chosen, REQUEST)
    assert result.text == "" and result.reasoning == "keep this"
    assert [c.arguments for c in result.calls] == [{"id": 1}, {"id": 2}]
    assert result.usage["input"] == 32
    outputs = tuple(WireItem("tool_result", "ok", call_id=c.call_id) for c in result.calls)
    again = replace(REQUEST, items=(
        *REQUEST.items, result.item, *outputs, WireItem("user", "Next"),
    ))
    assert gateway.measure_step(chosen, again).input > gateway.measure_step(chosen, REQUEST).input
    assert gateway.step(chosen, again).text == "Done"
    body = sdk.sent[1]
    assert body["stream"] and body["stream_options"] == {"include_usage": True}
    assert body["tools"][0]["function"]["parameters"] == TOOL.parameters
    assistant = body["messages"][2]
    assert assistant["reasoning_content"] == "keep this"
    assert assistant["tool_calls"][0]["function"]["arguments"] == '{"id": 1}'
    assert [m["tool_call_id"] for m in body["messages"][3:5]] == ["a", "b"]


@pytest.mark.parametrize(
    ("fragments", "finish"),
    [
        ([fragment(0, "{}", "a"), fragment(1, "{", "b")], "tool_calls"),
        ([fragment(0, "{}", "a"), fragment(1, "{}", "a")], "tool_calls"),
        ([fragment(0, "{}", "a"), fragment(0, "", "b")], "tool_calls"),
        ([fragment(0, "[]", "a")], "tool_calls"),
        ([fragment(0, '{"id": 1, "id": 2}', "a")], "tool_calls"),
        ([fragment(0, "{}", "a")], "length"),
        ([fragment(0, "{}", "a")], None),
    ],
)
def test_incomplete_or_ambiguous_batch_returns_no_calls(fragments, finish) -> None:
    sdk = Streams([chat({"tool_calls": fragments}, finish)])
    chosen = model()
    gateway = ModelGateway([chosen], client_factory=lambda _: sdk)
    with pytest.raises(TruncatedOutputError if finish == "length" else ModelError):
        gateway.step(chosen, REQUEST)
    assert len(sdk.sent) == 1


def test_turn_tools_replays_only_live_chain_and_never_invents_thinking() -> None:
    chosen = model("glm-5.3", kind="glm")
    call = StepCall("current", TOOL.name, "{}", {})
    first = WireItem("assistant", "Earlier", reasoning="old")
    batch = WireItem("assistant", calls=(call,), reasoning="current")
    result = WireItem("tool_result", "ok", call_id=call.call_id)
    request = replace(REQUEST, items=(
        *REQUEST.items, first, WireItem("user", "Continue"), batch, result,
    ))
    sdk = Streams([chat({"content": "Done"}, "stop")], [chat({"content": "Done"}, "stop")])
    gateway = ModelGateway([chosen], client_factory=lambda _: sdk)
    gateway.step(chosen, request)
    assert "reasoning_content" not in sdk.sent[0]["messages"][2]
    assert sdk.sent[0]["messages"][-2]["reasoning_content"] == "current"
    without = replace(batch, reasoning=None)
    gateway.step(chosen, replace(request, items=(*REQUEST.items, without, result)))
    assert "reasoning_content" not in sdk.sent[1]["messages"][-2]


@pytest.mark.parametrize(("kind", "model_id", "replay_previous"), [
    ("glm", "glm-5.3", False),
    ("kimi", "kimi-k3", True),
    ("kimi", "kimi-k2.7-code", True),
    ("deepseek", "deepseek-flash", True),
])
def test_private_audit_keeps_the_exact_chat_prefix_and_empty_thinking(
    kind: str, model_id: str, replay_previous: bool,
) -> None:
    chosen = model(model_id, kind=kind)
    expected_policy = "full_history" if replay_previous else "turn_tools"
    assert chosen.resolved_capabilities.reasoning_replay == expected_policy
    first = {"reasoning_content": "", "tool_calls": [fragment(0, "{}", "a")]}
    sdk = Streams(
        [chat(first, "tool_calls")],
        [chat({"content": "Done"}, "stop")],
        [chat({"tool_calls": [fragment(0, "{}", "audit")]}, "tool_calls")],
        [chat({"content": "Next answer"}, "stop")],
    )
    gateway = ModelGateway([chosen], client_factory=lambda _: sdk)
    earlier = WireItem("assistant", "Earlier", reasoning="prior")
    request = replace(REQUEST, items=(*REQUEST.items, earlier, WireItem("user", "Continue")))
    result = gateway.step(chosen, request)
    assert result.reasoning == result.item.reasoning == ""
    output = WireItem("tool_result", "ok", call_id="a", tool_name=TOOL.name)
    generate = replace(request, items=(*request.items, result.item, output))
    final = gateway.step(chosen, generate)
    assert final.item.reasoning is None
    audit = WireItem("user", "Verify the draft.", ephemeral_audit=True)
    history = (*generate.items, final.item)
    gateway.step(chosen, replace(request, items=(*history, audit)))
    gateway.step(chosen, replace(request, items=(*history, WireItem("user", "Next question"))))
    _, drafted, checked, later = sdk.sent
    assert drafted["messages"][-2]["reasoning_content"] == ""
    if replay_previous:
        assert drafted["messages"][2]["reasoning_content"] == "prior"
    else:
        assert "reasoning_content" not in drafted["messages"][2]
    prefix = json.dumps(drafted["messages"]).encode()
    assert json.dumps(checked["messages"][:-2]).encode() == prefix
    assert checked["messages"][-1] == {"role": "user", "content": audit.content}
    assert "reasoning_content" not in checked["messages"][-2]
    replayed = [
        message["reasoning_content"] for message in later["messages"]
        if "reasoning_content" in message
    ]
    assert replayed == (["prior", ""] if replay_previous else [])


def test_parallel_tool_images_follow_the_entire_chat_batch_and_keep_the_call_ids() -> None:
    chosen = model(vision=True)
    figure = StepCall("c1", "look_figure", "{}", {})
    read = StepCall("c2", "read_source", "{}", {})
    image = Image("image/png", b"preview")
    request = replace(REQUEST, items=(
        *REQUEST.items, WireItem("assistant", calls=(figure, read)),
        WireItem("tool_result", "plot", call_id=figure.call_id, images=(image,)),
        WireItem("tool_result", "passage", call_id=read.call_id),
    ))
    sdk = Streams([chat({"content": "Done"}, "stop")])
    ModelGateway([chosen], client_factory=lambda _: sdk).step(chosen, request)
    *_, assistant, first, second, attachment = sdk.sent[0]["messages"]
    assert [call["id"] for call in assistant["tool_calls"]] == ["c1", "c2"]
    assert first == {"role": "tool", "tool_call_id": "c1", "content": "plot"}
    assert second == {"role": "tool", "tool_call_id": "c2", "content": "passage"}
    assert attachment["role"] == "user"
    label, preview = attachment["content"]
    assert "c1" in label["text"] and preview["image_url"]["url"] == image.url()


@pytest.mark.parametrize(("api", "refusals"), [
    ("chat", ("stream_options",)),
    ("chat", ("prompt_cache_key",)),
    ("responses", ("prompt_cache_key",)),
    ("chat", ("prompt_cache_key", "stream_options")),
])
def test_step_remembers_refused_options_and_charges_each_send(
    api: str, refusals: tuple[str, ...],
) -> None:
    chosen = replace(model("local", kind="compatible"), api=api)
    if api == "responses":
        response = [
            {"type": "response.output_item.done", "output_index": 0, "item": {
                "type": "message", "role": "assistant", "id": "m",
                "content": [{"type": "output_text", "text": "OK"}],
            }},
            {"type": "response.completed", "response": {"status": "completed"}},
        ]
    else:
        response = [chat({"content": "OK"}, "stop")]
    errors = {
        "prompt_cache_key": api_error(
            openai.BadRequestError, 400, "Unsupported parameter: prompt_cache_key",
        ),
        "stream_options": api_error(
            openai.UnprocessableEntityError, 422,
            "Unsupported parameter: stream_options.include_usage",
        ),
    }
    sdk = Streams(*(errors[field] for field in refusals), response, response)
    gateway = ModelGateway([chosen], client_factory=lambda _: sdk)
    attempts = []
    admission = REQUEST_ADMISSION.set(lambda: attempts.append("admitted"))
    charge = REQUEST_CHARGE.set(lambda: attempts.append("charged"))
    try:
        assert gateway.step(chosen, REQUEST).text == "OK"
        assert attempts == ["admitted", "charged"] * (len(refusals) + 1)
        assert gateway.step(chosen, REQUEST).text == "OK"
    finally:
        REQUEST_CHARGE.reset(charge)
        REQUEST_ADMISSION.reset(admission)
    assert attempts == ["admitted", "charged"] * (len(refusals) + 2)
    original, *retries, later = sdk.sent
    expected = original.copy()
    for field, retry in zip(refusals, retries, strict=True):
        del expected[field]
        assert retry == expected
    assert later == expected


@pytest.mark.parametrize(("visible", "detail"), [
    (True, "Bad request"),
    (False, "Bad request"),
    (False, "Unsupported parameter: prompt_cache_key"),
])
def test_step_retries_only_before_output_and_for_a_sent_option(visible: bool, detail: str) -> None:
    chosen = replace(model("local", kind="compatible"), api="chat")

    class Refusal(Streams):
        def create(self, **body: Any):
            self.sent.append(body)
            if visible:
                yield chat({"content": "Partial"})
            raise api_error(openai.BadRequestError, 400, detail)

    sdk = Refusal()
    with pytest.raises(ModelError):
        ModelGateway([chosen], client_factory=lambda _: sdk).step(chosen, REQUEST)
    assert len(sdk.sent) == (1 if visible else 2)


def test_text_envelope_corrects_once_and_accounts_for_each_send() -> None:
    chosen = model("local", kind="compatible")
    assert not chosen.resolved_capabilities.native_tools
    invalid = '{"answer":"bad","calls":[{"name":"lookup","args":{}}]}'
    valid = '{"calls":[{"name":"lookup","args":{"id":7}}]}'
    sdk = Streams(
        [chat({"content": invalid}, "stop")],
        [chat({"content": valid}, "stop")],
        [chat({"content": '{"answer":"found"}'}, "stop")],
    )
    recorded: list[dict[str, Any]] = []
    events: list[StepEvent] = []
    gateway = ModelGateway([chosen], client_factory=lambda _: sdk, recorder=recorded.append)
    request = replace(REQUEST, text_envelope=True)
    sends: list[str] = []
    admission = REQUEST_ADMISSION.set(lambda: sends.append("admitted"))
    charge = REQUEST_CHARGE.set(lambda: sends.append("charged"))
    try:
        result = gateway.step(chosen, request, on_event=events.append)
    finally:
        REQUEST_CHARGE.reset(charge)
        REQUEST_ADMISSION.reset(admission)
    assert sends == ["admitted", "charged"] * 2
    assert len(recorded) == 2 and not events
    assert result.calls[0].arguments == {"id": 7}
    assert sdk.sent[0]["messages"][0] == sdk.sent[1]["messages"][0]
    returned = WireItem("tool_result", "ok", call_id=result.calls[0].call_id, tool_name="lookup")
    [correction] = result.prefixed_items
    assert correction.kind == "user"
    assert sdk.sent[1]["messages"][-1] == {"role": "user", "content": correction.content}
    follow = replace(request, items=(*request.items, correction, result.item, returned))
    final = gateway.step(chosen, follow, on_event=events.append)
    assert final.text == "found" and [event.text for event in events] == ["found"]
    assert sdk.sent[2]["messages"][:-2] == sdk.sent[1]["messages"]
    assert sdk.sent[2]["messages"][-2]["content"] == valid
    assert not final.prefixed_items
    assert all("tools" not in body for body in sdk.sent)


def test_text_envelope_refuses_prose_then_ambiguous_object() -> None:
    sdk = Streams(
        [chat({"content": 'Here is {"answer":"ok"}'}, "stop")],
        [chat({"content": '{"answer":"ok","calls":[]}'}, "stop")],
    )
    chosen = model()
    with pytest.raises(ModelError):
        ModelGateway([chosen], client_factory=lambda _: sdk).step(
            chosen, replace(REQUEST, text_envelope=True),
        )
    assert len(sdk.sent) == 2


def test_responses_phases_opaque_replay_and_inclusive_usage() -> None:
    chosen = replace(model("gpt-6.2-sol", kind="openai"), base_url=OPENAI)
    thinking = {"type": "reasoning", "id": "r", "encrypted_content": "cipher", "summary": []}
    message = {"type": "message", "id": "m", "phase": "commentary", "role": "assistant"}
    commentary = {**message, "content": [{"type": "output_text", "text": "Looking."}]}
    function = {
        "type": "function_call", "id": "f", "call_id": "c", "name": "lookup",
        "arguments": '{ "id": 9 }',
    }
    items = [thinking, commentary, function]
    usage = {
        "input_tokens": 1234, "input_tokens_details": {"cached_tokens": 1024},
        "output_tokens": 43, "output_tokens_details": {"reasoning_tokens": 35},
    }
    final = {**message, "id": "m2", "phase": "final_answer"}
    sdk = Streams(
        [
            {"type": "response.output_item.done", "output_index": 0, "item": thinking},
            {"type": "response.output_item.added", "output_index": 1, "item": message},
            {"type": "response.output_text.delta", "output_index": 1, "delta": "Looking."},
            {"type": "response.output_item.done", "output_index": 1, "item": commentary},
            {"type": "response.output_item.added", "output_index": 2,
             "item": {**function, "arguments": ""}},
            {"type": "response.function_call_arguments.delta", "output_index": 2,
             "delta": function["arguments"]},
            {"type": "response.output_item.done", "output_index": 2, "item": function},
            {"type": "response.completed", "response": {
                "status": "completed", "output": items, "usage": usage,
            }},
        ],
        [
            {"type": "response.output_item.added", "output_index": 0, "item": final},
            {"type": "response.output_text.delta", "output_index": 0, "delta": "Found."},
            {"type": "response.output_item.done", "output_index": 0, "item": {
                **final, "content": [{"type": "output_text", "text": "Found."}],
            }},
            {"type": "response.completed", "response": {"status": "completed"}},
        ],
    )
    gateway = ModelGateway([chosen], client_factory=lambda _: sdk)
    events: list[StepEvent] = []
    request = replace(REQUEST, effort="high", parallel_tool_calls=False)
    result = gateway.step(chosen, request, on_event=events.append)
    body = sdk.sent[0]
    assert body["input"][0] == {
        "role": "developer", "content": [{"type": "input_text", "text": REQUEST.system}],
    }
    assert body["stream"] and body["store"] is False and "instructions" not in body
    assert body["include"] == ["reasoning.encrypted_content"]
    assert body["reasoning"] == {"effort": "high"}
    assert body["prompt_cache_key"] == REQUEST.cache_key
    assert body["tools"][0]["parameters"] == TOOL.parameters
    assert body["parallel_tool_calls"] is False and body["tool_choice"] == "auto"
    assert result.wire_api == "responses" and result.item.provider_items == tuple(items)
    assert result.usage == {"input": 1234, "cached": 1024, "output": 43, "reasoning": 35}
    assert result.calls[0].arguments_raw == function["arguments"]
    assert result.text == "" and events[0].phase == "commentary"
    assert events[1].call_id == "c"
    output = WireItem("tool_result", "data", call_id="c")
    follow = replace(request, items=(*request.items, result.item, output))
    assert gateway.step(chosen, follow, on_event=events.append).text == "Found."
    assert events[-1].phase == "final_answer"
    replay = sdk.sent[1]["input"]
    assert replay[2:-1] == items
    assert replay[-1] == {"type": "function_call_output", "call_id": "c", "output": "data"}


@pytest.mark.parametrize("terminal", [None, "response.incomplete", "response.failed"])
def test_responses_requires_successful_terminal(terminal: str | None) -> None:
    events = [{"type": "response.output_item.done", "output_index": 0, "item": {
        "type": "function_call", "call_id": "c", "name": "lookup", "arguments": "{}",
    }}]
    if terminal:
        events.append({"type": terminal})
    sdk = Streams(events)
    chosen = replace(model(), api="responses")
    with pytest.raises(ModelError):
        ModelGateway([chosen], client_factory=lambda _: sdk).step(chosen, REQUEST)
    assert len(sdk.sent) == 1


def sse(events: list[dict[str, Any]]) -> httpx.Response:
    data = "".join(f"event: {e['type']}\ndata: {json.dumps(e)}\n\n" for e in events)
    return httpx.Response(200, text=data, headers={"content-type": "text/event-stream"})


@pytest.mark.parametrize("base", [
    "http://api.example/v1", "https://other.example/v1", "https://api.example:8443/v1",
    "https://api.example@other.example/v1",
])
def test_inherited_secret_requires_the_same_origin_and_replacement_is_explicit(base: str) -> None:
    saved = {"baseUrl": "https://api.example/v1", "apiKey": "original"}
    assert edit_provider(saved, {"base_url": base})["apiKey"] is None
    edited = edit_provider(saved, {"base_url": base, "api_key": "replacement"})
    assert edited["apiKey"] == "replacement" and saved["apiKey"] == "original"
    same = "https://API.EXAMPLE:443/other/path/"
    assert provider_origin(same) == ("https", "api.example", 443)
    assert edit_provider(saved, {"base_url": same})["apiKey"] == "original"


def test_test_and_save_both_clear_keys_on_an_origin_change(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    observed = []

    async def directory(url, key, _name, **_):
        observed.append((url, key))
        return CheckResult(True, "Connected."), []

    monkeypatch.setattr(models_api, "list_models", directory)
    url = "/api/settings/providers"
    new_host = "https://new.example/v1"
    with TestClient(create_app(settings_for(tmp_path))) as client:
        for kind in ("compatible", "openai"):
            created = client.post(url, headers=SIDECAR, json={
                "kind": kind, "baseUrl": "https://initial.example/v1", "apiKey": "private-key",
                "models": ["one"],
            })
            assert created.status_code == 201
            provider_url = f"{url}/{kind}"
            tested = client.post(
                provider_url + "/test", headers=SIDECAR, json={"baseUrl": new_host},
            )
            saved = client.put(provider_url, headers=SIDECAR, json={"baseUrl": new_host})
            assert tested.status_code == saved.status_code
            if kind == "compatible":
                assert tested.status_code == 200
                item = next(p for p in saved.json()["providers"] if p["id"] == kind)
                assert item["baseUrl"] == new_host and item["keySet"] is False
            else:
                assert tested.status_code == 422
                assert "private-key" not in tested.text + saved.text
                updated = client.put(provider_url, headers=SIDECAR, json={
                    "baseUrl": new_host, "apiKey": "explicit-new-key",
                })
                assert updated.status_code == 200
                client.post(provider_url + "/test", headers=SIDECAR, json={}).raise_for_status()
    assert observed == [(new_host, None), (new_host, "explicit-new-key")]


def test_new_and_saved_provider_verification_tracks_each_configured_model(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    tried = []

    async def directory(*args, **kw):
        return CheckResult(True, "Connected."), ["first", "second"]

    def synthetic(info, *, effort):
        assert info.resolved_capabilities.native_tools
        tried.append((info.model_id, effort))
        return {
            "ok": info.model_id == "second", "modelId": info.model_id,
            "wireApi": info.resolved_capabilities.wire_api,
        }

    monkeypatch.setattr(models_api, "list_models", directory)
    monkeypatch.setattr(models_api, "probe_provider_tools", synthetic)
    path = "/api/settings/providers"
    payload = {
        "kind": "compatible", "models": ["first", "second"], "apiKey": "private-key",
        "baseUrl": "https://custom.example/v1", "api": "auto",
    }
    probe = {"probeTools": True, "wireApi": "chat", "effort": "medium"}

    def verify(data):
        assert data["ok"] and data["wireApi"] == "chat"
        assert data["probe"] == data["toolProbe"]
        assert data["nativeTools"] is False
        records = data["probe"]["models"]
        assert not records["first"]["ok"] and records["second"]["ok"]
        assert "private-key" not in json.dumps(data) and "fingerprint" not in data

    with TestClient(create_app(settings_for(tmp_path))) as client:
        trial = client.post(path + "/test", headers=SIDECAR, json={**payload, **probe})
        verify(trial.json())
        saved = client.post(path, headers=SIDECAR, json=payload)
        assert saved.status_code == 201
        info = client.app.state.models.get
        assert not info("compatible/first").resolved_capabilities.native_tools
        assert info("compatible/second").resolved_capabilities.native_tools
        checked = client.post(path + "/compatible/test", headers=SIDECAR, json=probe)
        verify(checked.json())
        changed = client.put(path + "/compatible", headers=SIDECAR, json={"apiKey": "rotated"})
        assert changed.status_code == 200
        rotated = client.app.state.models.get("compatible/second")
        assert not rotated.resolved_capabilities.native_tools
    assert tried == [("first", "medium"), ("second", "medium")] * 2


@pytest.mark.parametrize("model_id", PRESETS["anthropic"].models)
@pytest.mark.parametrize("level", ["off", "low", "medium", "high", "max"])
def test_messages_probe_replays_adaptive_effort_and_never_sends_manual_budgets(
    monkeypatch: pytest.MonkeyPatch, model_id: str, level: str,
) -> None:
    provider = clean_provider({"kind": "anthropic", "models": [model_id], "apiKey": "test"})
    [(chosen, _)] = model_infos(Registry([provider], {}, False), None)
    dialect = chosen.profile.dialect
    assert dialect.id == "anthropic_adaptive"
    assert dialect.levels == ("low", "medium", "high", "max")
    assert not dialect.can_disable
    applied = "low" if level == "off" else level
    notes = (f"{chosen.label} has no Off setting; used Low.",) if level == "off" else ()
    original = ModelGateway.step
    payloads = []

    def reply(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content)
        payloads.append(payload)
        if len(payloads) == 1:
            block = {"type": "tool_use", "name": "read_nonce", "id": "one", "input": {}}
            reason = "tool_use"
        else:
            [result] = payload["messages"][-1]["content"]
            block = {"type": "text", "text": result["content"]}
            reason = "end_turn"
        return sse([
            {"type": "message_start", "message": {}},
            {"type": "content_block_start", "index": 0, "content_block": block},
            {"type": "content_block_stop", "index": 0},
            {"type": "message_delta", "delta": {"stop_reason": reason}},
            {"type": "message_stop"},
        ])

    def send(_gateway, info, request):
        with httpx.Client(transport=httpx.MockTransport(reply)) as transport:
            gateway = ModelGateway([info], client_factory=lambda _: transport)
            result = original(gateway, info, request)
            assert result.effort_applied == applied
            assert result.notes == notes
            return result

    monkeypatch.setattr(ModelGateway, "step", send)
    assert probe_provider_tools(chosen, effort=level)["ok"]
    assert len(payloads) == 2
    for payload in payloads:
        assert payload["thinking"] == {"type": "adaptive"}
        assert payload["output_config"] == {"effort": applied}
        assert "budget_tokens" not in str(payload)


def test_legacy_messages_keep_optional_thinking_budgets() -> None:
    legacy = profile_for("anthropic", "claude-3-7-sonnet").dialect
    assert legacy.id == "anthropic_budget"
    assert legacy.can_disable and legacy.resolve("off")[0] == "off"
    assert legacy.resolve("high")[1].body["thinking"]["budget_tokens"] > 0


def test_messages_signed_blocks_grouped_results_and_cache_boundaries() -> None:
    chosen = replace(model("claude", kind="anthropic"), base_url=f"{ANTHROPIC}/")
    sent: list[dict[str, Any]] = []
    thinking = {"type": "thinking", "thinking": "", "signature": ""}
    hidden = {"type": "redacted_thinking", "data": "opaque"}
    events = [{"type": "message_start", "message": {"usage": {
        "input_tokens": 4, "cache_read_input_tokens": 1024, "cache_creation_input_tokens": 48,
    }}}]
    for i, block in enumerate((thinking, hidden, *(
        {"type": "tool_use", "name": TOOL.name, "id": key, "input": {}} for key in ("a", "b")
    ))):
        events.append({"type": "content_block_start", "index": i, "content_block": block})
        deltas: list[dict[str, Any]] = []
        if i == 0:
            deltas = [
                {"type": "thinking_delta", "thinking": "private"},
                {"type": "signature_delta", "signature": "signed"},
            ]
        elif i >= 2:
            deltas = [
                {"type": "input_json_delta", "partial_json": part}
                for part in ('{"id":', str(i) + "}")
            ]
        events.extend(
            {"type": "content_block_delta", "index": i, "delta": d} for d in deltas
        )
        events.append({"type": "content_block_stop", "index": i})
    events.extend([
        {"type": "message_delta", "delta": {"stop_reason": "tool_use"},
         "usage": {"output_tokens": 26}},
        {"type": "message_stop"},
    ])

    def respond(request: httpx.Request) -> httpx.Response:
        assert str(request.url) == ANTHROPIC + "/messages"
        assert request.headers["x-api-key"] == chosen.api_key
        assert request.headers["anthropic-version"] == "2023-06-01"
        assert "authorization" not in request.headers
        sent.append(json.loads(request.content))
        if len(sent) == 1:
            return sse(events)
        return sse([
            {"type": "message_start", "message": {}},
            {"type": "content_block_start", "index": 0,
             "content_block": {"type": "text", "text": ""}},
            {"type": "content_block_delta", "index": 0,
             "delta": {"type": "text_delta", "text": "Ready"}},
            {"type": "content_block_stop", "index": 0},
            {"type": "message_delta", "delta": {"stop_reason": "end_turn"}},
            {"type": "message_stop"},
        ])

    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        gateway = ModelGateway([chosen], client_factory=lambda _: client)
        history = tuple(WireItem("user", str(index)) for index in range(21))
        request = replace(REQUEST, items=history)
        first = gateway.step(chosen, request)
        assert first.usage["input"] == 1076 and first.usage["cached"] == 1024
        assert first.usage["output"] == 26 and first.calls[1].arguments == {"id": 3}
        assert first.item.provider_items[:2] == (
            {"type": "thinking", "thinking": "private", "signature": "signed"}, hidden,
        )
        outputs = tuple(WireItem("tool_result", "ok", call_id=c.call_id) for c in first.calls)
        follow = replace(request, items=(*request.items, first.item, *outputs))
        assert gateway.step(chosen, follow).text == "Ready"
    assert list(sent[0])[:3] == ["tools", "system", "messages"]
    assert sent[0]["tools"][0]["input_schema"] == TOOL.parameters
    assert sent[0]["system"][-1]["cache_control"] == {"type": "ephemeral"}
    assert sent[1]["messages"][-2]["content"] == list(first.item.provider_items)
    results = sent[1]["messages"][-1]["content"]
    assert [block["tool_use_id"] for block in results] == ["a", "b"]
    assert "cache_control" in results[-1]
    assert 3 <= json.dumps(sent[1]).count('"cache_control"') <= 4


def test_messages_rejects_unterminated_message() -> None:
    chosen = replace(model("claude", kind="anthropic"), base_url="https://api.anthropic.com")

    def respond(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/v1/messages"
        return sse([
            {"type": "message_start", "message": {}},
            {"type": "content_block_start", "index": 0,
             "content_block": {"type": "text", "text": "partial"}},
            {"type": "content_block_stop", "index": 0},
            {"type": "message_delta", "delta": {"stop_reason": "end_turn"}},
        ])

    with httpx.Client(transport=httpx.MockTransport(respond)) as client, pytest.raises(ModelError):
        gateway = ModelGateway([chosen], client_factory=lambda _: client)
        gateway.step(chosen, replace(REQUEST, wire_api="messages"))


def test_native_directory_uses_messages_auth_and_one_version(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def get(_: httpx.AsyncClient, url: str, *, headers: dict[str, str]) -> httpx.Response:
        assert url == ANTHROPIC + "/models"
        assert headers["x-api-key"] == "test" and "Authorization" not in headers
        assert headers["anthropic-version"] == "2023-06-01"
        return httpx.Response(200, json={"data": [{"id": "claude"}]})

    monkeypatch.setattr(httpx.AsyncClient, "get", get)
    check, listed = asyncio.run(list_models(ANTHROPIC + "/", "test", "Test", wire_api="messages"))
    assert check.ok and listed == ["claude"]


def test_tool_probe_is_synthetic_and_bound_to_the_tested_model_and_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    chosen = replace(model("local", kind="compatible"), api="messages")
    requests: list[StepRequest] = []

    def reply(_: ModelGateway, info: ModelInfo, request: StepRequest) -> StepResult:
        requests.append(request)
        assert info == chosen
        if len(requests) == 1:
            assert len(request.items) == len(request.tools) == 1
            assert request.items[0].kind == "user"
            call = StepCall("one", request.tools[0].name, "{}", {})
            item = WireItem("assistant", calls=(call,))
        else:
            assert len(request.items) == 3
            result = request.items[-1]
            assert result.kind == "tool_result" and result.call_id == "one"
            assert result.content and result.content not in request.system
            item = WireItem("assistant", result.content)
        return StepResult(item, item.content, item.calls)

    monkeypatch.setattr(ModelGateway, "step", reply)
    probe = probe_provider_tools(chosen)
    assert probe == {"ok": True, "modelId": "local", "wireApi": "messages"}
    assert len(requests) == 2 and requests[1].items[-1].content not in json.dumps(probe)
    provider = clean_provider({
        "kind": "compatible", "baseUrl": chosen.base_url, "apiKey": chosen.api_key,
        "models": ["local", "different"],
    })
    store = ServiceSettingsStore(None)
    store.save_models([provider])
    fingerprint = provider_fingerprint(provider, chosen.api_key)
    store.record_provider_check("provider", provider["id"], {
        "ok": True, "message": "ok", "warning": None, "fingerprint": fingerprint,
        "toolProbe": probe,
    })
    check = store.provider_check("provider", provider["id"], fingerprint)
    assert check and check["toolProbe"] == probe
    providers, _ = store.models()
    assert providers
    registry = Registry(providers, {}, False)
    verified, other = (info for info, _ in model_infos(registry, None))
    assert verified.resolved_capabilities.wire_api == "messages"
    assert other.resolved_capabilities.wire_api == "chat"
    edited = clean_provider(edit_provider(provider, {"api_key": "changed"}))
    store.save_models([edited])
    providers, _ = store.models()
    assert providers and "_toolProbe" not in providers[0]


def test_step_disables_sdk_retries_and_preserves_the_selected_protocol() -> None:
    chosen = replace(model("gpt-6", kind="openai"), base_url=OPENAI)
    paths: list[str] = []

    def reject(request: httpx.Request) -> httpx.Response:
        paths.append(request.url.path)
        return httpx.Response(503, json={"error": {"message": "busy"}})

    with httpx.Client(transport=httpx.MockTransport(reject)) as transport:
        client = OpenAI(
            api_key="test", base_url=OPENAI, http_client=transport, max_retries=2,
        )
        gateway = ModelGateway([chosen], client_factory=lambda _: client)
        charges: list[int] = []
        token = REQUEST_CHARGE.set(lambda: charges.append(1))
        try:
            with pytest.raises(ModelError):
                gateway.step(chosen, REQUEST)
        finally:
            REQUEST_CHARGE.reset(token)
    assert paths == ["/v1/responses"] and charges == [1]
