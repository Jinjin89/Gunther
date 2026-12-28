"""One model gateway for conventional completions and append-only agent steps.

DeepSeek, Kimi, GLM, Qwen, OpenAI and self-hosted servers (vLLM, Ollama, LM
Studio) all speak Chat Completions. ``complete`` and ``complete_json`` use that
interface for prose and checked output. ``step`` freezes one wire API per epoch,
preserving provider-native messages and tool calls for verbatim replay.

A conversation is kept in a neutral form (``Turn``) and rebuilt for whichever
model answers next, so switching models halfway through just works. A model's
own reasoning is sent back only to that same model, and only when it needs it.

Failures raise ``ModelError`` with a sentence a person can act on. Nothing here
invents an answer when a model fails.
"""

from __future__ import annotations

import base64
import hashlib
import json
import logging
import math
import re
import threading
import time
import uuid
from collections.abc import Callable, Iterator, Sequence
from contextlib import ExitStack
from contextvars import ContextVar
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal, TypeVar
from urllib.parse import urlsplit

import httpx
import openai
from openai import OpenAI
from pydantic import BaseModel, ValidationError

from gunther import trace, usage
from gunther.answer_runs import check_stop
from gunther.context import ContextLimits, Cost, input_budget, next_target, tokens
from gunther.model_profiles import (
    EFFORT_LABELS,
    PROMPT_CACHE_KEY_PROVIDERS,
    Effort,
    ModelCapabilities,
    ModelProfile,
    Params,
    ResolvedWireApi,
    WireApi,
    capabilities_for,
    messages_endpoint,
    messages_headers,
)

logger = logging.getLogger(__name__)

T = TypeVar("T", bound=BaseModel)
REQUEST_TIMEOUT_SECONDS = 300.0
# Keys a self-hosted server ignores; the SDK insists on one.
NO_KEY = "not-needed"
# Wait for the turn to send before holding a cache probe. Charge only after both
# waits, including on provider retries and JSON repair attempts.
REQUEST_ADMISSION: ContextVar[Callable[[], None] | None] = ContextVar(
    "gunther_request_admission", default=None
)
REQUEST_CHARGE: ContextVar[Callable[[], None] | None] = ContextVar(
    "gunther_request_charge", default=None
)


@dataclass(frozen=True)
class ModelInfo:
    """One model of one provider, ready to be asked."""

    provider_id: str
    provider_name: str
    provider_kind: str
    model_id: str
    label: str
    base_url: str
    api_key: str | None
    profile: ModelProfile
    api: WireApi = "auto"
    capabilities: ModelCapabilities | None = None

    @property
    def resolved_capabilities(self) -> ModelCapabilities:
        return self.capabilities or capabilities_for(
            self.provider_kind, self.model_id, self.base_url, self.api,
            dialect=self.profile.dialect.id,
        )

    @property
    def ref(self) -> str:
        return f"{self.provider_id}/{self.model_id}"

    @property
    def display(self) -> str:
        return f"{self.provider_name} · {self.label}"

    @property
    def method(self) -> str:
        """What a stored output says wrote it, e.g. ``DeepSeek:deepseek-flash``."""

        return f"{self.provider_name}:{self.model_id}"[:120]

    @property
    def vision(self) -> bool:
        return self.profile.vision


@dataclass(frozen=True)
class Image:
    media_type: str
    data: bytes

    @classmethod
    def from_path(cls, path: Path, media_type: str) -> Image:
        return cls(media_type, path.read_bytes())

    def url(self) -> str:
        return f"data:{self.media_type};base64,{base64.b64encode(self.data).decode()}"


@dataclass(frozen=True)
class ToolSpecWire:
    name: str
    description: str
    parameters: dict[str, Any]


@dataclass(frozen=True)
class StepCall:
    call_id: str
    name: str
    arguments_raw: str
    arguments: dict[str, Any]


@dataclass(frozen=True)
class WireItem:
    """One immutable append-only item in the durable wire transcript."""

    kind: Literal["user", "assistant", "tool_result"]
    content: str = ""
    images: tuple[Image, ...] = ()
    calls: tuple[StepCall, ...] = ()
    reasoning: str | None = None
    provider_items: tuple[dict[str, Any], ...] = ()
    call_id: str | None = None
    tool_name: str | None = None
    is_error: bool = False
    ephemeral_audit: bool = False


@dataclass(frozen=True)
class StepRequest:
    system: str
    items: tuple[WireItem, ...]
    tools: tuple[ToolSpecWire, ...] = ()
    effort: Effort | None = None
    max_tokens: int | None = None
    cache_key: str | None = None
    parallel_tool_calls: bool = True
    text_envelope: bool = False
    wire_api: ResolvedWireApi | None = None


@dataclass(frozen=True)
class StepEvent:
    kind: Literal["text", "commentary", "tool_call_delta"]
    text: str = ""
    phase: Literal["commentary", "final_answer", "unknown"] = "unknown"
    call_id: str | None = None
    tool_name: str | None = None


@dataclass(frozen=True)
class StepResult:
    item: WireItem
    text: str
    calls: tuple[StepCall, ...]
    reasoning: str | None = None
    finish_reason: str | None = None
    truncated: bool = False
    usage: dict[str, int | None] = field(default_factory=dict)
    model: ModelInfo | None = None
    effort_applied: Effort | None = None
    notes: tuple[str, ...] = ()
    wire_api: ResolvedWireApi = "chat"
    prefixed_items: tuple[WireItem, ...] = ()


@dataclass(frozen=True)
class Turn:
    """One message of a conversation, as Gunther keeps it."""

    role: Literal["user", "assistant"]
    content: str
    # Which model wrote an assistant turn, and its reasoning, kept apart.
    model_ref: str | None = None
    reasoning: str | None = None


@dataclass(frozen=True)
class Completion:
    text: str
    model: ModelInfo
    reasoning: str | None = None
    effort: Effort | None = None  # asked for
    effort_applied: Effort | None = None  # what the model was sent
    # Anything the answer should admit to: a level it could not do, images it could not see.
    notes: tuple[str, ...] = ()
    truncated: bool = False

    @property
    def effort_label(self) -> str | None:
        if self.effort_applied is None:
            return None
        return self.model.profile.dialect.name(self.effort_applied)


class ModelError(RuntimeError):
    """A model could not answer. The message says why, in plain words."""


class ContextLengthError(ModelError):
    """A rejected request that a caller may be able to render more compactly."""

    def __init__(
        self,
        message: str,
        *,
        model_ref: str,
        kind: Literal["window", "input", "field"] = "window",
        limit: int | None = None,
        unit: Literal["tokens", "chars", "bytes"] | None = None,
        param: str | None = None,
        requested_input: int | None = None,
        requested_output: int | None = None,
        emitted: bool = False,
        repair: bool = False,
    ) -> None:
        super().__init__(message)
        self.model_ref = model_ref
        self.kind = kind
        self.limit = limit
        self.unit = unit
        self.param = param
        self.requested_input = requested_input
        self.requested_output = requested_output
        self.emitted = emitted
        self.repair = repair


class StructuredOutputError(ModelError):
    """The model did not return valid JSON matching the requested schema."""


class TruncatedOutputError(ModelError):
    """The model ran out of output tokens before producing a usable answer."""


class AnalysisNeedsModel(ModelError):
    """The Analysis role has no configured model."""

    def __init__(self) -> None:
        super().__init__("Set up an Analysis model in Settings.")


ClientFactory = Callable[[ModelInfo], Any]


def _host(url: str) -> str:
    return urlsplit(url).netloc or url


def _prompt_cache_key(model: ModelInfo, key: str | None) -> str | None:
    if model.provider_kind not in PROMPT_CACHE_KEY_PROVIDERS or not key or not key.strip():
        return None
    # Keep short opaque IDs intact. Hash anything else to fit the wire limit
    # without merging long IDs that happen to share their leading characters.
    if re.fullmatch(r"[A-Za-z0-9_.:-]{1,64}", key):
        return key
    return hashlib.sha256(key.encode()).hexdigest()


def _openai_client(model: ModelInfo) -> OpenAI:
    return OpenAI(
        api_key=model.api_key or NO_KEY,
        base_url=model.base_url,
        timeout=REQUEST_TIMEOUT_SECONDS,
        max_retries=1,
    )


def _turns(messages: Sequence[Turn] | str) -> list[Turn]:
    return [Turn("user", messages)] if isinstance(messages, str) else list(messages)


def _with_schema(
    system: str, turns: list[Turn], schema: type[BaseModel] | None, schema_at: str,
) -> tuple[str, list[Turn]]:
    if schema is None:
        return system, turns
    instructions = (
        "Reply with one JSON object and nothing else. It must match this "
        f"JSON schema:\n{json.dumps(schema.model_json_schema(), ensure_ascii=False)}"
    )
    if schema_at == "end":
        if not turns or turns[-1].role != "user":
            turns.append(Turn("user", ""))
        turns[-1] = replace(turns[-1], content=turns[-1].content + "\n\n" + instructions)
    else:
        system += "\n\n" + instructions
    return system, turns


def _compact_repair_turns(turns: Sequence[Turn], feedback: str) -> list[Turn]:
    """Keep the original history and fold feedback into its final user prompt."""
    prompt = turns[-1]
    return [*turns[:-1], replace(prompt, content=prompt.content + "\n\n" + feedback)]


def _input_cost(payload: list[dict[str, Any]], reserve: int = 0) -> Cost:
    # Allow four tokens per message for role and delimiters, and a rough visual
    # allowance per image. Transport encoding has no bearing on image token cost.
    total = 4 * len(payload)
    images = 0
    for message in payload:
        content = message["content"]
        if isinstance(content, list):
            images += len(content) - 1
            content = content[0]["text"]
        total += tokens(content) + tokens(message.get("reasoning_content", ""))
    return Cost(total + 256 * images, reserve, uncertain=bool(images))


