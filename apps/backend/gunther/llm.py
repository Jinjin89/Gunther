"""One way to talk to every language model: OpenAI-style Chat Completions.

DeepSeek, Kimi, GLM, Qwen, OpenAI and self-hosted servers (vLLM, Ollama, LM
Studio) all speak Chat Completions, so every feature asks its model through
here: ``complete`` for prose, ``complete_json`` for structured output checked
against a schema. The model's profile (see model_profiles) turns the requested
effort into that provider's own parameters.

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
from collections.abc import Callable, Sequence
from contextlib import ExitStack
from contextvars import ContextVar
from dataclasses import dataclass, replace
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
    ModelProfile,
    Params,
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
        "reasoning": count(field(field(counted, "completion_tokens_details"), "reasoning_tokens")),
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
