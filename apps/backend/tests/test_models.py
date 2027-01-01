"""Language models: providers, jobs, one effort scale, and switching mid-conversation."""

import json
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path
from threading import Barrier, Event
from types import SimpleNamespace

import httpx
import openai
import pytest
from fake_models import FakeProvider, agent_replies, api_error, gateway, model
from fastapi.testclient import TestClient
from pydantic import BaseModel

from evals.sse import AnswerStreamError, ask_turn, read_events
from gunther import service_settings
from gunther.claim_checks import REPORT_CHECKS_TOOL
from gunther.config import Settings
from gunther.context import ContextLimits, Cost, input_budget, tokens
from gunther.llm import (
    ContextLengthError,
    Image,
    ModelError,
    StepRequest,
    StructuredOutputError,
    TruncatedOutputError,
    Turn,
    WireItem,
    run_fitted,
)
from gunther.main import create_app
from gunther.mobile_gateway_runtime import MobileGatewayRuntime
from gunther.model_profiles import DIALECTS, profile_for, resolve_wire_api
from gunther.pairing_exchange_guard import PairingExchangeGuard
from gunther.run_budget import BudgetedGateway, RunBudget
from gunther.service_settings import ServiceSettingsStore

SIDECAR_TOKEN = "sidecar-token-with-at-least-256-bits-000000000000000000000000"
SIDECAR = {"X-Gunther-Token": SIDECAR_TOKEN}
KEY = "sk-test-0000000000001234"


def settings_for(tmp_path: Path, **overrides: object) -> Settings:
    values: dict[str, object] = {
        "database_url": f"sqlite+pysqlite:///{tmp_path / 'gunther.sqlite'}",
        "assets_dir": tmp_path / "assets",
        "recordings_dir": tmp_path / "recordings",
        "deepseek_api_key": None,
        "processing_worker_enabled": False,
        "auth_token": SIDECAR_TOKEN,
        "service_settings_file": tmp_path / "service-settings.json",
        **overrides,
    }
    return Settings(**values)


# One effort scale -----------------------------------------------------------------


@pytest.mark.parametrize(
    ("kind", "model_id", "effort", "applied", "reasoning_effort", "body"),
    [
        ("deepseek", "deepseek-flash", "off", "off", None, {"thinking": {"type": "disabled"}}),
        ("deepseek", "deepseek-flash", "low", "low", "low", {"thinking": {"type": "enabled"}}),
        ("deepseek", "deepseek-flash", "medium", "high", "high", {"thinking": {"type": "enabled"}}),
        ("deepseek", "deepseek-v4-pro", "max", "max", "max", {"thinking": {"type": "enabled"}}),
        # GLM-5 and Kimi K3 always think: off becomes their lowest; medium is not sent.
        ("glm", "glm-5.3-flash", "off", "low", "low", {}),
        ("glm", "glm-5.3-flash", "medium", "high", "high", {}),
        ("kimi", "kimi-k3", "max", "max", "max", {}),
        # Kimi K2.6 only switches thinking; any level is "on", never silently off.
        ("kimi", "kimi-k2.6", "low", "high", None, {"thinking": {"type": "enabled"}}),
        ("kimi", "kimi-k2.6", "off", "off", None, {"thinking": {"type": "disabled"}}),
        (
            "qwen",
            "qwen3.8-max",
            "medium",
            "medium",
            None,
            {"enable_thinking": True, "thinking_budget": 8192},
        ),
        ("qwen", "qwen3.8-max", "off", "off", None, {"enable_thinking": False}),
        ("openai", "gpt-5.6", "max", "high", "high", {}),
        # No setting at all: nothing is sent.
        ("kimi", "kimi-k2.7-code", "max", None, None, {}),
        ("compatible", "llama-3", "high", None, None, {}),
    ],
)
def test_one_effort_scale_becomes_each_providers_own_parameters(
    kind, model_id, effort, applied, reasoning_effort, body
) -> None:
    fake = FakeProvider("Hello.")
    chosen = model(model_id, kind=kind)
    completion = gateway(fake, chosen).complete(
        chosen, system="Be brief.", messages="Hi", effort=effort
    )
    request = fake.requests[0]
    assert completion.effort_applied == applied
    assert request.get("reasoning_effort") == reasoning_effort
    assert request.get("extra_body", {}) == body
    assert request["stream"] is True and "temperature" not in request
    if applied and applied != effort:
        assert completion.notes and "setting; used" in completion.notes[0]


def test_openai_profile_and_protocol_are_independent_of_relay_model_names() -> None:
    profile = profile_for("openai", "gpt-6.2-sol")
    assert profile.dialect.id == "reasoning_effort"
    assert profile.vision
    assert resolve_wire_api("openai", "https://api.openai.com/v1") == "responses"
    assert resolve_wire_api("openai", "https://relay.example/v1") == "chat"


@pytest.mark.parametrize("api", ["chat", "responses"])
def test_fake_provider_streams_native_calls_usage_and_phase(api: str) -> None:
    base = "https://api.openai.com/v1" if api == "responses" else "https://relay.example/v1"
    chosen = replace(model("gpt-6.2-sol", kind="openai"), base_url=base)
    raw = '{"sentences":[]}'
    fake = FakeProvider({
        "content": "Checking the record.",
        "phase": "commentary",
        "tool_calls": [{
            "id": "review", "type": "function",
            "function": {"name": "report_checks", "arguments": raw},
        }],
        "usage": (
            {
                "input_tokens": 120, "output_tokens": 15,
                "input_tokens_details": {"cached_tokens": 50},
            }
            if api == "responses" else {
                "prompt_tokens": 120, "completion_tokens": 15, "total_tokens": 135,
                "prompt_tokens_details": {"cached_tokens": 50},
            }
        ),
    }, "Complete.")
    request = StepRequest("Rules", (WireItem("user", "Review"),), tools=(REPORT_CHECKS_TOOL,))
    models = gateway(fake, chosen)
    events = []
    step = models.step(chosen, request, on_event=events.append)
    assert step.wire_api == api
    [call] = step.calls
    assert call.call_id == "review" and call.arguments_raw == raw
    assert call.arguments == {"sentences": []}
    assert step.usage["input"] == 120 and step.usage["cached"] == 50
    assert "".join(e.text for e in events if e.kind == "tool_call_delta") == raw
    if api == "responses":
        assert step.item.provider_items[0]["phase"] == "commentary"
        assert any(e.kind == "commentary" and e.phase == "commentary" for e in events)
    output = WireItem("tool_result", "Recorded", call_id=call.call_id, tool_name=call.name)
    final = models.step(chosen, replace(request, items=(*request.items, step.item, output)))
    assert final.text == "Complete."
    if api == "responses":
        assert fake.requests[-1]["input"][-1]["call_id"] == call.call_id
        assert fake.requests[-1]["input"][-3]["phase"] == "commentary"
    else:
        assert fake.requests[-1]["messages"][-1]["tool_call_id"] == call.call_id


def test_levels_are_named_for_the_model() -> None:
    assert DIALECTS["thinking_switch"].name("high") == "On"
    assert profile_for("kimi", "kimi-k2.6").dialect.can_disable
    assert not profile_for("glm", "glm-5.3").dialect.can_disable
    assert profile_for("deepseek", "deepseek-flash").vision
    assert not profile_for("deepseek", "deepseek-v4-pro").vision
    # A model added by hand speaks what Settings says.
    custom = profile_for("compatible", "my-model", dialect="qwen_budget", vision=True)
    assert custom.dialect.id == "qwen_budget" and custom.vision


# Asking -----------------------------------------------------------------------------


class Answer(BaseModel):
    answer: str


def validation_error(status, message, *, param=None, code=None):
    kind = openai.BadRequestError if status == 400 else openai.UnprocessableEntityError
    error = api_error(kind, status, message)
    error.body["error"].update(param=param, code=code)
    return error


def test_reasoning_is_kept_apart_and_json_is_checked() -> None:
    fake = FakeProvider(
        {"content": "not json at all", "reasoning": "Hmm."},
        {"content": 'Sure:\n```json\n{"answer": "42"}\n```', "reasoning": "Better."},
    )
    chosen = model()

    parsed, completion = gateway(fake, chosen).complete_json(
        chosen, Answer, system="Answer.", prompt="Six times seven?", effort="low"
    )
    assert parsed.answer == "42" and completion.reasoning == "Better."
    first, second = fake.requests
    assert first["response_format"] == {"type": "json_object"}
    assert "JSON schema" in first["messages"][0]["content"]
    # The retry shows the model its own reply and what was wrong with it.
    assert second["messages"][-2] == {"role": "assistant", "content": "not json at all"}
    assert "not valid JSON" in second["messages"][-1]["content"]

    fake = FakeProvider("still not json")
    with pytest.raises(StructuredOutputError) as caught:
        gateway(fake, chosen).complete_json(chosen, Answer, system="Answer.", prompt="?")
    assert str(caught.value) == f"{chosen.display} answered in a shape Gunther could not read."
    assert isinstance(caught.value, ModelError)
    assert len(fake.requests) == 2


@pytest.mark.parametrize("keeps", [False, True])
def test_repair_turn_only_returns_reasoning_to_a_model_that_requires_it(keeps) -> None:
    chosen = model("custom", kind="compatible", dialect="always_thinks" if keeps else "none")
    fake = FakeProvider({"content": "invalid", "reasoning": "Prior thought"}, '{"answer":"OK"}')
    gateway(fake, chosen).complete_json(chosen, Answer, system="", prompt="?")
    repair = fake.requests[1]["messages"][-2]
    expected = {"role": "assistant", "content": "invalid"}
    if keeps:
        expected["reasoning_content"] = "Prior thought"
    assert repair == expected


@pytest.mark.parametrize(
    "reply",
    [
        'Here it is.\r\n```JSON\r\n{"answer": "Use ```inline``` backticks."}\r\n```\r\nDone.',
        '{"answer": "Use ```inline``` backticks."}',
    ],
)
def test_json_reply_can_contain_inline_backticks(reply: str) -> None:
    fake = FakeProvider(reply)
    chosen = model()
    parsed, _ = gateway(fake, chosen).complete_json(chosen, Answer, system="", prompt="?")
    assert parsed.answer == "Use ```inline``` backticks."
    assert len(fake.requests) == 1