@dataclass
class _ContextHistory:
    """Keep provider counts separate from local estimates for this endpoint and model."""

    window: int | None = None
    input: int | None = None
    accepted_input: int = 0
    accepted_total: int = 0
    density: float = 1.0
    estimated_cap: int | None = None
    accepted_estimate: int = 0

    def limits(self) -> ContextLimits:
        cap = self.input
        if self.estimated_cap is not None:
            # Convert the numberless hint back to provider units for input_budget.
            hint = math.ceil(self.estimated_cap * self.density)
            cap = min(cap, hint) if cap is not None else hint
        return ContextLimits(window=self.window, input=cap, density=self.density)

    def _calibrate(self, estimate: int, reported: int | None, uncertain: bool) -> None:
        # Image token costs depend on the image. Their ratio is local to next_target.
        if not uncertain and reported is not None and reported > estimate > 0:
            self.density = max(self.density, reported / estimate)

    def accepted(
        self, estimate: int, counts: dict[str, int | None], *, uncertain: bool = False,
    ) -> None:
        self.accepted_estimate = max(self.accepted_estimate, estimate)
        reported = counts["input"]
        if self.estimated_cap is not None and estimate > self.estimated_cap:
            self.estimated_cap = None
        if reported is None:
            return
        self._calibrate(estimate, reported, uncertain)
        self.accepted_input = max(self.accepted_input, reported)
        self.accepted_total = max(self.accepted_total, reported + (counts["output"] or 0))
        if self.window is not None and self.accepted_total > self.window:
            self.window = None
        if self.input is not None and self.accepted_input > self.input:
            self.input = None

    def rejected(
        self, estimate: int, error: ContextLengthError, *, uncertain: bool = False,
    ) -> None:
        limit = error.limit
        if error.emitted or error.kind == "field" or error.unit != "tokens":
            return
        if limit is None:
            if estimate <= self.accepted_estimate:
                return
            fallback = max(self.accepted_estimate, estimate // 2)
            self.estimated_cap = min(self.estimated_cap or fallback, fallback)
        elif error.kind == "window" and limit >= self.accepted_total:
            self.window = min(self.window or limit, limit)
        elif error.kind == "input" and limit >= self.accepted_input:
            self.input = min(self.input or limit, limit)
        else:
            return  # A successful call already exceeded the stated limit.
        self._calibrate(estimate, error.requested_input, uncertain)


def _context_key(model: ModelInfo) -> tuple[str, str, str]:
    return model.provider_id, model.base_url, model.model_id


_Object = dict[str, Any]
_Emit = Callable[[StepEvent], None]
_Counts = dict[str, int | None]


def _compact(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":"))


def _plain(value: Any) -> Any:
    """Keep opaque SDK extensions, including fields unknown to this SDK version."""
    if hasattr(value, "model_dump"):
        return value.model_dump(mode="json", exclude_unset=True)
    if hasattr(value, "__dict__") and not isinstance(value, type):
        return {key: _plain(v) for key, v in vars(value).items() if not key.startswith("_")}
    if isinstance(value, dict):
        return {key: _plain(v) for key, v in value.items()}
    if isinstance(value, list | tuple):
        return [_plain(v) for v in value]
    return value


def _object(raw: str) -> _Object:
    """Only unambiguous finite JSON objects are eligible for dispatch."""
    def unique(pairs: list[tuple[str, Any]]) -> _Object:
        result = dict(pairs)
        if len(result) != len(pairs):
            raise ValueError("Repeated field")
        return result

    try:
        value = json.loads(raw, object_pairs_hook=unique)
        if isinstance(value, dict):
            # Reject non-finite numbers and unpaired surrogates before durable replay.
            _compact(value).encode("utf-8")
            return value
    except (ValueError, RecursionError, TypeError):
        pass
    raise StructuredOutputError("Expected a complete JSON object with distinct fields.")


def _call(call_id: Any, name: Any, raw: Any) -> StepCall:
    if not isinstance(call_id, str) or not call_id.strip():
        raise ModelError("A tool call is missing its identifier.")
    if not isinstance(name, str) or not re.fullmatch(r"[a-zA-Z0-9_-]+", name):
        raise ModelError("A tool call is missing a valid function name.")
    if not isinstance(raw, str):
        raise StructuredOutputError("The tool arguments must be a JSON string.")
    return StepCall(call_id, name, raw, _object(raw))


def _assistant(
    text: str, calls: Sequence[StepCall], finish: str, *,
    reasoning: str | None = None, provider_items: Sequence[_Object] = (),
) -> WireItem:
    if finish in ("length", "max_tokens", "max_output_tokens", "model_context_window_exceeded"):
        raise TruncatedOutputError("The model ran out of space. The step was discarded.")
    if not text.strip() and not calls:
        raise ModelError("The model returned an empty step.")
    if len({c.call_id for c in calls}) != len(calls):
        raise ModelError("The provider repeated a tool call identifier.")
    return WireItem(
        "assistant", content=text, calls=tuple(calls), reasoning=reasoning,
        provider_items=tuple(provider_items),
    )


def _call_id(item: WireItem) -> str:
    if not item.call_id:
        raise ModelError("A tool result has no matching call identifier.")
    return item.call_id


def _tool_definitions(
    tools: Sequence[ToolSpecWire], api: ResolvedWireApi,
) -> list[_Object]:
    # Preserve schema property order, including evidence before verdict in the audit tool.
    result: list[_Object] = []
    for tool in sorted(tools, key=lambda spec: spec.name):
        fields = {
            "name": tool.name, "description": tool.description,
            "input_schema" if api == "messages" else "parameters": tool.parameters,
        }
        if api == "messages":
            result.append(fields)
        elif api == "responses":
            result.append({"type": "function", **fields})
        else:
            result.append({"type": "function", "function": fields})
    return result


def _user_content(item: WireItem, api: ResolvedWireApi, encode_images: bool) -> list[_Object]:
    blocks: list[_Object] = []
    if item.content or not item.images:
        kind = "input_text" if api == "responses" else "text"
        blocks.append({"type": kind, "text": item.content})
    for image in item.images:
        if api == "messages":
            blocks.append({"type": "image", "source": {
                "type": "base64", "media_type": image.media_type,
                "data": base64.b64encode(image.data).decode() if encode_images else "",
            }})
        else:
            url = image.url() if encode_images else ""
            if api == "responses":
                blocks.append({"type": "input_image", "image_url": url})
            else:
                blocks.append({"type": "image_url", "image_url": {"url": url}})
    return blocks


def _responses_input(request: StepRequest, encode_images: bool) -> list[_Object]:
    items: list[_Object] = [{
        "role": "developer", "content": [{"type": "input_text", "text": request.system}],
    }]
    for item in request.items:
        if item.kind == "assistant":
            if item.provider_items:
                items.extend(item.provider_items)
                continue
            if item.content:
                items.append({"role": "assistant", "content": item.content})
            items.extend({
                "type": "function_call", "call_id": call.call_id, "name": call.name,
                "arguments": call.arguments_raw,
            } for call in item.calls)
        elif item.kind == "tool_result":
            output: Any = item.content
            if item.images:
                output = _user_content(item, "responses", encode_images)
            items.append({
                "type": "function_call_output", "call_id": _call_id(item), "output": output,
            })
        else:
            items.append({
                "role": "user", "content": _user_content(item, "responses", encode_images),
            })
    return items


def _anthropic_prefix(request: StepRequest, encode_images: bool) -> _Object:
    markers = {"type": "ephemeral"}
    system = [{"type": "text", "text": request.system, "cache_control": markers}]
    messages: list[_Object] = []
    result_count = 0
    for item in request.items:
        if item.kind == "assistant":
            # Signed thinking blocks are opaque, including their relative positions.
            blocks = list(item.provider_items)
            if not blocks:
                if item.content:
                    blocks.append({"type": "text", "text": item.content})
                blocks.extend({
                    "type": "tool_use", "id": c.call_id, "name": c.name, "input": c.arguments,
                } for c in item.calls)
            messages.append({"role": "assistant", "content": blocks})
            continue

        if not messages or messages[-1]["role"] != "user":
            messages.append({"role": "user", "content": []})
            result_count = 0
        content = messages[-1]["content"]
        if item.kind == "tool_result":
            block = {
                "type": "tool_result", "tool_use_id": _call_id(item), "is_error": item.is_error,
                "content": _user_content(item, "messages", encode_images)
                if item.images else item.content,
            }
            content.insert(result_count, block)
            result_count += 1
        else:
            content.extend(_user_content(item, "messages", encode_images))
    eligible: list[tuple[int, _Object]] = []
    position = 0
    for message in messages:
        for block in message["content"]:
            position += 1
            if message["role"] == "user":
                eligible.append((position, block))
    if eligible:
        # Anthropic searches back at most twenty blocks. Include the last
        # user boundary of the shared prefix when the new tail outgrows it.
        last, tail = eligible[-1]
        tail["cache_control"] = markers
        if last >= 20:
            earlier = next((block for i, block in reversed(eligible) if i <= last - 20), None)
            if earlier is not None:
                earlier["cache_control"] = markers
    return {"system": system, "messages": messages}


_ENVELOPE_POLICY = (
    'Return exactly one JSON object: {"calls":[{"name":"...","args":{...}}]} '
    'or {"answer":"..."}. Use only the declared functions and arguments. '
    'No prose, Markdown fences, extra keys or empty calls. Available functions: '
)


def _chat_input(
    request: StepRequest, caps: ModelCapabilities, encode_images: bool,
) -> list[_Object]:
    system = request.system
    if request.text_envelope:
        catalog = _tool_definitions(request.tools, "responses")
        system += "\n\n" + _ENVELOPE_POLICY + _compact(catalog)
    messages: list[_Object] = [{"role": "system", "content": system}]
    last_user = max((
        i for i, item in enumerate(request.items)
        if item.kind == "user" and not item.ephemeral_audit
    ), default=-1)
    attachments: list[_Object] = []
    for index, item in enumerate(request.items):
        if item.kind == "user":
            messages.append({
                "role": "user",
                "content": _user_content(item, "chat", encode_images)
                if item.images else item.content,
            })
        elif item.kind == "tool_result":
            if request.text_envelope:
                content = _compact({
                    "result": item.content, "call_id": _call_id(item),
                    "name": item.tool_name, "is_error": item.is_error,
                })
                messages.append({"role": "user", "content": content})
            else:
                messages.append({
                    "role": "tool", "tool_call_id": _call_id(item), "content": item.content,
                })
            if item.images:
                attachments.extend(_user_content(
                    replace(item, content=f"Images for tool call {_call_id(item)}:"),
                    "chat", encode_images,
                ))
            # Chat requires every parallel call to be paired before the next user message.
            if attachments and (
                index + 1 == len(request.items) or request.items[index + 1].kind != "tool_result"
            ):
                messages.append({"role": "user", "content": attachments})
                attachments = []
        else:
            prior: _Object = {"role": "assistant", "content": item.content or None}
            if request.text_envelope:
                if item.provider_items:
                    prior["content"] = item.provider_items[0]["content"]
                else:
                    prior["content"] = _compact(
                        {"calls": [{"name": c.name, "args": c.arguments} for c in item.calls]}
                        if item.calls else {"answer": item.content}
                    )
            elif item.calls:
                prior["tool_calls"] = [
                    {"id": c.call_id, "type": "function", "function": {
                        "name": c.name, "arguments": c.arguments_raw,
                    }} for c in item.calls
                ]
            if item.reasoning is not None and (
                caps.reasoning_replay == "full_history"
                or (caps.reasoning_replay == "turn_tools" and index > last_user and item.calls)
            ):
                prior["reasoning_content"] = item.reasoning
            messages.append(prior)
    return messages


def _step_payload(
    model: ModelInfo, request: StepRequest, *, encode_images: bool = True,
) -> tuple[ResolvedWireApi, _Object, Effort | None]:
    caps = model.resolved_capabilities
    api = request.wire_api or caps.wire_api
    if api not in ("chat", "responses", "messages"):
        raise ModelError("Choose a supported model API in Settings.")
    if request.text_envelope and api != "chat":
        raise ModelError("The text envelope requires a Chat Completions epoch.")
    if request.tools and not caps.native_tools and not request.text_envelope:
        raise ModelError("Start a text-envelope epoch for this model.")
    if any(item.images for item in request.items) and not model.vision:
        raise ModelError(f"{model.label} cannot read images.")
    if len({t.name for t in request.tools}) != len(request.tools):
        raise ModelError("Each tool needs a unique wire name.")
    profile = model.profile.dialect
    applied, params = profile.resolve(request.effort) if request.effort else (None, Params())
    limit = profile.effective_max_tokens(request.max_tokens)
    parallel = request.parallel_tool_calls and caps.parallel_tools
    body: _Object = {}
    if api == "messages":
        if request.tools:
            body["tools"] = _tool_definitions(request.tools, api)
        body.update(_anthropic_prefix(request, encode_images))
        body.update(model=model.model_id, stream=True)
        body["max_tokens"] = limit or profile.reserve_tokens(applied)
        body.update(params.body)
        if request.tools and not parallel:
            body["tool_choice"] = {"type": "auto", "disable_parallel_tool_use": True}
    elif api == "responses":
        body.update(
            model=model.model_id, stream=True, input=_responses_input(request, encode_images),
            store=False,
        )
        if request.tools:
            body.update(
                tools=_tool_definitions(request.tools, api),
                tool_choice="auto", parallel_tool_calls=parallel,
            )
        if params.reasoning_effort:
            body.update(
                reasoning={"effort": params.reasoning_effort},
                include=["reasoning.encrypted_content"],
            )
        if request.cache_key:
            body["prompt_cache_key"] = request.cache_key
        if limit:
            body["max_output_tokens"] = limit
    else:
        body.update(
            model=model.model_id, stream=True, messages=_chat_input(request, caps, encode_images),
        )
        body["stream_options"] = {"include_usage": True}
        if request.tools and not request.text_envelope:
            body.update(
                tools=_tool_definitions(request.tools, api),
                tool_choice="auto", parallel_tool_calls=parallel,
            )
        if key := _prompt_cache_key(model, request.cache_key):
            body["prompt_cache_key"] = key
        if params.reasoning_effort:
            body["reasoning_effort"] = params.reasoning_effort
        if params.body:
            body["extra_body"] = params.body
        if limit:
            body["max_tokens"] = limit
    return api, body, applied


def _envelope(raw: str, request: StepRequest, reasoning: str | None) -> WireItem:
    data = _object(raw)
    answer = data.get("answer")
    entries = data.get("calls")
    calls: list[StepCall] = []
    if data.keys() == {"answer"} and isinstance(answer, str) and answer.strip():
        text = answer
    elif data.keys() == {"calls"} and isinstance(entries, list) and entries:
        names = {tool.name for tool in request.tools}
        text = ""
        for entry in entries:
            if (
                not isinstance(entry, dict) or entry.keys() != {"name", "args"}
                or not isinstance(entry["name"], str) or entry["name"] not in names
                or not isinstance(entry["args"], dict)
            ):
                raise StructuredOutputError("A tool does not match the declared call envelope.")
            calls.append(_call(uuid.uuid4().hex, entry["name"], _compact(entry["args"])))
    else:
        raise StructuredOutputError("Expected exactly one nonempty answer or tool batch.")
    return _assistant(
        text, calls, "stop", reasoning=reasoning,
        provider_items=({"role": "assistant", "content": raw},),
    )


def _stream_events(stream: Any) -> Iterator[_Object]:
    try:
        for chunk in stream:
            check_stop()
            event = _plain(chunk)
            if not isinstance(event, dict):
                raise ModelError("The model sent a malformed stream event.")
            yield event
    finally:
        if close := getattr(stream, "close", None):
            close()


def _index(value: Any) -> int:
    if not isinstance(value, int) or isinstance(value, bool) or value < 0:
        raise ModelError("A streamed item has no valid index.")
    return value


def _bind(target: _Object, key: str, value: Any) -> None:
    if value is None:
        return
    if not isinstance(value, str) or target.get(key) not in (None, value):
        raise ModelError("The model changed the identity of a streamed item.")
    target[key] = value


def _step_chat(
    client: Any, body: _Object, request: StepRequest, emit: _Emit, counts: _Counts,
) -> tuple[WireItem, str]:
    text: list[str] = []
    thoughts: list[str] = []
    batch: dict[int, _Object] = {}
    finish = None
    for chunk in _stream_events(client.chat.completions.create(**body)):
        if chunk.get("usage"):
            counts.update(_usage(chunk["usage"]))
        choices = chunk.get("choices") or []
        if not choices:
            continue  # Final usage chunk.
        if len(choices) != 1 or finish is not None:
            raise ModelError("Expected exactly one streamed model reply.")
        choice = choices[0]
        delta = choice.get("delta") or {}
        if piece := delta.get("content"):
            text.append(piece)
            if not request.text_envelope:
                emit(StepEvent("text", piece))
        if (thought := delta.get("reasoning_content")) is not None:
            if not isinstance(thought, str):
                raise ModelError("Invalid streamed reasoning fragment.")
            thoughts.append(thought)
        for fragment in delta.get("tool_calls") or []:
            if request.text_envelope:
                raise StructuredOutputError("Expected the text envelope only.")
            index = _index(fragment.get("index"))
            call = batch.setdefault(index, {"parts": []})
            function = fragment.get("function") or {}
            _bind(call, "id", fragment.get("id"))
            _bind(call, "name", function.get("name"))
            part = function.get("arguments")
            if part is not None:
                if not isinstance(part, str):
                    raise ModelError("Invalid tool argument fragment.")
                call["parts"].append(part)
            emit(StepEvent(
                "tool_call_delta", part or "", call_id=call.get("id"), tool_name=call.get("name"),
            ))
        finish = choice.get("finish_reason")
    if finish == "length":
        raise TruncatedOutputError("The model ran out of space. The step was discarded.")
    if finish not in ("stop", "tool_calls") or (finish == "tool_calls" and not batch):
        raise ModelError("The model did not finish the Chat response cleanly.")
    content = "".join(text)
    reasoning = "".join(thoughts) if thoughts else None
    if request.text_envelope:
        assistant = _envelope(content, request, reasoning)
        if assistant.content:
            emit(StepEvent("text", assistant.content, phase="final_answer"))
        return assistant, finish
    if sorted(batch) != list(range(len(batch))):
        raise ModelError("The model skipped a streamed call index.")
    calls = [
        _call(call.get("id"), call.get("name"), "".join(call["parts"]))
        for _, call in sorted(batch.items())
    ]
    return _assistant(content, calls, finish, reasoning=reasoning), finish