def test_length_finish_distinguishes_partial_text_from_no_usable_answer() -> None:
    chosen = model()
    fake = FakeProvider(
        {"content": "  ", "reasoning": "Thinking", "finish": "length"},
        {"content": "Beginning", "finish": "length"},
        "Complete.",
    )
    models = gateway(fake, chosen)
    with pytest.raises(TruncatedOutputError) as caught:
        models.complete(chosen, system="", messages="Hi")
    assert isinstance(caught.value, ModelError)
    assert str(caught.value) == (
        f"{chosen.display} ran out of room while thinking. Try a lower effort."
    )
    assert len(fake.requests) == 1
    partial = models.complete(chosen, system="", messages="Hi")
    assert partial.truncated and partial.text == "Beginning"
    assert not models.complete(chosen, system="", messages="Hi").truncated


@pytest.mark.parametrize("detail", [
    "response_format json_object unsupported", "Unsupported JSON_SCHEMA", "No structured output",
])
def test_json_mode_rejection_preserves_effort_and_is_remembered_per_model(detail) -> None:
    fake = FakeProvider(api_error(openai.BadRequestError, 400, detail), '{"answer":"Yes"}')
    chosen = model("custom-a", kind="compatible", dialect="reasoning_effort")
    other = model("custom-b", kind="compatible", dialect="reasoning_effort")
    models = gateway(fake, chosen, other)
    for target in (chosen, chosen, other):
        result, completion = models.complete_json(
            target, Answer, system="Answer.", prompt="Ready?", effort="high", cache_key="ask-1",
        )
        assert result.answer == "Yes"
        assert completion.effort_applied == "high" and not completion.notes
    assert ["response_format" in req for req in fake.requests] == [True, False, False, True]
    assert all(req["reasoning_effort"] == "high" for req in fake.requests)
    assert all(req["prompt_cache_key"] == "ask-1" for req in fake.requests)
    assert all(req["stream_options"]["include_usage"] for req in fake.requests)


@pytest.mark.parametrize("kind", ["openai", "compatible"])
@pytest.mark.parametrize("status", [400, 422])
def test_cache_key_rejection_keeps_json_and_effort_and_is_remembered(kind, status) -> None:
    fake = FakeProvider(
        validation_error(status, "Unknown parameter: prompt_cache_key"),
        '{"answer":"Ready"}',
    )
    chosen = model("one", kind=kind, dialect="reasoning_effort")
    other = model("two", kind=kind, dialect="reasoning_effort")
    models = gateway(fake, chosen, other)
    result, _ = models.complete_json(
        chosen, Answer, system="", prompt="Ready?", effort="low", cache_key="ask-1",
    )
    assert result.answer == "Ready"
    models.complete(chosen, system="", messages="More", cache_key="ask-2")
    models.complete(other, system="", messages="More", cache_key="ask-2")
    assert [req.get("prompt_cache_key") for req in fake.requests] == [
        "ask-1", None, None, "ask-2",
    ]
    assert all(req["response_format"] == {"type": "json_object"} for req in fake.requests[:2])
    assert all(req["reasoning_effort"] == "low" for req in fake.requests[:2])


@pytest.mark.parametrize(("status", "message", "param", "code"), [
    (400, "Request exceeds capacity", None, "context_length_exceeded"),
    (400, "The maximum context length is 2000 tokens", None, None),
    (400, "Invalid request", "messages[1].content", "string_above_max_length"),
    (400, "Missing message content", "messages", "invalid_request_error"),
    (400, "Invalid request", None, "invalid_api_key"),
    (400, "Model unavailable", "model", "model_not_found"),
    (422, "Invalid request", None, None),
    (422, "Invalid structured content", "messages[0].content", "invalid_request_error"),
])
def test_invalid_input_is_not_retried_and_does_not_disable_options(
    status, message, param, code,
) -> None:
    error = validation_error(status, message, param=param, code=code)
    fake = FakeProvider(error, '{"answer":"OK"}')
    chosen = model("custom", kind="compatible", dialect="reasoning_effort")
    models = gateway(fake, chosen)

    def ask(prompt):
        return models.complete_json(
            chosen, Answer, system="", prompt=prompt, effort="high", cache_key="ask",
        )

    with pytest.raises(ModelError, match="refused the request"):
        ask("Original")
    assert len(fake.requests) == 1
    assert chosen.ref not in models._without_cache_key | models._without_json_mode
    assert chosen.ref not in models._verified_cache_key
    ask("Short")
    assert len(fake.requests) == 2
    assert fake.requests[-1]["prompt_cache_key"] == "ask"
    assert fake.requests[-1]["response_format"] == {"type": "json_object"}
    assert fake.requests[-1]["reasoning_effort"] == "high"
    assert fake.requests[-1]["stream_options"]["include_usage"]


@pytest.mark.parametrize("status", [400, 422])
@pytest.mark.parametrize(("param", "dropped"), [
    ("response_format", "response_format"),
    ("prompt_cache_key", "prompt_cache_key"),
    ("stream_options.include_usage", "stream_options"),
    ("reasoning_effort", "reasoning_effort"),
])
def test_structured_parameter_refusal_removes_only_the_named_field(status, param, dropped):
    fake = FakeProvider(
        validation_error(status, "Unsupported field", param=param, code="unsupported_parameter"),
        '{"answer":"OK"}',
    )
    chosen = model("custom", kind="openai", dialect="reasoning_effort")
    models = gateway(fake, chosen)
    for _ in range(2):
        _, completion = models.complete_json(
            chosen, Answer, system="", prompt="Question", effort="low", cache_key="ask",
        )
    original, retry, following = fake.requests
    assert dropped in original
    assert retry == {key: value for key, value in original.items() if key != dropped}
    # Effort is a choice per turn. Other refused options are model capabilities.
    assert following == (original if dropped == "reasoning_effort" else retry)
    assert completion.effort_applied == "low"


def test_twelve_cold_workers_share_one_cache_key_rejection_and_retry_within_budget():
    workers = 12
    ready = Barrier(workers, timeout=10)
    accepted = Barrier(workers, timeout=10)
    probing, release = Event(), Event()

    def refuse(request):
        if "prompt_cache_key" in request:
            probing.set()
            assert release.wait(10)
            raise validation_error(422, "Extra field", param="prompt_cache_key")
        accepted.wait()

    fake = FakeProvider("OK", rule=refuse)
    target = model("custom", kind="compatible")
    budget = RunBudget(0, 0, 18, 18)
    models = BudgetedGateway(gateway(fake, target), budget)

    def ask(number):
        ready.wait()
        return models.complete(
            target, system="", messages=str(number), cache_key=f"run-{number}",
        ).text

    with ThreadPoolExecutor(max_workers=workers) as pool:
        replies = [pool.submit(ask, number) for number in range(workers)]
        try:
            assert probing.wait(10)
        finally:
            release.set()
        assert [reply.result(timeout=15) for reply in replies] == ["OK"] * workers
    assert sum("prompt_cache_key" in req for req in fake.requests) == 1
    assert budget.model_calls == len(fake.requests) == workers + 1


def test_probe_is_per_model_and_releases_waiters_before_the_stream_finishes():
    probing, start_stream, streaming, finish = (Event() for _ in range(4))
    chosen = model("one", kind="compatible")
    other = model("two", kind="compatible")

    def check(request):
        if request.get("prompt_cache_key") == "first":
            probing.set()
            assert start_stream.wait(10)

    def receive(_text):
        streaming.set()
        assert finish.wait(10)

    fake = FakeProvider("OK", rule=check)
    models = gateway(fake, chosen, other)

    def ask(target, key=None, on_text=None):
        return models.complete(target, system="", messages="Hi", cache_key=key, on_text=on_text)

    with ThreadPoolExecutor(max_workers=4) as pool:
        first = pool.submit(ask, chosen, "first", receive)
        try:
            assert probing.wait(10)
            waiting = pool.submit(ask, chosen, "next")
            assert pool.submit(ask, other, "other").result(timeout=5).text == "OK"
            assert pool.submit(ask, chosen).result(timeout=5).text == "OK"
            assert not waiting.done()
            start_stream.set()
            assert streaming.wait(10)
            assert waiting.result(timeout=5).text == "OK"
            assert chosen.ref in models._verified_cache_key
        finally:
            start_stream.set()
            finish.set()
        assert first.result(timeout=5).text == "OK"


def test_cache_keys_are_opt_in_opaque_and_stable_through_json_repair() -> None:
    chosen = model("custom", kind="compatible")
    other = model()
    fake = FakeProvider("OK", "OK", "OK", "invalid", '{"answer":"OK"}')
    models = gateway(fake, chosen, other)
    models.complete(chosen, system="", messages="Hi")
    models.complete(chosen, system="", messages="Hi", cache_key="  ")
    models.complete(other, system="", messages="Hi", cache_key="private")
    assert all("prompt_cache_key" not in req for req in fake.requests)
    key = "conversation/" + "x" * 64 + "\nα"
    models.complete_json(chosen, Answer, system="", prompt="Hi", cache_key=key)
    models.complete(chosen, system="", messages="Hi", cache_key=key + "2")
    initial, repair, different = [req["prompt_cache_key"] for req in fake.requests[3:]]
    assert initial == repair and different != initial
    assert 0 < len(initial) <= 64 and initial.isascii() and initial.isalnum()


def test_bare_400_tries_without_cache_routing_before_changing_effort() -> None:
    fake = FakeProvider(api_error(openai.BadRequestError, 400, "Invalid request"), "OK")
    chosen = model("custom", kind="compatible", dialect="reasoning_effort")
    result = gateway(fake, chosen).complete(
        chosen, system="", messages="Hi", effort="high", cache_key="key", json_mode=True,
    )
    original, retry = fake.requests
    assert original["prompt_cache_key"] == "key"
    assert retry == {k: v for k, v in original.items() if k != "prompt_cache_key"}
    assert retry["reasoning_effort"] == result.effort_applied == "high"
    assert result.notes == ()