def _step_responses(
    client: Any, body: _Object, emit: _Emit, counts: _Counts,
) -> tuple[WireItem, str]:
    items: dict[int, _Object] = {}
    pieces: dict[int, list[str]] = {}
    finished = False

    def remember(index: int, item: _Object) -> None:
        previous = items.get(index, {})
        for key in ("id", "type", "call_id", "name", "phase"):
            _bind(previous, key, item.get(key))
        items[index] = {**previous, **item}

    for event in _stream_events(client.responses.create(**body)):
        kind = event.get("type")
        if finished:
            raise ModelError("Unexpected event after response.completed.")
        if kind in ("response.completed", "response.failed", "response.incomplete", "error"):
            response = event.get("response") or {}
            counts.update(_usage(response.get("usage")))
            if kind == "response.incomplete" or response.get("status") == "incomplete":
                raise TruncatedOutputError("The model returned an incomplete response.")
            if (
                kind != "response.completed" or response.get("status") not in (None, "completed")
                or response.get("error") or response.get("incomplete_details")
            ):
                raise ModelError("The provider could not complete the response.")
            if response.get("output") is not None:
                for index, item in enumerate(response["output"]):
                    remember(index, item)
                if len(items) != len(response["output"]):
                    raise ModelError("The final response omitted a streamed item.")
            finished = True
        elif kind in ("response.output_item.added", "response.output_item.done"):
            remember(_index(event.get("output_index")), event["item"])
        elif kind in ("response.output_text.delta", "response.function_call_arguments.delta"):
            index = _index(event.get("output_index"))
            current = items.setdefault(index, {})
            _bind(current, "id", event.get("item_id"))
            _bind(current, "phase", event.get("phase"))
            part = event["delta"]
            pieces.setdefault(index, []).append(part)
            if kind == "response.function_call_arguments.delta":
                _bind(current, "type", "function_call")
                emit(StepEvent(
                    "tool_call_delta", part, call_id=current.get("call_id"),
                    tool_name=current.get("name"),
                ))
            else:
                _bind(current, "type", "message")
                phase = current.get("phase")
                if phase == "commentary":
                    emit(StepEvent("commentary", part, phase="commentary"))
                else:
                    label = "final_answer" if phase == "final_answer" else "unknown"
                    emit(StepEvent("text", part, phase=label))
    if not finished:
        raise ModelError("The Responses stream ended before response.completed.")
    if sorted(items) != list(range(len(items))):
        raise ModelError("The provider skipped a Responses output item.")
    calls: list[StepCall] = []
    text: list[str] = []
    replay: list[_Object] = []
    for index, item in sorted(items.items()):
        kind = item["type"]
        fragment = "".join(pieces.get(index, ()))
        if item.get("status") in ("incomplete", "in_progress", "failed"):
            raise ModelError("The provider left an output item unfinished.")
        if kind == "function_call":
            if not item.get("arguments") and fragment:
                item = {**item, "arguments": fragment}
            calls.append(_call(item.get("call_id"), item.get("name"), item.get("arguments")))
        elif kind == "message":
            if not item.get("content") and fragment:
                item = {**item, "content": [{"type": "output_text", "text": fragment}]}
            if item.get("phase") != "commentary":
                text.extend(
                    part["text"] for part in item["content"] if part.get("type") == "output_text"
                )
        replay.append(item)
    return _assistant("".join(text), calls, "completed", provider_items=replay), "completed"


def _sse(response: httpx.Response) -> Iterator[_Object]:
    """Respect SSE frame boundaries, including comments and multiline data."""
    data: list[str] = []
    for line in response.iter_lines():
        check_stop()
        if line.startswith("data:"):
            data.append(line[5:].removeprefix(" "))
        elif not line and data:
            yield _object("\n".join(data))
            data.clear()
    if data:
        yield _object("\n".join(data))


def _step_messages(
    client: httpx.Client, model: ModelInfo, body: _Object, emit: _Emit, counts: _Counts,
) -> tuple[WireItem, str]:
    blocks: list[_Object] = []
    arguments: dict[int, list[str]] = {}
    reported: _Object = {}
    reason = None
    started = stopped = False
    current: _Object | None = None
    with client.stream(
        "POST", messages_endpoint(model.base_url, "messages"),
        headers=messages_headers(model.api_key), json=body,
    ) as response:
        if response.is_error:
            response.read()
            try:
                detail = response.json().get("error")
            except (ValueError, AttributeError):
                detail = None
            raise openai.APIStatusError(
                f"Messages request failed ({response.status_code})", response=response, body=detail,
            )
        for event in _sse(response):
            kind = event.get("type")
            if kind == "ping":
                continue
            if kind == "error" or stopped:
                raise ModelError("The provider interrupted the Messages stream.")
            if kind == "message_start" and not started:
                started = True
                reported.update(event["message"].get("usage") or {})
            elif not started:
                raise ModelError("Expected the beginning of a Messages response.")
            elif kind == "content_block_start":
                if current is not None or _index(event["index"]) != len(blocks) or reason:
                    raise ModelError("Unexpected content block in the Messages stream.")
                current = event["content_block"]
                blocks.append(current)
                if current["type"] == "text" and current.get("text"):
                    emit(StepEvent("text", current["text"]))
            elif kind in ("content_block_delta", "content_block_stop"):
                index = _index(event["index"])
                if current is None or index != len(blocks) - 1:
                    raise ModelError("The provider sent an unmatched block fragment.")
                if kind == "content_block_stop":
                    current = None
                    continue
                delta = event["delta"]
                variant = delta["type"]
                if variant == "input_json_delta" and current["type"] == "tool_use":
                    raw = delta["partial_json"]
                    arguments.setdefault(index, []).append(raw)
                    emit(StepEvent(
                        "tool_call_delta", raw, call_id=current["id"], tool_name=current["name"],
                    ))
                elif variant in ("thinking_delta", "signature_delta", "text_delta"):
                    key = variant.removesuffix("_delta")
                    current[key] = current.get(key, "") + delta[key]
                    if key == "text":
                        emit(StepEvent("text", delta[key]))
                elif variant == "citations_delta":
                    current.setdefault("citations", []).append(delta["citation"])
                else:
                    raise ModelError("The provider sent an unsupported block fragment.")
            elif kind == "message_delta":
                reason = event["delta"].get("stop_reason") or reason
                reported.update(event.get("usage") or {})
            elif kind == "message_stop":
                stopped = True
            else:
                raise ModelError("The provider sent an unexpected Messages event.")
            if reported:
                counts.update(_usage(reported))
    if not stopped or current is not None:
        raise ModelError("The Messages stream ended before a clean message_stop.")
    if reason in ("max_tokens", "model_context_window_exceeded"):
        raise TruncatedOutputError("The response was cut short. The step was discarded.")
    if reason not in ("tool_use", "end_turn", "stop_sequence"):
        raise ModelError("The provider did not complete the message.")
    calls: list[StepCall] = []
    text: list[str] = []
    for index, block in enumerate(blocks):
        if block["type"] == "tool_use":
            raw = "".join(arguments.get(index, ())) or _compact(block.get("input"))
            call = _call(block.get("id"), block.get("name"), raw)
            block["input"] = call.arguments
            calls.append(call)
        elif block["type"] == "text":
            text.append(block["text"])
    if (reason == "tool_use") != bool(calls):
        raise ModelError("The stop reason does not match the returned tool batch.")
    return _assistant("".join(text), calls, reason, provider_items=blocks), reason


class ModelGateway:
    def __init__(
        self,
        models: Sequence[ModelInfo],
        roles: dict[str, tuple[str, Effort]] | None = None,
        *,
        client_factory: ClientFactory = _openai_client,
        recorder: Callable[[dict[str, Any]], None] | None = None,
    ) -> None:
        self._models = {model.ref: model for model in models}
        self._roles = roles or {}
        self._client_factory = client_factory
        self._recorder = recorder
        self._without_usage: set[str] = set()
        self._without_json_mode: set[str] = set()
        self._without_cache_key: set[str] = set()
        self._verified_cache_key: set[str] = set()
        self._cache_key_probes: dict[str, threading.Event] = {}
        self._clients: dict[tuple[str, str | None], Any] = {}
        self._contexts: dict[tuple[str, str, str], _ContextHistory] = {}
        self._lock = threading.Lock()

    # Which model --------------------------------------------------------------

    @property
    def models(self) -> list[ModelInfo]:
        return list(self._models.values())

    def get(self, ref: str | None) -> ModelInfo | None:
        return self._models.get(ref or "")

    def for_role(self, role: str) -> tuple[ModelInfo, Effort] | None:
        """The model and effort a job uses, or None when it has none ready."""

        choice = self._roles.get(role)
        if choice is None:
            return None
        model = self.get(choice[0])
        return (model, choice[1]) if model else None

    def _client(self, model: ModelInfo) -> Any:
        key = (model.base_url, model.api_key)
        with self._lock:
            if key not in self._clients:
                self._clients[key] = self._client_factory(model)
            return self._clients[key]

    def _probe_cache_key(self, ref: str, stack: ExitStack) -> None:
        """Only the first keyed request for this model needs to test support."""
        while True:
            with self._lock:
                if ref in self._verified_cache_key or ref in self._without_cache_key:
                    return
                probe = self._cache_key_probes.get(ref)
                if probe is None:
                    self._cache_key_probes[ref] = threading.Event()
                    # Cancellation, budget denial and unrelated errors leave support unknown.
                    stack.callback(self._finish_cache_probe, ref)
                    return
            probe.wait(0.05)
            check_stop()

    def _finish_cache_probe(self, ref: str, accepted: bool | None = None) -> None:
        with self._lock:
            if accepted is False:
                self._without_cache_key.add(ref)
                self._verified_cache_key.discard(ref)
            elif accepted and ref not in self._without_cache_key:
                self._verified_cache_key.add(ref)
            if probe := self._cache_key_probes.pop(ref, None):
                probe.set()

    def context_limits(self, model: ModelInfo) -> ContextLimits:
        with self._lock:
            history = self._contexts.get(_context_key(model))
            return history.limits() if history else ContextLimits()

    def context_window(self, model: ModelInfo) -> int | None:
        return self.context_limits(model).effective_window

    def measure(
        self,
        model: ModelInfo,
        *,
        system: str,
        messages: Sequence[Turn] | str,
        schema: type[BaseModel] | None = None,
        schema_at: Literal["system", "end"] = "system",
        images: Sequence[Image] = (),
        effort: Effort | None = None,
        max_tokens: int | None = None,
    ) -> Cost:
        """Size the same messages as a send without encoding image data or doing I/O."""
        system, turns = _with_schema(system, _turns(messages), schema, schema_at)
        payload = self._messages(model, system, turns, images, encode_images=False)
        reserve = model.profile.dialect.reserve_tokens(
            effort, max_tokens, window=self.context_limits(model).window,
        )
        return _input_cost(payload, reserve)

    # Asking -------------------------------------------------------------------

    def _record_attempt(
        self, model: ModelInfo, counts: _Counts, at: datetime, started: float, status: str,
        call: _Object | None,
    ) -> None:
        entry = {
            "id": uuid.uuid4().hex,
            "at": at,
            "provider_id": model.provider_id,
            "model_id": model.model_id,
            **usage.current(),
            **counts,
            "status": status,
            "ms": round((time.perf_counter() - started) * 1000),
        }
        if call is not None:
            kept = {**entry, "at": at.replace(tzinfo=UTC).isoformat()}
            trace.update(
                call,
                usage=kept,
                usageAttempts=[*call.get("usageAttempts", []), kept],
            )
        if self._recorder is not None:
            try:
                self._recorder(entry)
            except Exception:
                logger.warning("Could not record model usage", exc_info=True)

    def _encode_step(
        self, model: ModelInfo, request: StepRequest, *, encode_images: bool = True,
    ) -> tuple[ResolvedWireApi, _Object, Effort | None]:
        api, body, applied = _step_payload(model, request, encode_images=encode_images)
        with self._lock:
            if model.ref in self._without_cache_key:
                body.pop("prompt_cache_key", None)
            if model.ref in self._without_usage:
                body.pop("stream_options", None)
        return api, body, applied

    def _drop_refused_option(
        self, ref: str, body: _Object, error: openai.APIStatusError,
    ) -> bool:
        """Each retry must drop a sent hint. A bare 400 drops both if present."""
        option = _refused_option(error)
        cache = "prompt_cache_key" in body and option in ("cache_key", "unspecified")
        usage = "stream_options" in body and option in ("usage", "unspecified")
        if cache:
            self._finish_cache_probe(ref, accepted=False)
        if usage:
            with self._lock:
                self._without_usage.add(ref)
        return cache or usage

    def measure_step(self, model: ModelInfo, request: StepRequest) -> Cost:
        """Use the send encoder, counting visual blocks instead of base64 transport bytes."""
        api, body, applied = self._encode_step(model, request, encode_images=False)
        visual = sum(len(item.images) for item in request.items)
        reserve = model.profile.dialect.reserve_tokens(
            applied, request.max_tokens, window=self.context_limits(model).window,
        )
        if api == "messages":
            reserve = body["max_tokens"]
        return Cost(tokens(_compact(body)) + 256 * visual, reserve, uncertain=bool(visual))

    def step(
        self, model: ModelInfo, request: StepRequest, *, on_event: _Emit | None = None,
    ) -> StepResult:
        """Return a validated, appendable step. Only the caller may execute its calls."""
        try:
            return self._step_once(model, request, on_event)
        except StructuredOutputError:
            if not request.text_envelope:
                raise
        # Invalid envelopes are never published, replayed, or used for dispatch.
        correction = WireItem(
            "user", "Correct the format. Return only the requested JSON object with "
            "exactly one of calls or answer. Use the declared names and object arguments.",
        )
        repaired = replace(request, items=(*request.items, correction))
        result = self._step_once(model, repaired, on_event)
        return replace(result, prefixed_items=(correction,))

    def _step_once(
        self, model: ModelInfo, request: StepRequest, on_event: _Emit | None,
    ) -> StepResult:
        emitted = False

        def emit(event: StepEvent) -> None:
            nonlocal emitted
            check_stop()
            emitted = True
            if on_event is not None:
                on_event(event)

        while True:
            check_stop()
            cost = self.measure_step(model, request)
            api, body, applied = self._encode_step(model, request)
            notes: list[str] = []
            if any(item.images for item in request.items) and not model.profile.vision:
                notes.append(f"{model.label} cannot see images; it read their text instead.")
            if request.effort and applied and applied != request.effort:
                notes.append(
                    f"{model.label} has no {EFFORT_LABELS[request.effort]} setting; "
                    f"used {model.profile.dialect.name(applied)}."
                )
            if admit := REQUEST_ADMISSION.get():
                admit()
            check_stop()
            with ExitStack() as stack:
                if api == "messages" and self._client_factory is _openai_client:
                    client = stack.enter_context(httpx.Client(timeout=REQUEST_TIMEOUT_SECONDS))
                else:
                    client = self._client(model)
                    if isinstance(client, OpenAI):
                        client = client.with_options(max_retries=0)
                check_stop()
                if charge := REQUEST_CHARGE.get():
                    charge()
                call = stack.enter_context(trace.step(
                    "model", model.display, model=model.ref, effort=applied, wireApi=api,
                    tools=[t.name for t in request.tools], inputEstimate=cost.input,
                ))
                counts = _usage(None)
                at = datetime.now(UTC).replace(tzinfo=None)
                started = time.perf_counter()
                status = "error"
                try:
                    if api == "responses":
                        assistant, finish = _step_responses(client, body, emit, counts)
                    elif api == "messages":
                        assistant, finish = _step_messages(client, model, body, emit, counts)
                    else:
                        assistant, finish = _step_chat(client, body, request, emit, counts)
                    check_stop()
                    with self._lock:
                        history = self._contexts.setdefault(_context_key(model), _ContextHistory())
                        history.accepted(cost.input, counts, uncertain=cost.uncertain)
                    status = "ok" if any(v is not None for v in counts.values()) else "unreported"
                    trace.update(call, finish=finish, toolCalls=len(assistant.calls))
                    return StepResult(
                        assistant, assistant.content, assistant.calls,
                        reasoning=assistant.reasoning, finish_reason=finish, usage=counts,
                        model=model, effort_applied=applied, notes=tuple(notes), wire_api=api,
                    )
                except openai.APIError as error:
                    overflow = _classify_context_error(error, model_ref=model.ref, emitted=emitted)
                    if overflow is not None:
                        with self._lock:
                            history = self._contexts.setdefault(
                                _context_key(model), _ContextHistory(),
                            )
                            history.rejected(cost.input, overflow, uncertain=cost.uncertain)
                        raise overflow from error
                    if (
                        not emitted and api in ("chat", "responses")
                        and isinstance(error, openai.APIStatusError)
                        and error.status_code in (400, 422)
                        and self._drop_refused_option(model.ref, body, error)
                    ):
                        continue
                    raise ModelError(_explain(model, error)) from error
                except httpx.HTTPError as error:
                    raise ModelError(f"The connection to {model.provider_name} broke.") from error
                except (KeyError, TypeError, ValueError, AttributeError, IndexError) as error:
                    raise ModelError("The provider sent a malformed stream.") from error
                finally:
                    self._record_attempt(model, counts, at, started, status, call)

    def complete(
        self,
        model: ModelInfo,
        *,
        system: str,
        messages: Sequence[Turn] | str,
        images: Sequence[Image] = (),
        effort: Effort | None = None,
        json_mode: bool = False,
        max_tokens: int | None = None,
        on_text: Callable[[str], None] | None = None,
        preserve_markdown: bool = False,
        cache_key: str | None = None,
    ) -> Completion:
        """Ask once. ``on_text`` hears the answer's text as it is written."""

        turns = _turns(messages)
        cache_key = _prompt_cache_key(model, cache_key)
        with ExitStack() as trace_steps, ExitStack() as probe:
            return self._complete(
                model, system, turns, images, effort, json_mode, max_tokens, on_text,
                trace_steps if trace.current() is not None else None,
                probe=probe, preserve_markdown=preserve_markdown, cache_key=cache_key,
            )

    def _complete(
        self,
        model: ModelInfo,
        system: str,
        turns: list[Turn],
        images: Sequence[Image],
        effort: Effort | None,
        json_mode: bool,
        max_tokens: int | None,
        on_text: Callable[[str], None] | None,
        trace_steps: ExitStack | None = None,
        *,
        probe: ExitStack,
        preserve_markdown: bool = False,
        cache_key: str | None = None,
    ) -> Completion:
        call: dict[str, Any] | None = None
        image_count = len(images)
        notes: list[str] = []
        if images and not model.vision:
            notes.append(f"{model.label} cannot see images; it read their text instead.")
        applied, params = model.profile.dialect.resolve(effort) if effort else (None, Params())
        if effort and applied and applied != effort:
            notes.append(
                f"{model.label} has no {EFFORT_LABELS[effort]} setting; "
                f"used {model.profile.dialect.name(applied)}."
            )
        payload = self._messages(model, system, turns, images)
        cost = _input_cost(payload)
        max_tokens = model.profile.dialect.effective_max_tokens(max_tokens)
        emitted = False

        def deliver(piece: str) -> None:
            nonlocal emitted
            if on_text is not None:
                emitted = True
                try:
                    on_text(piece)
                except ContextLengthError as error:
                    error.emitted = True
                    raise

        send_effort = params
        broke = emptied = False
        send_usage, send_json, send_cache_key = True, json_mode, cache_key
        while True:
            # A failed attempt must release its probe before waiting for earlier batches.
            probe.close()
            check_stop()
            if (admit := REQUEST_ADMISSION.get()) is not None:
                admit()
            if send_cache_key:
                self._probe_cache_key(model.ref, probe)
                check_stop()
            with self._lock:
                send_usage = send_usage and model.ref not in self._without_usage
                send_json = send_json and model.ref not in self._without_json_mode
                if model.ref in self._without_cache_key:
                    send_cache_key = None
            # Creating the client may block too. Finish setup before charging the send.
            client = self._client(model)
            charge = REQUEST_CHARGE.get()
            if isinstance(client, OpenAI) and (admit is not None or charge is not None):
                client = client.with_options(max_retries=0)
            check_stop()
            if charge is not None:
                charge()
            if trace_steps is not None and call is None:
                call = trace_steps.enter_context(trace.step(
                    "model",
                    model.display,
                    model=model.ref,
                    effort=effort,
                    json=json_mode,
                    system=system,
                    messages=[{"role": turn.role, "content": turn.content} for turn in turns],
                    images=image_count,
                ))
            try:
                counts = _usage(None)
                at = datetime.now(UTC).replace(tzinfo=None)
                started = time.perf_counter()
                status = "error"
                try:
                    text, reasoning, finish, _ = self._stream(
                        client,
                        model,
                        payload,
                        send_effort,
                        send_json,
                        max_tokens,
                        deliver if on_text is not None else None,
                        include_usage=send_usage,
                        cache_key=send_cache_key,
                        counts=counts,
                    )
                    if text.strip():
                        status = (
                            "ok" if any(v is not None for v in counts.values()) else "unreported"
                        )
                        if not send_usage:
                            with self._lock:
                                self._without_usage.add(model.ref)
                    if call is not None:
                        trace.update(call, finish=finish)
                finally:
                    self._record_attempt(model, counts, at, started, status, call)
                if not text.strip() and finish != "length" and not emptied and not emitted:
                    # An empty answer that did not run out of room is asked for once more.
                    emptied = True
                    logger.info("%s returned an empty answer, asking again", model.ref)
                    continue
                break
            except openai.APIError as error:
                overflow = _classify_context_error(error, model_ref=model.ref, emitted=emitted)
                if overflow is not None:
                    if not overflow.emitted:
                        with self._lock:
                            key = _context_key(model)
                            history = self._contexts.setdefault(key, _ContextHistory())
                            history.rejected(cost.input, overflow, uncertain=cost.uncertain)
                    raise overflow from error
                if emitted or not isinstance(
                    error, openai.BadRequestError | openai.UnprocessableEntityError
                ):
                    raise ModelError(_explain(model, error)) from error
                refused = _refused_option(error)
                # On a bare 400, sacrifice cache routing before reasoning quality.
                # An anonymous rejection never establishes a JSON or cache limitation.
                generic = refused == "unspecified"
                if (refused == "cache_key" or generic) and send_cache_key:
                    send_cache_key = None
                    if not generic:
                        self._finish_cache_probe(model.ref, accepted=False)
                elif (refused == "effort" or generic) and (
                    send_effort.body or send_effort.reasoning_effort
                ):
                    logger.info("%s refused the effort setting: %s", model.ref, error)
                    send_effort, applied = Params(), None
                    notes.append(f"{model.label} refused the effort setting; used its default.")
                elif (refused == "json_mode" or generic) and send_json:
                    send_json = False
                    if not generic:
                        with self._lock:
                            self._without_json_mode.add(model.ref)
                elif (refused == "usage" or generic) and send_usage:
                    send_usage = False
                    if not generic:
                        with self._lock:
                            self._without_usage.add(model.ref)
                else:
                    raise ModelError(
                        f"{model.provider_name} refused the request: {_detail(error)}"
                    ) from error
            except httpx.HTTPError as error:
                # The connection broke while the answer streamed in. A request whose text no
                # one has seen yet is sent once more; otherwise it is a model error like others.
                if on_text is None and not broke:
                    broke = True
                    logger.info("%s: the connection broke, sending again: %s", model.ref, error)
                    continue
                what = str(error) or type(error).__name__
                raise ModelError(
                    f"The connection to {model.provider_name} broke: {what}"
                ) from error
        if not text.strip():
            if finish == "length":
                raise TruncatedOutputError(
                    f"{model.display} ran out of room while thinking. Try a lower effort."
                )
            raise ModelError(f"{model.display} returned an empty answer.")
        with self._lock:
            history = self._contexts.setdefault(_context_key(model), _ContextHistory())
            history.accepted(cost.input, counts, uncertain=cost.uncertain)
        completion = Completion(
            text=_strip_blank_lines(text) if preserve_markdown else text.strip(),
            model=model,
            reasoning=reasoning or None,
            effort=effort,
            effort_applied=applied,
            notes=tuple(notes),
            truncated=finish == "length",
        )
        if call is not None:
            trace.update(
                call,
                reply=completion.text,
                reasoning=completion.reasoning,
                effortApplied=completion.effort_applied,
                notes=list(completion.notes),
            )
        return completion

    def complete_json(
        self,
        model: ModelInfo,
        schema: type[T],
        *,
        system: str,
        prompt: str,
        images: Sequence[Image] = (),
        history: Sequence[Turn] = (),
        schema_at: Literal["system", "end"] = "system",
        effort: Effort | None = None,
        cache_key: str | None = None,
    ) -> tuple[T, Completion]:
        """Validate one answer and, if necessary, request one corrected answer."""

        system, turns = _with_schema(
            system, [*history, Turn("user", prompt)], schema, schema_at,
        )

        def ask(candidate: list[Turn]) -> Completion:
            return self.complete(
                model, system=system, messages=candidate, images=images, effort=effort,
                json_mode=True, cache_key=cache_key,
            )

        def size_and_budget(candidate: list[Turn]) -> tuple[int, int | None]:
            cost = self.measure(
                model, system=system, messages=candidate, images=images, effort=effort,
            )
            return cost.input, input_budget(self.context_limits(model), cost)

        def repair(invalid: Completion, error: ValidationError) -> Completion:
            full = [
                *turns,
                Turn("assistant", invalid.text, model.ref, invalid.reasoning),
                Turn(
                    "user",
                    "That was not valid JSON for the schema "
                    f"({error.error_count()} problems, first: {error.errors()[0]['msg']}). "
                    "Reply again with the JSON object only.",
                ),
            ]
            full_size, budget = size_and_budget(full)
            rejection = None
            if budget is None or full_size <= budget:
                try:
                    return ask(full)
                except ContextLengthError as overflow:
                    if overflow.emitted:
                        raise
                    rejection = overflow

            # A refused continuation may have taught us a tighter bound. Check
            # the smaller request before spending another admission.
            compact = _compact_repair_turns(
                turns, "Invalid JSON. Reply with just the required JSON object.",
            )
            size, budget = size_and_budget(compact)
            if size >= full_size or (budget is not None and size > budget):
                if rejection is not None:
                    raise rejection
                raise ContextLengthError(
                    f"{model.display} has too little room to correct the JSON reply.",
                    model_ref=model.ref, kind="input",
                )
            return ask(compact)

        completion = ask(turns)
        try:
            return schema.model_validate_json(_json_text(completion.text)), completion
        except ValidationError as error:
            try:
                completion = repair(completion, error)
            except ContextLengthError as overflow:
                overflow.repair = True
                raise
        try:
            return schema.model_validate_json(_json_text(completion.text)), completion
        except ValidationError as error:
            raise StructuredOutputError(
                f"{model.display} answered in a shape Gunther could not read."
            ) from error

    # Wire format --------------------------------------------------------------

    @staticmethod
    def _messages(
        model: ModelInfo, system: str, turns: list[Turn], images: Sequence[Image],
        *, encode_images: bool = True,
    ) -> list[dict[str, Any]]:
        keeps = model.profile.dialect.keeps_reasoning
        messages: list[dict[str, Any]] = [{"role": "system", "content": system}]
        for index, turn in enumerate(turns):
            message: dict[str, Any] = {"role": turn.role, "content": turn.content}
            if (
                turn.role == "assistant"
                and keeps
                and turn.reasoning
                and turn.model_ref == model.ref
            ):
                # Only the model that thought it gets its thinking back.
                message["reasoning_content"] = turn.reasoning
            if model.vision and images and index == len(turns) - 1 and turn.role == "user":
                message["content"] = [
                    {"type": "text", "text": turn.content},
                    *(
                        {
                            "type": "image_url",
                            "image_url": {"url": image.url() if encode_images else ""},
                        }
                        for image in images
                    ),
                ]
            messages.append(message)
        return messages

    def _stream(
        self,
        client: Any,
        model: ModelInfo,
        messages: list[dict[str, Any]],
        params: Params,
        json_mode: bool,
        max_tokens: int | None,
        on_text: Callable[[str], None] | None = None,
        *,
        include_usage: bool = True,
        cache_key: str | None = None,
        counts: dict[str, int | None] | None = None,
    ) -> tuple[str, str, str | None, dict[str, int | None]]:
        request: dict[str, Any] = {"model": model.model_id, "messages": messages, "stream": True}
        if include_usage:
            request["stream_options"] = {"include_usage": True}
        if cache_key:
            request["prompt_cache_key"] = cache_key
        if params.reasoning_effort:
            request["reasoning_effort"] = params.reasoning_effort
        if params.body:
            request["extra_body"] = params.body
        if json_mode:
            request["response_format"] = {"type": "json_object"}
        if max_tokens:
            request["max_tokens"] = max_tokens
        text: list[str] = []
        reasoning: list[str] = []
        finish: str | None = None
        counts = counts if counts is not None else _usage(None)
        check_stop()
        for chunk in client.chat.completions.create(**request):
            if cache_key:
                # The server accepted the parameter. Other callers can start while
                # this answer is still streaming, even before the first text callback.
                self._finish_cache_probe(model.ref, accepted=True)
                cache_key = None
            counted = getattr(chunk, "usage", None)
            if counted is not None:
                counts.update(
                    {key: value for key, value in _usage(counted).items() if value is not None}
                )
            if not chunk.choices:
                continue
            choice = chunk.choices[0]
            delta = choice.delta
            finish = choice.finish_reason or finish
            if delta is None:
                continue
            if delta.content:
                text.append(delta.content)
                if on_text:
                    on_text(delta.content)
            extra = getattr(delta, "model_extra", None) or {}
            thought = extra.get("reasoning_content") or extra.get("reasoning")
            if isinstance(thought, str):
                reasoning.append(thought)
        return "".join(text), "".join(reasoning), finish, counts