def test_generic_bad_request_removes_one_option_per_retry_in_priority_order() -> None:
    bad = api_error(openai.BadRequestError, 400, "Invalid request")
    fake = FakeProvider(bad, bad, bad, bad, "OK")
    chosen = model("custom", kind="compatible", dialect="reasoning_effort")
    models = gateway(fake, chosen)
    result = models.complete(
        chosen, system="", messages="Hi", effort="medium", cache_key="key", json_mode=True,
    )
    assert result.effort_applied is None
    settings = ["prompt_cache_key", "reasoning_effort", "response_format", "stream_options"]
    assert [[name for name in settings if name in req] for req in fake.requests] == [
        settings[i:] for i in range(len(settings) + 1)
    ]
    models.complete(chosen, system="", messages="More", cache_key="another", json_mode=True)
    # Only the final retry succeeded. The other options were never specifically refused.
    assert fake.requests[-1]["prompt_cache_key"] == "another"
    assert "response_format" in fake.requests[-1] and "stream_options" not in fake.requests[-1]


def test_a_setting_a_server_refuses_is_dropped_once_and_admitted() -> None:
    def no_effort(request):
        if "reasoning_effort" in request:
            raise api_error(openai.BadRequestError, 400, "Unknown parameter: reasoning_effort")

    fake = FakeProvider("Fine.", rule=no_effort)
    server = model("llama-3", kind="compatible", dialect="reasoning_effort")
    completion = gateway(fake, server).complete(server, system="", messages="Hi", effort="high")
    assert completion.text == "Fine." and completion.effort_applied is None
    assert completion.notes == ("llama-3 refused the effort setting; used its default.",)
    assert len(fake.requests) == 2 and "reasoning_effort" not in fake.requests[1]


@pytest.mark.parametrize(
    ("error", "message"),
    [
        (
            api_error(openai.AuthenticationError, 401, "bad key"),
            "DeepSeek did not accept the API key.",
        ),
        (api_error(openai.NotFoundError, 404, "no model"), "DeepSeek has no model called"),
        (api_error(openai.RateLimitError, 429, "Insufficient Balance"), "busy or out of credit"),
        ({"content": "", "finish": "length"}, "ran out of room while thinking"),
        ({"content": " "}, "returned an empty answer"),
    ],
)
def test_failures_say_what_to_do(error, message) -> None:
    chosen = model()
    with pytest.raises(ModelError, match=message):
        gateway(FakeProvider(error), chosen).complete(chosen, system="", messages="Hi")


def test_a_model_that_cannot_see_is_not_sent_images() -> None:
    fake = FakeProvider("A cat.")
    blind = model("deepseek-v4-pro")
    completion = gateway(fake, blind).complete(
        blind, system="", messages="What is it?", images=[Image("image/png", b"png")]
    )
    assert fake.requests[0]["messages"][-1]["content"] == "What is it?"
    assert completion.notes == ("deepseek-v4-pro cannot see images; it read their text instead.",)

    seeing = model("deepseek-flash")
    gateway(fake, seeing).complete(
        seeing, system="", messages="What is it?", images=[Image("image/png", b"png")]
    )
    parts = fake.requests[1]["messages"][-1]["content"]
    assert parts[0] == {"type": "text", "text": "What is it?"}
    assert parts[1]["image_url"]["url"] == "data:image/png;base64,cG5n"


def test_only_the_model_that_thought_gets_its_thinking_back() -> None:
    fake = FakeProvider("Next.")
    coder = model("kimi-k2.7-code", kind="kimi")
    flash = model("deepseek-flash")
    history = [
        Turn("user", "First?"),
        Turn("assistant", "One.", coder.ref, "Kimi's thoughts"),
        Turn("user", "Second?"),
        Turn("assistant", "Two.", flash.ref, "DeepSeek's thoughts"),
        Turn("user", "Third?"),
    ]
    models = gateway(fake, coder, flash)
    models.complete(coder, system="", messages=history)
    models.complete(flash, system="", messages=history)
    to_kimi, to_deepseek = (request["messages"] for request in fake.requests)
    assert to_kimi[2] == {
        "role": "assistant",
        "content": "One.",
        "reasoning_content": "Kimi's thoughts",
    }
    assert to_kimi[4] == {"role": "assistant", "content": "Two."}
    # DeepSeek ignores earlier reasoning without tools, so none is sent.
    assert all("reasoning_content" not in message for message in to_deepseek)
    # Kimi K2.7 Code truncates below 16k output tokens.
    assert fake.requests[0]["max_tokens"] == 16_000


# Context sizing and recovery ---------------------------------------------------------


def _rejection(body, status=400):
    request = httpx.Request("POST", "https://model.test/v1")
    if status is None:
        return openai.APIError("Stream refused", request, body=body)
    kind = openai.BadRequestError if status == 400 else openai.UnprocessableEntityError
    return kind("Request refused", response=httpx.Response(status, request=request), body=body)


@pytest.mark.parametrize(("body", "status", "kind", "limit", "requested_input", "output"), [
    ({"message": "maximum context length is 8,192 tokens. Your messages resulted in "
                 "9,200 tokens."}, 400, "window", 8192, 9200, None),
    ({"error": {"message": "This model has a context window of 32768 tokens."}},
     422, "window", 32768, None, None),
    ({"message": "Details. " * 40 + "Exceeds the maximum context length of 16384."},
     400, "window", 16384, None, None),
    ({"message": "prompt is too long: 9200 tokens > 8192 maximum"},
     400, "window", 8192, 9200, None),
    ({"message": "For this context, the maximum allowed is 8192 tokens."},
     400, "window", 8192, None, None),
    ({"message": "maximum input tokens is 8,192"}, 400, "input", 8192, None, None),
    ({"message": "Input length (9000) exceeds maximum input tokens (8192)"},
     422, "input", 8192, 9000, None),
    ({"message": "Prompt tokens (9000) exceed max prompt length (8192)"},
     400, "input", 8192, 9000, None),
    ({"error": {"code": "context_length_exceeded", "context_length": 8192,
                "message": "You requested 9,200 tokens (7,200 in the messages, "
                           "2,000 in the completion)."}}, 400, "window", 8192, 7200, 2000),
    ({"code": "context_length_exceeded", "max_context_tokens": 8192,
      "requested_input_tokens": 7000, "requested_output_tokens": 2000},
     None, "window", 8192, 7000, 2000),
    ({"param": "max_tokens", "max_context_tokens": 8192, "input_tokens": 7000,
      "output_tokens": 2000}, 400, "window", 8192, 7000, 2000),
    ({"error": {"code": "token_limit_exceeded", "max_input_tokens": 8192,
                "prompt_tokens": 8500}}, None, "input", 8192, 8500, None),
    ({"detail": [{"loc": ["body", "messages"], "type": "value_error",
                  "msg": "Maximum context length is 4,096 tokens."}]},
     422, "window", 4096, None, None),
])
def test_context_rejections_distinguish_limits_from_requested_counts(
    body, status, kind, limit, requested_input, output,
):
    chosen = model("custom", kind="compatible", dialect="reasoning_effort")
    error = _rejection(body, status)
    fake = FakeProvider(error, '{"answer":"ok"}')
    models = gateway(fake, chosen)

    def ask():
        return models.complete_json(
            chosen, Answer, system="question", prompt="問" * (requested_input or 1),
            effort="high", cache_key="keep",
        )

    with pytest.raises(ContextLengthError, match="refused the request") as raised:
        ask()
    failure = raised.value
    assert failure.__cause__ is error and failure.model_ref == chosen.ref
    assert (failure.kind, failure.limit, failure.unit) == (kind, limit, "tokens")
    assert (failure.requested_input, failure.requested_output) == (requested_input, output)
    assert not failure.emitted and not failure.repair
    assert models.context_limits(chosen) == ContextLimits(**{kind: limit})
    assert not models._cache_key_probes and chosen.ref not in models._verified_cache_key
    assert len(fake.requests) == 1
    ask()
    first, second = fake.requests
    assert first == second
    assert first["prompt_cache_key"] == "keep" and first["reasoning_effort"] == "high"
    assert first["response_format"] == {"type": "json_object"}
    assert first["stream_options"] == {"include_usage": True}


@pytest.mark.parametrize(("body", "unit", "limit"), [
    ({"error": {"param": "messages[1].content", "code": "string_above_max_length",
                "message": "Expected a string with maximum length 8,192, got length 9,000."}},
     "chars", 8192),
    ({"message": "messages[1].content may have at most 1,024 bytes."}, "bytes", 1024),
    ({"param": "messages[1].content", "max_bytes": 100}, "bytes", 100),
    ({"param": "messages[1].content", "max_length": 2048, "unit": "BYTES"}, "bytes", 2048),
    ({"detail": [{"loc": ["body", "messages", 1, "content"], "type": "string_too_long",
                  "msg": "String should have at most 300 characters", "ctx": {"max_length": 300},
                  "input": "maximum context length is 1 token"}]}, "chars", 300),
])
def test_field_context_errors_never_limit_the_model(body, unit, limit):
    chosen = model()
    models = gateway(FakeProvider(_rejection(body, 422)), chosen)
    with pytest.raises(ContextLengthError) as raised:
        models.complete(chosen, system="", messages="text")
    failure = raised.value
    assert failure.param == "messages[1].content"
    assert (failure.kind, failure.unit, failure.limit) == ("field", unit, limit)
    assert models.context_window(chosen) is None