def _field_shrank(
    error: ContextLengthError, before: list[dict[str, Any]], after: list[dict[str, Any]],
) -> bool:
    """Compare the rejected field even if history removal moved its wire index."""
    param = error.param or ""
    if match := re.search(r"messages(?:\[|\.)(\d+)", param):
        index = int(match[1])
        if index >= len(before):
            return False
        original = before[index]
        if len(before) == len(after):
            after = [after[index]]
        elif index == len(before) - 1 and after[-1]["role"] == original["role"]:
            # The prompt is always the last turn, regardless of history length.
            after = [after[-1]]
        else:
            # A history turn has no stable wire index across projections.
            after = [message for message in after if message["role"] == original["role"]]
        before = [original]

    def largest(payload: list[dict[str, Any]]) -> int:
        key = "reasoning_content" if param.endswith("reasoning_content") else "content"
        values = (message.get(key, "") for message in payload)
        return max((len(s.encode() if error.unit == "bytes" else s) for s in values), default=0)

    return largest(after) < largest(before)


def run_fitted[R](
    gateway: Any,
    model: ModelInfo,
    *,
    build: Callable[[int | None], tuple[Any, str, Sequence[Turn] | str]],
    send: Callable[[Any, str, Sequence[Turn] | str], R],
    effort: Effort | None = None,
    max_tokens: int | None = None,
    schema: type[BaseModel] | None = None,
    schema_at: Literal["system", "end"] = "system",
    images: Sequence[Image] = (),
    soft_cap: int | None = None,
    stopping: Callable[[], bool] | None = None,
    can_retry: Callable[[], bool] | None = None,
    max_retries: int = 2,
) -> tuple[R, Any]:
    """Send the original rendering if possible and return the view that succeeded."""

    def prepare(target: int | None) -> tuple[Any, str, Sequence[Turn] | str, Cost]:
        view, system, messages = build(target)
        cost = gateway.measure(
            model, system=system, messages=messages, schema=schema, schema_at=schema_at,
            images=images, effort=effort, max_tokens=max_tokens,
        )
        return view, system, messages, cost

    def fields(system: str, messages: Sequence[Turn] | str) -> list[dict[str, Any]]:
        system, turns = _with_schema(system, _turns(messages), schema, schema_at)
        return ModelGateway._messages(model, system, turns, ())

    view, system, messages, cost = prepare(None)
    budget = input_budget(gateway.context_limits(model), cost, soft_cap=soft_cap)
    if budget is not None and cost.input > budget:
        view, system, messages, cost = prepare(budget)
    retries = 0
    while True:
        try:
            return send(view, system, messages), view
        except ContextLengthError as error:
            if (
                error.emitted or error.repair or retries >= max_retries
                or (stopping and stopping()) or (can_retry and not can_retry())
            ):
                raise
            target = next_target(
                cost.input, limits=gateway.context_limits(model), cost=cost,
                error_limit=error.limit if error.unit == "tokens" else None,
                error_kind=error.kind, requested_input=error.requested_input,
            )
            if target is None:
                raise
            next_view, next_system, next_messages, next_cost = prepare(target)
            if error.kind == "field":
                if not _field_shrank(
                    error, fields(system, messages), fields(next_system, next_messages),
                ):
                    raise
            elif next_cost.input >= cost.input:
                raise
            view, system, messages, cost = next_view, next_system, next_messages, next_cost
            retries += 1


def _usage(counted: Any) -> dict[str, int | None]:
    """Provider-reported counts only; cached and reasoning are subsets, not extras."""

    def field(value: Any, key: str) -> Any:
        return value.get(key) if isinstance(value, dict) else getattr(value, key, None)

    def count(*values: Any) -> int | None:
        return next((v for v in values if type(v) is int and v >= 0), None)

    prompt = field(counted, "prompt_tokens")
    chat_details = field(counted, "prompt_tokens_details")
    input_details = field(counted, "input_tokens_details")
    cache_hit = field(counted, "prompt_cache_hit_tokens")
    cache_read = count(field(counted, "cache_read_input_tokens"))
    cache_creation = count(field(counted, "cache_creation_input_tokens"))
    total_input = count(prompt, field(counted, "input_tokens"))
    # Anthropic reports uncached input separately. Proxies can also return
    # these cache counters alongside an already inclusive Chat or Responses total.
    if (
        total_input is not None and prompt is None and cache_hit is None
        and chat_details is None and input_details is None
        and (cache_read is not None or cache_creation is not None)
    ):
        total_input += (cache_read or 0) + (cache_creation or 0)

    return {
        "input": total_input,
        "cached": count(
            cache_hit,
            field(chat_details, "cached_tokens"),
            field(input_details, "cached_tokens"),
            cache_read,
            field(counted, "cached_tokens"),
        ),
        "output": count(field(counted, "completion_tokens"), field(counted, "output_tokens")),
        "reasoning": count(
            field(field(counted, "completion_tokens_details"), "reasoning_tokens"),
            field(field(counted, "output_tokens_details"), "reasoning_tokens"),
        ),
    }


_CODE_FENCE = re.compile(
    r"^[ \t]*```(?P<language>[a-zA-Z]*)[ \t]*\r?\n"
    r"(?P<body>.*?)(?:\r?\n)?^[ \t]*```[ \t]*(?=\r?$)",
    re.MULTILINE | re.DOTALL,
)


def _strip_blank_lines(text: str) -> str:
    lines = text.splitlines(keepends=True)
    start, end = 0, len(lines)
    while start < end and not lines[start].strip():
        start += 1
    while end > start and not lines[end - 1].strip():
        end -= 1
    return "".join(lines[start:end]).rstrip("\r\n")


def unfence(text: str) -> str:
    """Unwrap a reply enclosed in a code fence."""
    text = text.strip()
    fenced = _CODE_FENCE.fullmatch(text)
    return fenced.group("body") if fenced else text


def _json_text(text: str) -> str:
    """The JSON object inside a reply that may wrap it in a code fence or a sentence."""

    for fenced in _CODE_FENCE.finditer(text):
        if fenced.group("language").lower() in ("", "json"):
            text = fenced.group("body")
            break
    start, end = text.find("{"), text.rfind("}")
    return text[start : end + 1] if start != -1 and end > start else text


def _error_fields(error: openai.APIError) -> dict[str, Any]:
    body = error.body if isinstance(error.body, dict) else {}
    return {**body, **body["error"]} if isinstance(body.get("error"), dict) else body


_CONTEXT_CODES = {"context_length_exceeded", "string_above_max_length", "token_limit_exceeded"}
_OTHER_CODES = {
    "invalid_api_key", "model_not_found", "invalid_model", "content_filter",
    "rate_limit_exceeded", "insufficient_quota",
}
# Only capture a count attached to a provider's named quantity. In particular,
# a requested total and the two terms in its breakdown are never maxima.
_NUMBER = r"([+-]?[0-9]+(?:[.,][0-9]+)*)(?!\w)"
_VALUE = rf"\s*(?:is|of|:|=)?\s*\(?\s*{_NUMBER}"
_MAX = r"max(?:imum)?(?: allowed)?"


def _reported(
    fields: dict[str, Any], keys: tuple[str, ...], text: str, *patterns: str,
) -> int | None:
    """None for absent, zero for unusable or conflicting counts, otherwise a maximum/count."""
    values = [fields[key] for key in keys if key in fields]
    for pattern in patterns:
        values.extend(re.findall(pattern, text))
    result = None
    for value in values:
        if isinstance(value, str) and re.fullmatch(r"[0-9]+(?:,[0-9]{3})*", value):
            try:
                value = int(value.replace(",", ""))
            except ValueError:  # beyond Python's integer conversion limit
                return 0
        if type(value) is not int or value <= 0 or result not in (None, value):
            return 0
        result = value
    return result