@pytest.mark.parametrize("error", [
    api_error(openai.RateLimitError, 429, "Maximum context length is 20 tokens"),
    api_error(openai.AuthenticationError, 401, "Maximum context length is 20 tokens"),
    api_error(openai.NotFoundError, 404, "Maximum context length is 20 tokens"),
    validation_error(400, "Maximum context length is 20 tokens", code="invalid_api_key"),
    validation_error(400, "Maximum context length is 20 tokens", code="model_not_found"),
    validation_error(400, "Maximum context length is 20 tokens", code="content_filter"),
    validation_error(400, "invalid request"),
    validation_error(400, "Maximum allowed is 1024 tokens"),
    validation_error(400, 'Invalid schema. Description: "maximum context length is 32 tokens"'),
    validation_error(400, 'Parameter validation failed: "maximum context length is 32 tokens"'),
    _rejection({"detail": [{"loc": ["body", "response_format", "json_schema", "description"],
                            "msg": "maximum context length is 32 tokens"}]}, 422),
    validation_error(400, "max_tokens is too large. Maximum allowed is 1024 tokens."),
    _rejection({"param": "max_tokens", "max_context_tokens": 8192, "input_tokens": 1,
                "message": "max_tokens is too large"}),
    _rejection({"param": "max_tokens", "max_context_tokens": 8192, "input_tokens": 1,
                "output_tokens": 10000, "code": "context_length_exceeded"}),
    validation_error(400, "Cannot change the context length", param="context_length"),
    validation_error(400, "Token limit exceeded", code="token_limit_exceeded"),
    validation_error(422, "Token limit exceeded", param="max_tokens", code="token_limit_exceeded"),
    _rejection({"detail": [{"loc": ["body", "messages"], "msg": "Invalid role",
                            "input": "maximum context length is 1 token"}]}, 422),
    _rejection({"code": "rate_limit_exceeded", "message": "Maximum allowed is 30 tokens"}, None),
])
def test_other_provider_errors_are_not_context_rejections(error):
    chosen = model()
    models = gateway(FakeProvider(error), chosen)
    with pytest.raises(ModelError) as raised:
        models.complete(chosen, system="", messages="?")
    assert not isinstance(raised.value, ContextLengthError)
    assert models.context_limits(chosen) == ContextLimits()


@pytest.mark.parametrize("param", [
    "thinking", "thinking.budget_tokens", "budget_tokens", "reasoning_effort", "effort",
    "max_tokens", "max_completion_tokens", "max_output_tokens", "response_format", "json_schema",
    "stream_options", "prompt_cache_key", "temperature", "top_p", "tools", "tool_choice",
])
def test_option_location_takes_precedence_over_quoted_context_limits(param):
    chosen = model()
    error = validation_error(400, "Maximum context length is 32 tokens", param=param)
    fake = FakeProvider(error)
    models = gateway(fake, chosen)
    with pytest.raises(ModelError) as raised:
        models.complete(chosen, system="", messages="?")
    assert not isinstance(raised.value, ContextLengthError)
    assert models.context_limits(chosen) == ContextLimits()


def test_thinking_budget_limit_uses_effort_fallback_without_learning_a_window():
    chosen = model("custom", kind="compatible", dialect="anthropic_budget")
    error = validation_error(400, "Maximum allowed is 1024 tokens", param="thinking.budget_tokens")
    fake = FakeProvider(error, "ok")
    models = gateway(fake, chosen)
    reply = models.complete(chosen, system="task", messages="?", effort="high", cache_key="key")
    first, second = fake.requests
    assert reply.text == "ok" and reply.effort_applied is None
    assert first["extra_body"]["thinking"]["budget_tokens"] == 16384
    assert second == {k: v for k, v in first.items() if k != "extra_body"}
    assert models.context_limits(chosen) == ContextLimits()


@pytest.mark.parametrize("fields", [
    {"max_context_tokens": value} for value in (True, False, -1, 0, 100.5)
] + [
    {"message": "Maximum context length is -700 tokens."},
    {"message": "Maximum context length is 2.5 tokens."},
    {"context_length": 8192, "max_context_tokens": 4000},
    {"context_length": 8192, "message": "Maximum context length is 8,000 tokens"},
    {"max_input_tokens": 8200, "prompt_tokens": 8000},
    {"context_length": 8192, "prompt_tokens": 7000, "completion_tokens": 1000},
    {"context_length": 8192, "message": "requested 9,000 (7,200 messages, 2,000 completion)"},
])
def test_inconsistent_context_diagnostics_do_not_seed_a_limit(fields):
    chosen = model()
    error = _rejection({"code": "context_length_exceeded", **fields})
    models = gateway(FakeProvider(error), chosen)
    with pytest.raises(ContextLengthError) as raised:
        models.complete(chosen, system="", messages="x" * 4000)
    assert raised.value.limit is None
    assert models.context_limits(chosen) == ContextLimits()


def test_numberless_context_refusals_use_estimates_and_respect_accepted_requests():
    chosen = model()
    error = validation_error(400, "Capacity exceeded", code="context_length_exceeded")
    fake = FakeProvider(error, "ok", error, error)
    models = gateway(fake, chosen)
    large = "x" * 8000
    medium = "x" * 5000
    large_cost = models.measure(chosen, system="", messages=large).input
    medium_cost = models.measure(chosen, system="", messages=medium).input
    with pytest.raises(ContextLengthError):
        models.complete(chosen, system="", messages=large)
    assert models.context_limits(chosen) == ContextLimits(input=large_cost // 2)
    models.complete(chosen, system="", messages=medium)
    assert models.context_window(chosen) is None
    with pytest.raises(ContextLengthError):
        models.complete(chosen, system="", messages=large)
    assert models.context_window(chosen) == medium_cost
    with pytest.raises(ContextLengthError):
        models.complete(chosen, system="", messages=medium)
    assert models.context_window(chosen) == medium_cost


@pytest.mark.parametrize("success_first", [True, False])
def test_numberless_context_error_cannot_override_a_larger_success(success_first):
    chosen = model()
    error = _rejection({"code": "context_length_exceeded"})
    fake = FakeProvider("ok", error) if success_first else FakeProvider(error, "ok")
    models = gateway(fake, chosen)
    accepted = "文" * (5000 - 8)
    refused = "文" * (600 - 8)
    if success_first:
        models.complete(chosen, system="", messages=accepted)
    with pytest.raises(ContextLengthError):
        models.complete(chosen, system="", messages=refused)
    if not success_first:
        assert models.context_limits(chosen) == ContextLimits(input=300)
        models.complete(chosen, system="", messages=accepted)
    assert models.context_limits(chosen) == ContextLimits()


class _CountingProvider(FakeProvider):
    def create(self, **request):
        yield from super().create(**request)
        yield SimpleNamespace(choices=[], usage={
            "prompt_tokens": 5000, "completion_tokens": 2000,
            "prompt_cache_hit_tokens": 4000, "completion_tokens_details": {"reasoning_tokens": 500},
        })


@pytest.mark.parametrize("success_first", [True, False])
def test_context_limits_respect_provider_success_in_either_order(success_first):
    chosen = model()
    smaller = [_rejection({"max_context_tokens": 6500}), _rejection({"max_input_tokens": 4900})]
    larger = [_rejection({"max_context_tokens": 7100}), _rejection({"max_input_tokens": 5100})]
    fake = _CountingProvider(*(["ok", *smaller] if success_first else [*smaller, "ok"]), *larger)
    models = gateway(fake, chosen)
    accepted = "文" * (2500 - 8)
    if success_first:
        models.complete(chosen, system="", messages=accepted)
    for _ in smaller:
        with pytest.raises(ContextLengthError):
            models.complete(chosen, system="", messages="?")
    if not success_first:
        assert models.context_limits(chosen) == ContextLimits(window=6500, input=4900)
        models.complete(chosen, system="", messages=accepted)
    assert models.context_limits(chosen) == ContextLimits(density=2)
    for _ in larger:
        with pytest.raises(ContextLengthError):
            models.complete(chosen, system="", messages="?")
    assert models.context_limits(chosen) == ContextLimits(window=7100, input=5100, density=2)
    assert models.context_window(chosen) == 5100


def test_concurrent_learning_is_scoped_to_provider_endpoint_model_and_gateway():
    chosen = model()
    barrier = Barrier(4)

    def rule(request):
        barrier.wait(timeout=5)
        value = int(request["messages"][-1]["content"])
        if value:
            raise _rejection({"max_context_tokens": value})

    models = gateway(_CountingProvider(rule=rule), chosen)

    def call(value):
        try:
            models.complete(chosen, system="", messages=str(value))
        except ContextLengthError:
            assert value

    with ThreadPoolExecutor(max_workers=4) as pool:
        list(pool.map(call, (0, 7100, 7200, 7400)))
    assert models.context_window(chosen) == 7100
    assert models.context_window(replace(chosen, provider_id="other")) is None
    assert models.context_window(replace(chosen, base_url="https://other.test/")) is None
    assert models.context_window(replace(chosen, model_id="other")) is None
    assert gateway(FakeProvider(), chosen).context_window(chosen) is None


def test_reserve_tokens_uses_resolved_thinking_or_the_wire_output_allowance():
    dialect = DIALECTS["qwen_budget"]
    assert dialect.reserve_tokens("high") == 16_384 + 4_096
    assert dialect.reserve_tokens("high", 10_000) == 10_000
    assert dialect.reserve_tokens("off", default_reply=512) == 512
    assert dialect.reserve_tokens(None) == 4096
    assert dialect.reserve_tokens("low", window=8192) == 2048 + 2048
    assert dialect.reserve_tokens(None, window=1024) == 512
    assert dialect.reserve_tokens(None, window=100_000) == 4096
    assert dialect.reserve_tokens(None, window=8192, default_reply=600) == 600
    assert dialect.reserve_tokens(None, max_tokens=3000, window=8192) == 3000
    dialect = DIALECTS["anthropic_budget"]
    assert dialect.thinking_budget("max") == 32_000
    assert dialect.reserve_tokens("max", 512, window=8192) == 40_000
    assert dialect.reserve_tokens("max", 50_000) == 50_000


def test_context_limit_density_preserves_provider_window_and_room_for_short_prompts():
    chosen = model()
    fake = FakeProvider(_rejection({
        "max_context_tokens": 8192, "requested_input": 5000, "requested_output": 4096,
    }), "ok")
    models = gateway(fake, chosen)
    original = "文" * (2500 - 8)
    assert models.measure(chosen, system="", messages=original) == Cost(2500, 4096)
    with pytest.raises(ContextLengthError):
        models.complete(chosen, system="", messages=original, max_tokens=4096)
    limits = models.context_limits(chosen)
    assert limits == ContextLimits(window=8192, density=2)
    short = models.measure(chosen, system="", messages="Hi")
    assert short.reserve == 2048 and input_budget(limits, short) == 2688
    explicit = models.measure(chosen, system="", messages="Hi", max_tokens=4096)
    assert explicit.input < input_budget(limits, explicit) == 1792
    result, view = run_fitted(
        models, chosen, max_tokens=4096, build=lambda target: (target, "", "Hi"),
        send=lambda _, s, m: models.complete(chosen, system=s, messages=m, max_tokens=4096),
    )
    assert result.text == "ok" and view is None


def test_numberless_context_hint_is_converted_to_provider_units_only_once():
    chosen = model()
    fake = _CountingProvider("ok", _rejection({"code": "context_length_exceeded"}))
    models = gateway(fake, chosen)
    models.complete(chosen, system="", messages="文" * (2500 - 8))
    with pytest.raises(ContextLengthError):
        models.complete(chosen, system="", messages="文" * (6000 - 8))
    limits = models.context_limits(chosen)
    assert limits == ContextLimits(input=6000, density=2)
    cost = models.measure(chosen, system="", messages="Hi")
    assert cost.reserve == 4096 and input_budget(limits, cost) == 2625


def test_fitted_image_ratio_only_guides_the_current_retry():
    chosen = model(vision=True)
    images = [Image("image/png", b"image")]
    fake = _CountingProvider(_rejection({
        "max_context_tokens": 8192, "requested_input": 5000, "requested_output": 4096,
    }), "ok")
    models = gateway(fake, chosen)

    def build(target):
        return target, "", "文" * ((target or 2500) - 8 - 256)

    result, view = run_fitted(
        models, chosen, build=build, max_tokens=4096, images=images,
        send=lambda _, s, m: models.complete(
            chosen, system=s, messages=m, max_tokens=4096, images=images,
        ),
    )
    assert result.text == "ok" and view == 1792
    assert models.context_limits(chosen) == ContextLimits(window=8192)


@pytest.mark.parametrize("schema_at", ["system", "end"])
def test_measure_matches_schema_position_reasoning_images_and_wire_reserve(schema_at, monkeypatch):
    chosen = model("custom", kind="compatible", dialect="always_thinks", vision=True)
    fake = FakeProvider('{"answer":"OK"}')
    models = gateway(fake, chosen)
    history = [
        Turn("assistant", "same", chosen.ref, "kept"),
        Turn("assistant", "other", "other", "discarded" * 200),
    ]
    messages = [*history, Turn("user", "question")]
    image = Image("image/png", b"x" * 1_000_000)
    with monkeypatch.context() as context:
        context.setattr(Image, "url", lambda _: pytest.fail("measure encoded an image"))
        cost = models.measure(
            chosen, system="sys", messages=messages, schema=Answer,
            schema_at=schema_at, images=[image],
        )
    assert not fake.requests and not models._clients and not models._contexts
    assert messages == [*history, Turn("user", "question")]
    models.complete_json(
        chosen, Answer, system="sys", prompt="question", history=history,
        schema_at=schema_at, images=[Image("image/png", b"x")],
    )
    wire = fake.requests[0]["messages"]
    texts = [wire[0]["content"], "same", "kept", "other", wire[-1]["content"][0]["text"]]
    assert "JSON schema" in texts[0 if schema_at == "system" else -1]
    assert cost == Cost(sum(map(tokens, texts)) + 4 * len(wire) + 256, 16_000, True)
    assert fake.requests[0]["max_tokens"] == cost.reserve
    blind = model("blind", kind="compatible", dialect="none", vision=False)
    assert models.measure(
        blind, system="", messages=messages, images=[image], max_tokens=333,
    ) == Cost(4 * 4 + tokens("same") + tokens("other") + tokens("question"), 333)
    assert models.measure(
        chosen, system="", messages=history, images=[image],
    ) == models.measure(chosen, system="", messages=history)


def test_remaining_model_calls_uses_phase_and_preflight_is_free():
    chosen = model()
    fake = FakeProvider("ok")
    budget = RunBudget(0, 0, gathering_limit=1, total_limit=2)
    models = BudgetedGateway(gateway(fake, chosen), budget)
    assert models.measure(chosen, system="", messages="x") == Cost(9, 4096)
    assert models.context_limits(chosen) == ContextLimits()
    assert models.context_window(chosen) is None
    assert budget.remaining_model_calls() == 1 and budget.model_calls == 0
    models.complete(chosen, system="", messages="x")
    assert budget.remaining_model_calls() == 0
    assert budget.exhausted == []
    budget.phase = "finalize"
    assert budget.remaining_model_calls() == 1
    models.complete(chosen, system="", messages="x")
    assert budget.remaining_model_calls() == 0
    assert budget.model_calls == len(fake.requests) == 2


def test_compact_json_repair_omits_invalid_assistant_and_reasoning_only_when_needed():
    chosen = model("custom", kind="compatible", dialect="always_thinks")
    fake = FakeProvider(
        _rejection({"max_input_tokens": 512}),
        {"content": "not JSON", "reasoning": "x" * 4000},
        '{"answer":"OK"}',
    )
    models = gateway(fake, chosen)
    with pytest.raises(ContextLengthError):
        models.complete(chosen, system="", messages="?")
    answer, _ = models.complete_json(
        chosen, Answer, system="task", prompt="?",
        history=[Turn("user", "history"), Turn("assistant", "answer")],
        schema_at="end", cache_key="same",
    )
    assert answer.answer == "OK"
    _, first, repair = fake.requests
    assert repair["messages"][:-1] == first["messages"][:-1]
    assert repair["prompt_cache_key"] == first["prompt_cache_key"] == "same"
    assert [m["role"] for m in repair["messages"]] == ["system", "user", "assistant", "user"]
    assert repair["messages"][-1]["content"].startswith(
        first["messages"][-1]["content"] + "\n\nInvalid JSON",
    )


def test_known_context_limit_stops_oversize_compact_repair_before_admission():
    chosen = model()
    fake = FakeProvider(_rejection({"max_input_tokens": 1498}), "invalid", '{"answer":"wrong"}')
    gateway_ = gateway(fake, chosen)
    with pytest.raises(ContextLengthError):
        gateway_.complete(chosen, system="", messages="?")
    budget = RunBudget(0, 0, 3, 3)
    models = BudgetedGateway(gateway_, budget)
    base = models.measure(chosen, system="", messages="", schema=Answer)
    assert input_budget(models.context_limits(chosen), base) == 1310
    prompt = "文" * (1310 - base.input)
    with pytest.raises(ContextLengthError) as raised:
        models.complete_json(chosen, Answer, system="", prompt=prompt)
    assert raised.value.repair and not raised.value.emitted
    assert budget.model_calls == 1 and len(fake.requests) == 2


@pytest.mark.parametrize("compact_fits", [True, False])
def test_fitted_json_repair_refusal_allows_one_smaller_measured_repair(compact_fits):
    chosen = model()
    rejection = _rejection({"max_input_tokens": 512})
    fake = FakeProvider(
        "invalid" * 500, rejection,
        '{"answer":"OK"}' if compact_fits else _rejection({"max_input_tokens": 32}),
        '{"answer":"wrong"}',
    )
    budget = RunBudget(0, 0, 4, 4)
    models = BudgetedGateway(gateway(fake, chosen), budget)

    def ask():
        return run_fitted(
            models, chosen, schema=Answer,
            build=lambda target: (target, "task", "x" * (target or 1000)),
            send=lambda _, s, m: models.complete_json(chosen, Answer, system=s, prompt=m),
        )

    if compact_fits:
        (answer, _), view = ask()
        assert answer.answer == "OK" and view is None
    else:
        with pytest.raises(ContextLengthError) as raised:
            ask()
        assert raised.value.repair and raised.value.limit == 32
    assert len(fake.requests) == budget.model_calls == 3
    first, full, compact = (request["messages"] for request in fake.requests)
    assert full[-2]["content"] == "invalid" * 500
    assert compact[0] == first[0]
    assert [m["role"] for m in compact] == ["system", "user"]
    assert compact[1]["content"].startswith(first[1]["content"] + "\n\nInvalid JSON")


def test_compact_json_repair_needs_an_available_admission():
    chosen = model()
    fake = FakeProvider("invalid" * 500, _rejection({"max_input_tokens": 512}), '{"answer":"OK"}')
    budget = RunBudget(0, 0, 2, 2)
    models = BudgetedGateway(gateway(fake, chosen), budget)
    with pytest.raises(ModelError, match="budget is exhausted"):
        models.complete_json(chosen, Answer, system="task", prompt="?")
    assert len(fake.requests) == budget.model_calls == 2


def test_fitted_json_repair_overflow_is_terminal_and_counted_once():
    chosen = model()
    fake = FakeProvider("invalid", _rejection({"max_input_tokens": 1000}), '{"answer":"wrong"}')
    budget = RunBudget(0, 0, 4, 4)
    models = BudgetedGateway(gateway(fake, chosen), budget)
    with pytest.raises(ContextLengthError) as raised:
        run_fitted(
            models, chosen, schema=Answer,
            build=lambda target: (target, "task", "x" * (target or 8000)),
            send=lambda _, s, m: models.complete_json(chosen, Answer, system=s, prompt=m),
        )
    assert raised.value.repair and not raised.value.emitted
    assert len(fake.requests) == budget.model_calls == 2


@pytest.mark.parametrize("failure", [
    _rejection({"code": "context_length_exceeded", "max_context_tokens": 8000,
                "requested_input": 9000}, None),
    _rejection({"code": "context_length_exceeded"}, None),
    validation_error(400, "unsupported", param="prompt_cache_key"),
    validation_error(400, "invalid request"),
    httpx.ReadError("connection broke"),
    None,
])
def test_emitted_whitespace_prevents_any_gateway_or_fitted_retry(failure):
    class Stream(FakeProvider):
        def create(self, **request):
            yield from super().create(**request)
            if failure:
                raise failure

    chosen = model("custom", kind="compatible", dialect="reasoning_effort")
    fake = Stream("  ")
    models = gateway(fake, chosen)
    visible = []
    with pytest.raises(ModelError) as raised:
        run_fitted(
            models, chosen, effort="high",
            build=lambda target: (target, "", "x" * (target or 8000)),
            send=lambda _, s, m: models.complete(
                chosen, system=s, messages=m, on_text=visible.append,
                cache_key="cache", effort="high", json_mode=True,
            ),
        )
    if type(failure) is openai.APIError:
        assert isinstance(raised.value, ContextLengthError) and raised.value.emitted
    assert visible == ["  "] and len(fake.requests) == 1
    assert not models._without_cache_key and not models._cache_key_probes
    assert models.context_limits(chosen) == ContextLimits()


@pytest.mark.parametrize("known", [False, True])
def test_fitted_preserves_the_original_wire_request_under_budget(known):
    chosen = model("custom", kind="compatible", dialect="always_thinks")
    fake = FakeProvider(*([_rejection({"max_context_tokens": 32000})] if known else []), "ok")
    models = gateway(fake, chosen)
    if known:
        with pytest.raises(ContextLengthError):
            models.complete(chosen, system="learn", messages="?")
    history = [Turn("assistant", "a", chosen.ref, "thinking"), Turn("user", "  q\n")]
    original = object()
    built = []

    def build(target):
        built.append(target)
        return original, "  system\n", history

    def send(view, system, messages):
        assert view is original and messages is history
        return models.complete(chosen, system=system, messages=messages, cache_key="key")

    result, view = run_fitted(models, chosen, build=build, send=send, soft_cap=1000)
    assert result.text == "ok" and view is original and built == [None]
    assert fake.requests[-1] == {
        "model": "custom", "stream": True, "stream_options": {"include_usage": True},
        "prompt_cache_key": "key", "max_tokens": 16_000,
        "messages": [
            {"role": "system", "content": "  system\n"},
            {"role": "assistant", "content": "a", "reasoning_content": "thinking"},
            {"role": "user", "content": "  q\n"},
        ],
    }


def test_fitted_learns_then_preflights_the_next_request_without_extra_admissions():
    chosen = model()
    fake = FakeProvider(
        _rejection({"max_input_tokens": 2048}), _rejection({"max_input_tokens": 1024}), "ok",
    )
    budget = RunBudget(0, 0, 4, 4)
    models = BudgetedGateway(gateway(fake, chosen), budget)
    built = []

    def build(target):
        built.append(target)
        return target, "", "x" * (4 * ((target or 4096) - 8))

    def send(_, system, messages):
        return models.complete(chosen, system=system, messages=messages)

    result, view = run_fitted(models, chosen, build=build, send=send)
    assert result.text == "ok" and view == 896
    assert built == [None, 1792, 896]
    assert budget.model_calls == len(fake.requests) == 3
    built.clear()
    result, view = run_fitted(models, chosen, build=build, send=send)
    assert built == [None, 896] and view == 896
    assert budget.model_calls == len(fake.requests) == 4
    assert fake.requests[-2] == fake.requests[-1]


def test_fitted_soft_cap_is_opt_in_and_a_minimum_view_is_sent_once():
    chosen = model()
    fake = FakeProvider(_rejection({"code": "context_length_exceeded"}))
    models = gateway(fake, chosen)
    built = []

    def build(target):
        built.append(target)
        return target, "task", "文" * (1200 if target is None else 800)

    with pytest.raises(ContextLengthError):
        run_fitted(
            models, chosen, build=build, soft_cap=600, max_retries=0,
            send=lambda _, s, m: models.complete(chosen, system=s, messages=m),
        )
    assert built == [None, 600] and len(fake.requests) == 1
    assert fake.requests[0]["messages"][-1]["content"] == "文" * 800


@pytest.mark.parametrize(("field", "kind", "target"), [
    ("max_context_tokens", "window", 2187), ("max_input_tokens", "input", 2625),
])
def test_fitted_calibrates_future_calls_when_the_estimator_undercounts(field, kind, target):
    chosen = model()
    fake = FakeProvider(_rejection({field: 6000, "requested_input": 8000}), "ok")
    models = gateway(fake, chosen)
    built = []

    def build(budget):
        built.append(budget)
        return budget, "", "x" * (4 * ((budget or 4000) - 8))

    for _ in range(2):
        result, view = run_fitted(
            models, chosen, build=build, max_tokens=1000,
            send=lambda _, s, m: models.complete(chosen, system=s, messages=m, max_tokens=1000),
        )
        assert view == target and result.text == "ok"
        assert models.context_limits(chosen) == ContextLimits(**{kind: 6000}, density=2)
    assert built == [None, target, None, target]
    assert len(fake.requests) == 3 and fake.requests[1] == fake.requests[2]


@pytest.mark.parametrize(("stop", "allowed", "shrink", "attempts"), [
    (True, True, True, 1),
    (False, False, True, 1),
    (False, True, False, 1),
    (False, True, True, 3),
])
def test_fitted_retries_only_smaller_requests_within_the_bound(stop, allowed, shrink, attempts):
    chosen = model()
    fake = FakeProvider(_rejection({"code": "context_length_exceeded"}))
    models = gateway(fake, chosen)

    def build(target):
        size = target if target and shrink else 4096
        return target, "", "文" * size

    with pytest.raises(ContextLengthError):
        run_fitted(
            models, chosen, build=build,
            send=lambda _, s, m: models.complete(chosen, system=s, messages=m),
            stopping=lambda: stop, can_retry=lambda: allowed,
        )
    sizes = [len(request["messages"][-1]["content"]) for request in fake.requests]
    assert len(sizes) == attempts
    assert all(after < before for before, after in zip(sizes, sizes[1:], strict=False))


@pytest.mark.parametrize(("replacement", "retries"), [("文" * 900, 0), ("x" * 800, 1)])
def test_fitted_field_retry_requires_reducing_the_rejected_field_in_its_unit(
    replacement, retries,
):
    chosen = model()
    fake = FakeProvider(
        _rejection({"param": "messages[1].content", "message": "At most 900 bytes"}), "ok",
    )
    models = gateway(fake, chosen)

    def build(target):
        if target is None:
            return target, "history " * 2000, "x" * 1000
        return target, "", replacement

    def ask():
        return run_fitted(
            models, chosen, build=build,
            send=lambda _, s, m: models.complete(chosen, system=s, messages=m),
        )

    if retries:
        assert ask()[0].text == "ok"
    else:
        with pytest.raises(ContextLengthError):
            ask()
    assert len(fake.requests) == 1 + retries
    assert models.context_window(chosen) is None


@pytest.mark.parametrize("shrink", [True, False])
def test_fitted_field_retry_tracks_the_prompt_after_history_removal(shrink):
    chosen = model()
    fake = FakeProvider(
        _rejection({"param": "messages[3].content", "message": "At most 900 bytes"}), "ok",
    )
    models = gateway(fake, chosen)
    prompt = Turn("user", "文" * 400)  # 1,200 UTF-8 bytes

    def build(target):
        if target is None:
            return target, "", [Turn("user", "history"), Turn("assistant", "a" * 2000), prompt]
        return target, "", [Turn("user", "文" * 300) if shrink else prompt]

    def ask():
        return run_fitted(
            models, chosen, build=build,
            send=lambda _, s, m: models.complete(chosen, system=s, messages=m),
        )

    if shrink:
        assert ask()[0].text == "ok" and len(fake.requests) == 2
    else:
        with pytest.raises(ContextLengthError):
            ask()
        assert len(fake.requests) == 1


# Settings → Models ------------------------------------------------------------------


@pytest.fixture
def listed_models(monkeypatch: pytest.MonkeyPatch):
    """Answer GET /models for connection tests; returns the requests seen."""

    seen: list[httpx.Request] = []
    real_client = httpx.AsyncClient

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if request.headers.get("authorization") != f"Bearer {KEY}":
            return httpx.Response(401, json={"error": "no"})
        return httpx.Response(200, json={"data": [{"id": "kimi-k3"}, {"id": "kimi-k2.6"}]})

    monkeypatch.setattr(
        service_settings.httpx,
        "AsyncClient",
        lambda **kwargs: real_client(transport=httpx.MockTransport(handler), **kwargs),
    )
    return seen


def overview(client: TestClient) -> dict:
    response = client.get("/api/settings/models", headers=SIDECAR)
    assert response.status_code == 200
    return response.json()


@pytest.mark.parametrize("reverse", [False, True])
def test_orphaned_language_job_needs_an_explicit_connection_choice(
    tmp_path: Path, reverse: bool,
) -> None:
    addresses = ["https://one.example/v1", "https://two.example/v1"]
    providers = [
        {"kind": "qwen", "baseUrl": url, "apiKey": KEY, "models": ["reader"]} for url in addresses
    ]
    job = {"model": "qwen/reader", "effort": "max"}
    saved = {"providers": providers[::-1] if reverse else providers, "roles": {"ask": job}}
    (tmp_path / "service-settings.json").write_text(json.dumps(saved))
    with TestClient(create_app(settings_for(tmp_path), background_tasks=False)) as client:
        found = overview(client)
        ask = next(role for role in found["roles"] if role["id"] == "ask")
        assert ask["model"] is None and ask["effort"] == job["effort"]
        refs = {p["baseUrl"]: p["models"][0]["ref"] for p in found["providers"]}
        assert set(refs) == set(addresses)
        assert len(set(refs.values())) == 2 and job["model"] not in refs.values()
        selected = refs[addresses[1]]
        client.put(
            "/api/settings/model-roles", headers=SIDECAR,
            json={"roles": {"ask": {**job, "model": selected}}},
        ).raise_for_status()

    providers, choices = ServiceSettingsStore(tmp_path / "service-settings.json").models()
    assert choices["ask"] == {**job, "model": selected}
    restored = {p["id"]: p["baseUrl"] for p in providers}
    assert restored[selected.split("/", 1)[0]] == addresses[1]


def test_restoring_language_jobs_clears_only_missing_models_and_keeps_effort(
    tmp_path: Path,
) -> None:
    path = tmp_path / "service-settings.json"
    path.write_text(json.dumps({
        "providers": [
            {"id": "dropped", "kind": "compatible", "baseUrl": "https://[", "models": ["reader"]},
            {"id": "kept", "kind": "compatible", "models": ["reader"]},
        ],
        "roles": {
            "ask": {"model": "dropped/reader", "effort": "max"},
            "analysis": {"model": "kept/removed", "effort": "low"},
            "outputs": {"model": "kept/reader", "effort": "high"},
        },
    }))
    providers, jobs = ServiceSettingsStore(path).models()
    assert [provider["id"] for provider in providers] == ["kept"]
    assert jobs == {
        "ask": {"model": None, "effort": "max"},
        "analysis": {"model": None, "effort": "low"},
        "outputs": {"model": "kept/reader", "effort": "high"},
    }


def test_an_existing_setup_becomes_a_deepseek_provider(tmp_path: Path) -> None:
    with TestClient(create_app(settings_for(tmp_path, deepseek_api_key=KEY))) as client:
        models = overview(client)
        response = client.get("/api/settings/models", headers=SIDECAR)

    assert KEY not in response.text
    assert models["fromEnvironment"] is True
    [deepseek] = models["providers"]
    assert deepseek["name"] == "DeepSeek" and deepseek["keySource"] == "environment"
    assert deepseek["keyHint"] == "1234" and deepseek["status"]["state"] == "configured"
    flash, pro = deepseek["models"]
    assert (flash["id"], flash["label"], flash["vision"]) == ("deepseek-flash", "Flash", True)
    assert [level["id"] for level in flash["levels"]] == ["off", "low", "high", "max"]
    assert (pro["id"], pro["vision"]) == ("deepseek-v4-pro", False)
    roles = {role["id"]: role for role in models["roles"]}
    assert roles["analysis"]["model"] == "deepseek/deepseek-flash"
    assert (roles["analysis"]["effort"], roles["ask"]["effort"]) == ("low", "high")
    assert roles["photos"]["model"] == "deepseek/deepseek-flash"
    assert all(role["problem"] is None for role in roles.values())


def test_a_language_model_saved_by_the_first_settings_page_carries_over(tmp_path: Path) -> None:
    path = tmp_path / "service-settings.json"
    path.write_text(
        json.dumps(
            {
                "version": 1,
                "values": {
                    "llm_provider": "compatible",
                    "llm_api_key": KEY,
                    "llm_base_url": "http://10.0.0.9:8000/v1",
                    "llm_model": "qwen3-32b",
                    "stt_provider": "sensevoice",
                },
            }
        )
    )
    with TestClient(create_app(settings_for(tmp_path))) as client:
        [provider] = overview(client)["providers"]
        assert (provider["kind"], provider["baseUrl"]) == ("compatible", "http://10.0.0.9:8000/v1")
        assert [m["id"] for m in provider["models"]] == ["qwen3-32b"]
        client.put(
            "/api/settings/providers/compatible",
            headers=SIDECAR,
            json={"name": "Lab server"},
        )
    saved = json.loads(path.read_text())
    assert saved["version"] == 3 and "llm_api_key" not in saved["values"]
    assert saved["values"]["stt_provider"] == "sensevoice"
    assert saved["providers"][0]["name"] == "Lab server"
    assert saved["providers"][0]["apiKey"] == KEY


def test_provider_rename_preserves_an_intervening_add_and_job_save(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    with TestClient(create_app(settings_for(tmp_path, deepseek_api_key=KEY))) as client:
        store = client.app.state.service_settings
        commit = store.mutate_model_providers
        selection = {"ask": {"model": "kimi/kimi-k3", "effort": "max"}}

        def interleave(*args, **kwargs):
            # Both writes finish after the request starts, before its locked mutation.
            monkeypatch.setattr(store, "mutate_model_providers", commit)
            client.post(
                "/api/settings/providers", headers=SIDECAR,
                json={"kind": "kimi", "apiKey": KEY, "models": ["kimi-k3"]},
            ).raise_for_status()
            client.put(
                "/api/settings/model-roles", headers=SIDECAR, json={"roles": selection},
            ).raise_for_status()
            commit(*args, **kwargs)

        monkeypatch.setattr(store, "mutate_model_providers", interleave)
        client.put(
            "/api/settings/providers/deepseek", headers=SIDECAR, json={"name": "Renamed"},
        ).raise_for_status()

    providers, roles = ServiceSettingsStore(tmp_path / "service-settings.json").models()
    assert {p["id"]: p["name"] for p in providers} == {"deepseek": "Renamed", "kimi": "Kimi"}
    assert roles["ask"] == selection["ask"]


def test_providers_are_added_tested_and_given_jobs(tmp_path: Path, listed_models) -> None:
    with TestClient(create_app(settings_for(tmp_path, deepseek_api_key=KEY))) as client:
        # Try before adding: the models it offers come back.
        tried = client.post(
            "/api/settings/providers/test",
            headers=SIDECAR,
            json={"kind": "kimi", "apiKey": KEY},
        ).json()
        assert tried["ok"] and tried["available"] == ["kimi-k2.6", "kimi-k3"]
        assert str(listed_models[-1].url) == "https://api.moonshot.ai/v1/models"

        added = client.post(
            "/api/settings/providers",
            headers=SIDECAR,
            json={"kind": "kimi", "apiKey": KEY, "models": ["kimi-k3", "kimi-k2.6"]},
        )
        assert added.status_code == 201
        kimi = next(p for p in added.json()["providers"] if p["id"] == "kimi")
        assert [(m["label"], m["vision"]) for m in kimi["models"]] == [
            ("K3", True),
            ("kimi-k2.6", True),
        ]
        assert [level["label"] for level in kimi["models"][1]["levels"]] == ["Off", "On"]

        roles = client.put(
            "/api/settings/model-roles",
            headers=SIDECAR,
            json={"roles": {"ask": {"model": "kimi/kimi-k3", "effort": "max"}}},
        ).json()["roles"]
        assert next(r for r in roles if r["id"] == "ask")["model"] == "kimi/kimi-k3"
        health = client.get("/api/health", headers=SIDECAR).json()
        assert (health["askModel"], health["analysisModel"]) == ("Kimi · K3", "DeepSeek · Flash")

        # The model menu lists what is ready, with its levels, and no secrets.
        menu = client.get("/api/models", headers=SIDECAR)
        assert KEY not in menu.text
        assert menu.json()["default"] == {"model": "kimi/kimi-k3", "effort": "max"}
        assert [m["display"] for m in menu.json()["models"]] == [
            "DeepSeek · Flash",
            "DeepSeek · V4 Pro",
            "Kimi · K3",
            "Kimi · kimi-k2.6",
        ]

        # A failed test marks the provider until its key changes.
        failed = client.post(
            "/api/settings/providers/kimi/test", headers=SIDECAR, json={"apiKey": "sk-wrong-00001"}
        ).json()
        assert not failed["ok"] and failed["message"] == "Kimi did not accept this API key."
        assert (
            client.post("/api/settings/providers/kimi/test", headers=SIDECAR, json={}).json()[
                "overview"
            ]["providers"][1]["status"]["state"]
            == "configured"
        )

        # Removing a provider moves its jobs to a model that is still there.
        after = client.delete("/api/settings/providers/kimi", headers=SIDECAR).json()
        ask = next(r for r in after["roles"] if r["id"] == "ask")
        assert ask["model"] == "deepseek/deepseek-flash" and ask["effort"] == "max"


@pytest.mark.parametrize(
    ("payload", "message"),
    [
        ({"kind": "somebody"}, "Choose a kind of provider."),
        ({"kind": "glm", "baseUrl": "open.bigmodel.cn"}, "Base URL: use a full address"),
        ({"kind": "glm", "baseUrl": "https://["}, "Base URL: use a full address"),
        ({"kind": "glm", "baseUrl": "https://host:99999"}, "Base URL: use a full address"),
        ({"kind": "glm", "models": [{"id": [KEY]}]}, "Model"),
        ({"kind": "glm", "apiKey": "two words"}, "API key: paste the key on its own"),
        ({"kind": "glm", "models": ["glm 5"]}, "Model: use the model's id"),
        ({"kind": "glm", "models": ["glm-5.3", "glm-5.3"]}, "A model is listed twice."),
        ({"kind": "glm", "models": [{"id": "x", "dialect": "telepathy"}]}, "unknown thinking"),
    ],
)
def test_providers_that_cannot_work_are_refused(tmp_path: Path, payload, message) -> None:
    with TestClient(create_app(settings_for(tmp_path))) as client:
        response = client.post("/api/settings/providers", headers=SIDECAR, json=payload)
    assert response.status_code == 422 and message in response.json()["detail"]


def test_a_provider_without_a_key_is_listed_but_not_offered(tmp_path: Path) -> None:
    with TestClient(create_app(settings_for(tmp_path))) as client:
        [deepseek] = overview(client)["providers"]
        assert deepseek["status"] == {
            "state": "not_configured",
            "summary": "Needs an API key.",
            "check": None,
        }
        assert client.get("/api/models", headers=SIDECAR).json()["models"] == []
        roles = {role["id"]: role for role in overview(client)["roles"]}
        assert roles["ask"]["problem"] == "DeepSeek needs an API key."
        # A self-hosted server needs no key.
        added = client.post(
            "/api/settings/providers",
            headers=SIDECAR,
            json={
                "kind": "compatible",
                "baseUrl": "http://127.0.0.1:11434/v1",
                "models": ["qwen3:8b"],
            },
        ).json()
        assert added["providers"][1]["status"]["state"] == "configured"
        assert [m["ref"] for m in client.get("/api/models", headers=SIDECAR).json()["models"]] == [
            "compatible/qwen3:8b"
        ]


def test_a_paired_phone_may_list_models_but_never_set_them_up(tmp_path: Path) -> None:
    settings = settings_for(tmp_path, deepseek_api_key=KEY)
    store = ServiceSettingsStore(settings.service_settings_file)
    guard = PairingExchangeGuard()
    sidecar_app = create_app(
        settings, service_settings=store, pairing_exchange_guard=guard
    )
    gateway_app = create_app(
        settings,
        allow_sidecar_auth=False,
        mobile_gateway=MobileGatewayRuntime(enabled=False),
        service_settings=store,
        pairing_exchange_guard=guard,
    )
    with TestClient(sidecar_app) as sidecar, TestClient(gateway_app) as phone_app:
        pairing = sidecar.post(
            "/api/pairing/sessions", headers=SIDECAR, json={"scopes": ["api:access"]}
        ).json()
        token = phone_app.post(
            "/api/pairing/exchange",
            json={
                "pairingId": pairing["pairingId"],
                "pairingCode": pairing["pairingCode"],
                "deviceName": "Phone",
                "platform": "ios",
            },
        ).json()["accessToken"]
        phone = {"Authorization": f"Bearer {token}"}
        menu = phone_app.get("/api/models", headers=phone)
        assert menu.status_code == 200 and KEY not in menu.text
        assert phone_app.get("/api/settings/models", headers=phone).status_code == 403
        assert (
            phone_app.post(
                "/api/settings/providers", headers=phone, json={"kind": "glm"}
            ).status_code
            == 403
        )
        # A job changed on the desktop reaches the phone's app at once.
        sidecar.put(
            "/api/settings/model-roles",
            headers=SIDECAR,
            json={"roles": {"ask": {"model": "deepseek/deepseek-v4-pro", "effort": "max"}}},
        )
        assert phone_app.get("/api/models", headers=phone).json()["default"] == {
            "model": "deepseek/deepseek-v4-pro",
            "effort": "max",
        }


# Switching models mid-conversation --------------------------------------------------


def test_a_conversation_can_switch_model_and_effort_at_any_turn(tmp_path: Path) -> None:
    def answer(request):
        # Each model cites the evidence it was given, and says who it is.
        return {
            "content": f"{request['model']}: CD3D marks T cells [1].",
            "reasoning": f"thoughts of {request['model']}",
        }

    fake = FakeProvider(agent_replies(answer))
    app = create_app(
        settings_for(tmp_path, deepseek_api_key=KEY), model_client_factory=fake.factory
    )
    with TestClient(app) as client:
        client.post(
            "/api/settings/providers",
            headers=SIDECAR,
            json={"kind": "kimi", "apiKey": KEY, "models": ["kimi-k2.7-code"]},
        )
        base_id = client.post(
            "/api/knowledge-bases",
            headers=SIDECAR,
            json={
                "title": "Cells",
                "question": "What marks cells?",
                "description": "Markers.",
            },
        ).json()["id"]
        client.post(
            "/api/sources",
            headers=SIDECAR,
            json={
                "title": "Markers",
                "kind": "note",
                "knowledgeBaseId": base_id,
                "content": "CD3D is a marker of T cells.",
            },
        )
        session_id = client.post(
            f"/api/knowledge-bases/{base_id}/sessions", headers=SIDECAR, json={}
        ).json()["id"]

        def ask(content: str, **choice) -> dict:
            return ask_turn(
                client, session_id, {"content": content, **choice}, headers=SIDECAR
            )["assistantMessage"]

        # The Ask job's defaults when nothing is picked.
        first = ask("Which marker identifies T cells?")
        assert first["content"].startswith("deepseek-flash:")
        assert first["context"]["responderMode"] == "model"
        assert (first["context"]["modelLabel"], first["context"]["effortLabel"]) == (
            "DeepSeek · Flash",
            "High",
        )
        assert first["context"]["reasoning"] == "thoughts of deepseek-flash"

        second = ask(
            "Think harder: which marker identifies T cells?",
            model="kimi/kimi-k2.7-code",
            effort="max",
        )
        assert second["content"].startswith("kimi-k2.7-code:")
        assert second["context"]["model"] == "kimi/kimi-k2.7-code"
        assert second["context"]["effortLabel"] is None  # it has no setting

        third = ask(
            "Once more: which marker identifies T cells?", model="kimi/kimi-k2.7-code", effort="max"
        )
        assert third["context"]["model"] == "kimi/kimi-k2.7-code"

        # Identify generation by its native tool catalogue and exclude the audit fork.
        def last_generation():
            for request in reversed(fake.requests):
                names = {t["function"]["name"] for t in request.get("tools", [])}
                if "report_checks" not in names:
                    continue
                tail = request["messages"][-1]["content"]
                if '"draftHash"' not in tail:
                    return request
            pytest.fail("Expected a native Ask step")

        # A provider switch imports the published exchange as quoted user data. Only
        # assistants from the new epoch may replay this provider's own thinking.
        history = last_generation()["messages"]
        assert any(first["content"] in str(msg["content"]) for msg in history)
        assert all("thoughts of deepseek" not in str(msg) for msg in history)
        [prior] = [
            msg for msg in history if msg["role"] == "assistant" and not msg.get("tool_calls")
        ]
        assert prior["content"] == second["content"]
        assert prior["reasoning_content"] == "thoughts of kimi-k2.7-code"

        fourth = ask(
            "Back to DeepSeek: which marker identifies T cells?",
            model="deepseek/deepseek-flash",
            effort="medium",
        )
        assert fourth["context"]["effortLabel"] == "High"
        assert "Flash has no Medium setting; used High." in fourth["context"]["notes"]
        assert fourth["context"]["coverage"]["status"] == "complete"
        last = last_generation()
        assert last["reasoning_effort"] == "high"
        assert all(
            "thoughts of kimi" not in (message.get("reasoning_content") or "")
            for message in last["messages"]
        )

        # Every earlier answer keeps the label of the model that wrote it.
        messages = client.get(f"/api/sessions/{session_id}", headers=SIDECAR).json()["messages"]
        labels = [m["context"]["modelLabel"] for m in messages if m["role"] == "assistant"]
        assert labels == [
            "DeepSeek · Flash",
            "Kimi · kimi-k2.7-code",
            "Kimi · kimi-k2.7-code",
            "DeepSeek · Flash",
        ]

        with pytest.raises(AnswerStreamError, match="not set up") as gone:
            ask("Hello?", model="glm/glm-5.3")
        assert gone.value.status == 400


def test_a_failing_model_keeps_the_question_and_trace_for_retry(tmp_path: Path) -> None:
    fake = FakeProvider(api_error(openai.RateLimitError, 429, "Insufficient Balance"))
    app = create_app(
        settings_for(tmp_path, deepseek_api_key=KEY), model_client_factory=fake.factory
    )
    with TestClient(app) as client:
        base_id = client.post(
            "/api/knowledge-bases",
            headers=SIDECAR,
            json={
                "title": "Cells",
                "question": "What marks cells?",
                "description": "Markers.",
            },
        ).json()["id"]
        client.post(
            "/api/sources",
            headers=SIDECAR,
            json={
                "title": "Markers",
                "kind": "note",
                "knowledgeBaseId": base_id,
                "content": "CD3D is a marker of T cells.",
            },
        )
        session_id = client.post(
            f"/api/knowledge-bases/{base_id}/sessions", headers=SIDECAR, json={}
        ).json()["id"]
        client.put("/api/settings/developer", headers=SIDECAR, json={"traces": True})
        payload = {"content": "Which marker identifies T cells?", "style": "concise"}
        session_path = f"/api/sessions/{session_id}"
        response = client.post(f"{session_path}/messages/stream", json=payload, headers=SIDECAR)
        event, failure = read_events(response)[-1]
        assert event == "error" and failure["status"] == 502
        assert "Insufficient Balance" in failure["detail"]
        [question] = client.get(session_path, headers=SIDECAR).json()["messages"]
        assert failure["questionId"] == question["id"]
        assert question["role"] == "user" and question["content"] == payload["content"]
        assert question["context"]["interrupted"] == "failed"
        assert question["context"]["modelError"] == failure["detail"]
        assert question["context"]["askFailure"] == {
            "needsModel": False, "hasTrace": True, "options": {"style": "concise"},
        }
        trace = client.get(f"{session_path}/messages/{question['id']}/trace", headers=SIDECAR)
        assert trace.status_code == 200 and trace.json()["steps"][-1]["error"] == failure["detail"]
        fake.replies = [agent_replies("CD3D marks T cells [1].")]
        turn = ask_turn(client, session_id, payload, headers=SIDECAR)
        assert turn["assistantMessage"]["citations"]
        assert client.get(session_path, headers=SIDECAR).json()["messages"][0] == question


def test_provider_test_uses_unsaved_model_ids_without_changing_the_configuration(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from gunther import models_api
    from gunther.service_settings import CheckResult

    async def listed(url, key, name, *, key_optional=False):
        return CheckResult(True, "Connected."), ["supplied-model"]

    monkeypatch.setattr(models_api, "list_models", listed)
    with TestClient(create_app(settings_for(tmp_path))) as client:
        client.post(
            "/api/settings/providers",
            headers=SIDECAR,
            json={"kind": "compatible", "models": ["old-model"]},
        )
        result = client.post(
            "/api/settings/providers/compatible/test",
            headers=SIDECAR,
            json={"models": ["supplied-model"]},
        ).json()
        assert result["warning"] is None
        current = next(p for p in result["overview"]["providers"] if p["id"] == "compatible")
        assert [m["id"] for m in current["models"]] == ["old-model"]
        assert current["status"]["check"] is None
        changed = client.post(
            "/api/settings/providers/compatible/test",
            headers=SIDECAR,
            json={"models": ["another-model"]},
        ).json()
        assert changed["warning"] == "another-model is not in this account's model list."


def test_checking_a_draft_preserves_the_saved_check_and_probe_until_matching_save(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from gunther import models_api
    from gunther.service_settings import CheckResult
    async def listed(url, key, name, *, key_optional=False):
        return CheckResult(True, "Connected."), ["draft-id"]

    def probed(model, **kwargs):
        return {"ok": True, "modelId": model.model_id, "wireApi": "chat"}

    monkeypatch.setattr(models_api, "list_models", listed)
    monkeypatch.setattr(models_api, "probe_provider_tools", probed)
    with TestClient(create_app(settings_for(tmp_path))) as client:
        path = "/api/settings/providers/compatible"
        client.post(
            path.rsplit("/", 1)[0], headers=SIDECAR,
            json={"kind": "compatible", "models": ["old-model"]},
        ).raise_for_status()

        def check(snapshot):
            account = next(item for item in snapshot["providers"] if item["id"] == "compatible")
            return account["status"]["check"]

        def probe(model):
            return client.post(
                f"{path}/test", headers=SIDECAR, json={"models": [model], "probeTools": True},
            ).raise_for_status().json()

        saved = check(probe("old-model")["overview"])
        assert saved["warning"]
        assert saved["toolProbe"]["models"]["old-model"]["ok"]
        draft = probe("draft-id")
        assert check(draft["overview"]) == saved
        assert check(probe("unlisted")["overview"]) == saved
        assert check(overview(client)) == saved
        changed = client.put(
            path, headers=SIDECAR, json={"models": ["draft-id"]},
        ).raise_for_status().json()
        assert check(changed)["warning"] is None
        assert check(changed)["toolProbe"]["models"] == draft["models"]