def _classify_context_error(
    error: openai.APIError, *, model_ref: str, emitted: bool = False,
) -> ContextLengthError | None:
    """Parse the provider's diagnostic before any display clipping or option retry."""
    if isinstance(error, openai.APIStatusError):
        if error.status_code not in (400, 422):
            return None
    elif type(error) is not openai.APIError or not error.body:
        return None

    fields = _error_fields(error)
    code = str(fields.get("code") or error.code or fields.get("type") or "").lower()
    if code in _OTHER_CODES:
        return None
    param = str(fields.get("param") or error.param or "").strip().lower()
    detail = fields.get("detail")
    if isinstance(detail, list):
        # Validation diagnostics may echo the entire submitted input. Only parse
        # the message and constraint metadata of one unambiguous failing field.
        if len(detail) != 1 or not isinstance(detail[0], dict):
            return None
        issue = detail[0]
        loc = issue.get("loc")
        if isinstance(loc, (tuple, list)):
            param = "".join(
                f"[{part}]" if isinstance(part, int) else f".{part}" for part in loc
            ).removeprefix(".body").lstrip(".").lower()
        code = str(issue.get("code") or issue.get("type") or code).lower()
        if isinstance(issue.get("ctx"), dict):
            fields = {**fields, **issue["ctx"]}
        raw = issue.get("msg") or issue.get("message") or ""
    else:
        raw = fields.get("message") or detail
        if not isinstance(raw, str):
            raw = fields.get("error") if isinstance(fields.get("error"), str) else error.message
        if isinstance(error.body, str):
            raw = error.body
    text = " ".join(str(raw).lower().split())
    if code in _OTHER_CODES or re.search(r"\brate limit\b", text):
        return None
    # A schema or option diagnostic can quote an arbitrary field description.
    # Trust the validation location before interpreting any quoted numbers.
    param = param.removeprefix("body.")
    is_output = param in {"max_tokens", "max_completion_tokens", "max_output_tokens"}
    if param and not is_output and not re.match(r"^(?:messages?|input|prompt)\b", param):
        return None
    if re.search(
        r"\b(?:schema|json_schema|response_format|(?:json|parameter|field) validation|"
        r"(?:invalid|unsupported) (?:parameter|argument))\b", text,
    ):
        return None
    if not param and (location := re.search(r"\bmessages(?:\[\d+\]|\.\d+)\.\w+", text)):
        param = location[0]
    message = f"{model_ref} refused the request: {str(raw).strip()[:240] or code}"
    is_message = bool(param) and not is_output
    field_code = code in {"string_above_max_length", "string_too_long"}
    units = f"{fields.get('unit', '')} {text}".lower()
    byte_limit = "max_bytes" in fields or re.search(r"\bbytes?\b", units)
    char_limit = "max_chars" in fields or re.search(r"\bchar(?:acter)?s?\b", units)
    if field_code or byte_limit or char_limit:
        if (param and not is_message) or not (
            field_code or is_message or re.search(r"\b(?:messages?|input|prompt)\b", text)
        ):
            return None
        limit = _reported(
            fields, ("max_length", "limit_value", "max_bytes", "max_chars"), text,
            rf"\b(?:{_MAX}(?: length)?|at most|no more than|up to|limit){_VALUE}",
        )
        if not field_code and limit is None and not re.search(r"\b(?:too long|exceeds?)\b", text):
            return None
        return ContextLengthError(
            message, model_ref=model_ref, kind="field", param=param or None, limit=limit or None,
            unit="bytes" if byte_limit else "chars", emitted=emitted,
        )

    window = _reported(
        fields, ("max_context_tokens", "max_context_length", "context_length",
                 "context_window", "context_window_tokens"), text,
        rf"\b(?:{_MAX} context (?:length|window|tokens?)|context window|context limit){_VALUE}",
        rf"\btokens?\s*>\s*{_NUMBER} (?:tokens? )?maximum\b",
    )
    input_cap = _reported(
        fields, ("max_input_tokens", "max_prompt_tokens", "max_input_length",
                 "max_prompt_length", "input_token_limit"), text,
        rf"\b(?:{_MAX} (?:input|prompt) (?:tokens?|length)|(?:input|prompt) token limit){_VALUE}",
    )
    generic = _reported(fields, (), text, rf"\bmaximum allowed{_VALUE} tokens?\b")
    requested_input = _reported(
        fields, ("requested_input", "requested_input_tokens", "input_tokens", "prompt_tokens"),
        text, rf"\bmessages? resulted in {_NUMBER} tokens?\b",
        rf"\b{_NUMBER} (?:tokens? )?(?:in (?:the )?)?(?:messages|prompt)\b",
        rf"\b(?:input|prompt) (?:length|tokens?){_VALUE}\)? (?:tokens? )?exceeds?\b",
        rf"\bprompt (?:is )?too long:\s*{_NUMBER} tokens?\s*>",
    )
    requested_output = _reported(
        fields, ("requested_output", "requested_output_tokens", "completion_tokens",
                 "output_tokens"), text,
        rf"\b{_NUMBER} (?:tokens? )?(?:in (?:the )?)?completion\b",
    )
    total = _reported(
        fields, ("requested_tokens", "total_tokens"), text, rf"\brequested {_NUMBER}(?: tokens?)?",
    )
    # Some servers blame max_tokens even for combined overruns. Require evidence
    # of the input contribution before treating an output error as recoverable.
    output_option = is_output or re.search(
        r"\b(?:max_(?:completion_|output_)?tokens|(?:completion|output) (?:length|tokens?))\b",
        text,
    )
    if output_option:
        if not requested_input or not window:
            return None
        output = requested_output or 0
        if output >= window or (total or requested_input + output) <= window:
            return None
    overrun = re.search(r"\b(?:exceed(?:s|ed)?|too (?:long|large)|overflow)\b", text)
    combined = window is not None or (
        overrun and re.search(r"\bcontext (?:length|window|limit)\b", text)
    )
    input_only = input_cap is not None or (
        overrun and re.search(r"\b(?:input|prompt) (?:token limit|length)\b", text)
    )
    input_evidence = is_message or requested_input or re.search(
        r"\b(?:input|prompt|messages)\b", text,
    )
    if code == "token_limit_exceeded" and not combined and not input_only:
        if not input_evidence:
            return None
        input_only = True
    if not (
        code in _CONTEXT_CODES or combined or input_only
        or (generic is not None and (input_evidence or re.search(r"\bcontext\b", text)))
        or re.search(r"\b(?:prompt|input) (?:is )?too long\b", text)
    ):
        return None

    kind = "input" if input_only and not combined else "window"
    limit = input_cap if kind == "input" else window
    conflict = (
        0 in (window, input_cap, generic, requested_input, requested_output, total)
        or (generic is not None and limit is not None and generic != limit)
        or (window is not None and input_cap is not None)
    )
    limit = limit or generic
    if requested_input and requested_output:
        combined_count = requested_input + requested_output
        conflict |= total is not None and total != combined_count
        total = combined_count
    compared = requested_input if kind == "input" else total or requested_input
    if limit and compared and compared <= limit:
        conflict = True
    if output_option and conflict:
        return None
    # Keep a clear rejection recoverable even if its numbers cannot be trusted.
    # Only genuine numberless token refusals may seed an estimated ceiling.
    return ContextLengthError(
        message, model_ref=model_ref, kind=kind, param=param or None, emitted=emitted,
        unit=None if conflict else "tokens", limit=None if conflict else limit,
        requested_input=requested_input or None, requested_output=requested_output or None,
    )


def _detail(error: openai.APIStatusError) -> str:
    fields = _error_fields(error)
    detail = fields.get("detail")
    message = fields.get("message") or (detail if isinstance(detail, str) else None)
    message = message or error.message or ""
    return str(message).strip()[:240] or f"status {error.status_code}"


def _refused_option(error: openai.APIStatusError) -> str | None:
    """A provider parameter refusal, distinct from a bad prompt or unavailable model."""
    fields = _error_fields(error)
    code = str(fields.get("code") or error.code or "").lower()
    param = str(fields.get("param") or error.param or "").strip().lower()
    detail = _detail(error).lower()
    if code in _OTHER_CODES:
        return None
    # An explicit field takes precedence over other option names in the explanation.
    # Some compatible endpoints use a validation location instead of an error object.
    issues = fields.get("detail")
    if not param and isinstance(issues, list):
        if len(issues) != 1 or not isinstance(issues[0], dict):
            return None
        location = issues[0].get("loc")
        if not isinstance(location, (list, tuple)) or not location:
            return None
        param = str(location[-1]).lower()
    if not param and (
        code in _CONTEXT_CODES or "context length" in detail or "token limit" in detail
    ):
        return None
    names = set(re.findall(r"\w+", param or detail))
    if names & {"stream_options", "include_usage"}:
        return "usage"
    if names & {"prompt_cache_key", "cache_key"}:
        return "cache_key"
    if names & {"response_format", "json_object", "json_schema", "structured"}:
        return "json_mode"
    if names & {
        "reasoning_effort", "effort", "thinking", "enable_thinking", "thinking_budget",
        "budget_tokens",
    }:
        return "effort"
    if error.status_code == 400 and not param and not code and detail.rstrip(".") in {
        "invalid request", "bad request",
    }:
        return "unspecified"
    return None


def _explain(model: ModelInfo, error: openai.APIError) -> str:
    name = model.provider_name
    if isinstance(error, openai.AuthenticationError | openai.PermissionDeniedError):
        return f"{name} did not accept the API key."
    if isinstance(error, openai.NotFoundError):
        return f"{name} has no model called {model.model_id}, or the base URL is wrong."
    if isinstance(error, openai.RateLimitError):
        return f"{name} is busy or out of credit ({_detail(error)}). Try again shortly."
    if isinstance(error, openai.APITimeoutError):
        return f"{name} did not answer in time."
    if isinstance(error, openai.APIConnectionError):
        return f"Could not reach {_host(model.base_url)}."
    if isinstance(error, openai.APIStatusError):
        return f"{name} had a problem ({error.status_code}): {_detail(error)}"
    return f"{name} could not answer: {type(error).__name__}"
