"""Provider requests and transcripts for audio sent as a complete WAV or a short window."""

from __future__ import annotations

import asyncio
import base64
import io
import json
import unicodedata
import wave
from collections.abc import AsyncIterator, Sequence
from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import dataclass, field
from itertools import pairwise
from typing import Any

import httpx
from httpx import AsyncClient

from gunther import vad
from gunther.qwen_stream import (
    BYTES_PER_MS,
    CONTEXT_TURN_CHARS,
    LIVE_RATE,
    join_sentences_text,
    split_sentences,
)
from gunther.speech_registry import (
    PRESETS,
    Choice,
    SpeechCapabilities,
    resolve_capabilities,
)


class ListenError(Exception):
    """A transcription problem that can be shown to the user."""


ASR_CONNECTION_PROBLEM = "Could not connect to speech transcription. Check your proxy and address."
# InvalidURL (including a malformed proxy port) is outside HTTPX's HTTPError hierarchy.
ASR_HTTP_ERRORS = (httpx.HTTPError, httpx.InvalidURL, ValueError, ImportError)


class AsrHttpConfigurationError(httpx.TransportError, ListenError):
    """The ASR HTTP client cannot use its configured transport."""


class AsrHttpTransport(httpx.AsyncBaseTransport):
    """Own HTTPX's direct and proxy connection pools for one app lifespan."""

    def __init__(self) -> None:
        self._routing: httpx.AsyncClient | None = None

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        if self._routing is None:
            # Construction has no await, so requests on this lifespan's loop share it.
            try:
                self._routing = httpx.AsyncClient()
            except ASR_HTTP_ERRORS:
                raise AsrHttpConfigurationError(ASR_CONNECTION_PROBLEM, request=request) from None
        # Use the default proxy and NO_PROXY routing without sending through a shared client.
        # Only the take's client may process response cookies or attach credentials.
        transport = self._routing._transport_for_url(request.url)
        return await transport.handle_async_request(request)

    async def aclose(self) -> None:
        if self._routing is not None:
            await self._routing.aclose()


class _BorrowedTransport(httpx.AsyncBaseTransport):
    """Let a request client close without closing the lifespan's connection pool."""

    def __init__(self, transport: httpx.AsyncBaseTransport) -> None:
        self._transport = transport

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        return await self._transport.handle_async_request(request)


@asynccontextmanager
async def asr_http_client(
    timeout: float | httpx.Timeout, transport: httpx.AsyncBaseTransport | None = None
) -> AsyncIterator[AsyncClient]:
    """Protect construction and entry too, since HTTPX parses proxies before the first request."""

    async with AsyncExitStack() as stack:
        try:
            client = (
                httpx.AsyncClient(timeout=timeout)
                if transport is None
                else AsyncClient(timeout=timeout, transport=_BorrowedTransport(transport))
            )
            opened = await stack.enter_async_context(client)
        except ASR_HTTP_ERRORS:
            raise AsrHttpConfigurationError(ASR_CONNECTION_PROBLEM) from None
        yield opened


def _normalize_terms(vocabulary: Sequence[str]) -> list[str]:
    seen: set[str] = set()
    cleaned: list[str] = []
    for raw in vocabulary:
        if not isinstance(raw, str):
            continue
        term = unicodedata.normalize("NFC", raw).strip()
        if not term or term in seen:
            continue
        seen.add(term)
        cleaned.append(term)
    return cleaned


def build_asr_hints(
    vocabulary: Sequence[str] = (), title: str = ""
) -> tuple[str, list[str]]:
    """Build bounded provider hints solely from user-owned vocabulary and optional title.

    Never accepts or forwards machine-generated prior transcript text.
    Returns ``(openai_prompt, qwen_context_turns)``.
    """

    terms = _normalize_terms(vocabulary)
    clean_title = unicodedata.normalize("NFC", title).strip() if isinstance(title, str) else ""

    qwen_title = clean_title[:CONTEXT_TURN_CHARS]
    max_term_turns = 4 if qwen_title else 5
    qwen_turns: list[str] = []
    current = ""
    for term in terms:
        if len(term) > CONTEXT_TURN_CHARS:
            continue
        candidate = f"{current}, {term}" if current else term
        if len(candidate) <= CONTEXT_TURN_CHARS:
            current = candidate
        else:
            qwen_turns.append(current)
            if len(qwen_turns) >= max_term_turns:
                current = ""
                break
            current = term
    if current and len(qwen_turns) < max_term_turns:
        qwen_turns.append(current)
    if qwen_title:
        qwen_turns.append(qwen_title)

    prompt_parts: list[str] = []
    used = 0
    term_prompt = ""
    for term in terms:
        candidate = f"{term_prompt}, {term}" if term_prompt else term
        if len(candidate) <= RELISTEN_PROMPT_CHARS:
            term_prompt = candidate
        else:
            break
    if term_prompt:
        prompt_parts.append(term_prompt)
        used = len(term_prompt)
    prompt_title = clean_title[:200]
    if prompt_title:
        extra = (1 if prompt_parts else 0) + len(prompt_title)
        if used + extra <= RELISTEN_PROMPT_CHARS:
            prompt_parts.append(prompt_title)
    return "\n".join(prompt_parts), qwen_turns


def deepseek_root(base_url: str) -> str:
    return base_url.rstrip("/").removesuffix("/v1")


def deepseek_asr_endpoint(base_url: str) -> str:
    return f"{deepseek_root(base_url)}/v1/tools/asr"


def sensevoice_root(url: str) -> str:
    normalized = url.rstrip("/")
    return normalized[:-3] if normalized.endswith("/v1") else normalized


async def sensevoice_health(
    url: str, timeout: float = 1.2, *, transport: httpx.AsyncBaseTransport | None = None
) -> dict[str, object] | None:
    try:
        async with asr_http_client(timeout, transport) as client:
            response = await client.get(f"{sensevoice_root(url)}/health")
            response.raise_for_status()
            payload = response.json()
            return payload if isinstance(payload, dict) and payload.get("ok") is True else None
    except AsrHttpConfigurationError:
        raise
    except (*ASR_HTTP_ERRORS, TypeError):
        return None


def pcm16_wav(pcm: bytes, sample_rate: int = 24_000) -> bytes:
    aligned = pcm[: len(pcm) - (len(pcm) % 2)]
    output = io.BytesIO()
    with wave.open(output, "wb") as destination:
        destination.setnchannels(1)
        destination.setsampwidth(2)
        destination.setframerate(sample_rate)
        destination.writeframes(aligned)
    return output.getvalue()


def qwen_root(base_url: str) -> str:
    """Qwen's address without a path: the saved one may still end in /compatible-mode/v1."""

    root = base_url.rstrip("/")
    return root.removesuffix("/compatible-mode/v1").removesuffix("/api/v1")


def qwen_endpoint(base_url: str) -> str:
    return f"{qwen_root(base_url)}/api/v1/services/aigc/multimodal-generation/generation"


def qwen_request(
    model: str, wav: bytes, sample_rate: int = 24_000, context: list[str] | None = None
) -> dict[str, object]:
    """Qwen-Audio takes the audio as a data URI inside a message.

    ``context`` (user vocabulary terms and optional title) goes first, one user message
    each, at most 400 characters.
    """

    encoded = base64.b64encode(wav).decode("ascii")
    hints = [
        {"role": "user", "content": [{"type": "input_text", "text": text[:400]}]}
        for text in (context or [])
        if text.strip()
    ]
    return {
        "model": model,
        "input": {
            "messages": [
                *hints,
                {
                    "role": "user",
                    "content": [
                        {
                            "type": "input_audio",
                            "input_audio": {
                                "data": f"data:audio/wav;base64,{encoded}",
                                "format": "wav",
                            },
                        }
                    ],
                },
            ]
        },
        "parameters": {"format": "wav", "sample_rate": str(sample_rate)},
    }


def _qwen_output(payload: object) -> dict[str, Any]:
    """Qwen-Audio 3 wraps the transcript in output, and 4 returns it directly."""

    if not isinstance(payload, dict):
        return {}
    output = payload.get("output")
    return output if isinstance(output, dict) else payload


def _qwen_sentences(output: dict[str, Any]) -> list[Any] | None:
    """Keep the full array for validation. A missing field permits the message envelope."""

    field = "sentence" if "sentence" in output else "sentences"
    if field not in output:
        return None
    raw = output[field]
    return raw if isinstance(raw, list) else [raw]


def _parse_qwen_text(payload: object) -> str:
    """Prefer canonical text, including silence, over sentence and message alternatives."""

    output = _qwen_output(payload)
    if "text" in output:
        raw_text = output["text"]
        if isinstance(raw_text, str):
            return raw_text.strip()
        raise ListenError("The transcription server returned an unexpected response.")
    sentences = _qwen_sentences(output)
    if sentences is not None:
        if not sentences or any(
            not isinstance(item, dict) or not isinstance(item.get("text"), str)
            for item in sentences
        ):
            raise ListenError("The transcription server returned an unexpected response.")
        return join_sentences_text([item["text"] for item in sentences])
    choices = output.get("choices")
    if isinstance(choices, list) and choices and isinstance(choices[0], dict):
        message = choices[0].get("message")
        if isinstance(message, dict) and isinstance(message.get("content"), str):
            return message["content"].strip()
    raise ListenError("The transcription server returned an unexpected response.")


def qwen_text(payload: object) -> str:
    """Text from either Qwen-Audio response envelope, or empty for a malformed reply."""

    try:
        return _parse_qwen_text(payload)
    except ListenError:
        return ""


def _json_object(response: httpx.Response) -> dict[str, Any] | None:
    try:
        payload = response.json()
    except ValueError:
        return None
    return payload if isinstance(payload, dict) else None


def _qwen_model_guidance() -> str:
    """Suggest one recogniser per transport from the current provider defaults."""

    models = PRESETS["qwen"].models
    caps = [resolve_capabilities("qwen", model) for model in models]
    upload = next(item.upload_id for item in caps if item.supports_upload)
    live = next(item.live_id for item in caps if item.supports_live)
    return f"Use {upload} for uploads or {live} for live transcription."


def qwen_allows_empty_400_silence(model: str) -> bool:
    """Legacy Qwen-Audio 3.0 answers silence with HTTP 400 and an empty JSON object."""

    return resolve_capabilities("qwen", model).allows_empty_400_silence


def qwen_heard_nothing(response: httpx.Response, *, allow_empty_object: bool = False) -> bool:
    """Qwen refuses audio with no speech in it (a pause, only noise) instead of returning ''.

    Qwen-Audio 3.1 returns JSON code/message ``ASR_RESPONSE_HAVE_NO_WORDS``; legacy
    Qwen-Audio 3.0 answers silence with a 400 whose body is an empty JSON object.
    """

    if response.status_code != 400:
        return False
    payload = _json_object(response)
    if payload is None:
        return False
    if payload == {}:
        return allow_empty_object
    return (
        payload.get("code") == "ASR_RESPONSE_HAVE_NO_WORDS"
        or payload.get("message") == "ASR_RESPONSE_HAVE_NO_WORDS"
    )


def _qwen_upload_request(
    base_url: str,
    api_key: str,
    model: str,
    wav: bytes,
    sample_rate: int = 24_000,
    context: list[str] | None = None,
) -> dict[str, Any]:
    return {
        "url": qwen_endpoint(base_url),
        "headers": {"Authorization": f"Bearer {api_key}"},
        "json": qwen_request(model, wav, sample_rate, context),
    }


async def try_qwen_model(
    client: httpx.AsyncClient, base_url: str, api_key: str, model: str
) -> str | None:
    """Send half a second of silence to a model's upload id; what is wrong, or None if healthy.

    Qwen's model list leaves out the Qwen-Audio recognisers, so asking the model is the
    only reliable check.
    """

    caps = resolve_capabilities("qwen", model)
    if not caps.upload_id:
        return f"{model}: use the live connection to test this model."
    model = caps.upload_id
    try:
        response = await client.post(
            **_qwen_upload_request(base_url, api_key, model, pcm16_wav(b"\x00\x00" * 12_000))
        )
    except ASR_HTTP_ERRORS:
        return f"{model}: Qwen did not answer. Try again."
    status = response.status_code
    if 200 <= status < 300:
        payload = _json_object(response)
        if payload is None:
            return f"{model}: Qwen returned an unexpected response (HTTP {status})."
        try:
            _parse_qwen_text(payload)
        except ListenError:
            return f"{model}: Qwen returned an unexpected response format."
        return None
    if qwen_heard_nothing(response, allow_empty_object=qwen_allows_empty_400_silence(model)):
        return None
    if 300 <= status < 400:
        return f"{model}: Qwen redirected the request (HTTP {status}). Check the server URL."
    if status in (401, 403):
        return "Qwen did not accept this API key."
    payload = _json_object(response)
    code = str(payload.get("code") or "") if payload else ""
    if status == 404 or code in {"ModelNotFound", "MODEL_NOT_FOUND"}:
        return f"{model}: Qwen has no model with this id."
    if status == 429:
        return f"{model}: Qwen rate-limited or ran out of quota (HTTP 429). Try again later."
    if 500 <= status < 600:
        return f"{model}: Qwen is temporarily unavailable (HTTP {status}). Try again."
    if status == 400:
        return (
            f"Qwen rejected the test (HTTP 400). If {model} takes an older kind of request, "
            f"switch models. {_qwen_model_guidance()}"
        )
    return f"{model}: Qwen rejected the test request (HTTP {status})."


def _multipart_request(
    url: str, api_key: str | None, wav: bytes, form: dict[str, str] | None = None
) -> dict[str, Any]:
    request: dict[str, Any] = {
        "url": url,
        "headers": {"Authorization": f"Bearer {api_key}"} if api_key else {},
        "files": {"file": ("segment.wav", wav, "audio/wav")},
    }
    if form:
        request["data"] = form
    return request


def _multipart_endpoint(base_url: str) -> str:
    return f"{base_url.rstrip('/')}/audio/transcriptions"


async def _probe_asr(
    client: httpx.AsyncClient, url: str, api_key: str, label: str, model: str | None = None
) -> str | None:
    """Probe the upload route with half a second of silence, accepting an empty transcript."""

    wav = pcm16_wav(bytes(500 * BYTES_PER_MS), LIVE_RATE)
    form = {"model": model, "response_format": "json"} if model else None
    try:
        response = await client.post(**_multipart_request(url, api_key, wav, form))
    except ASR_HTTP_ERRORS:
        return f"{label} could not be reached. Check the server address."
    status = response.status_code
    if status == 200:
        payload = _json_object(response)
        if payload and isinstance(payload.get("text"), str):
            return None
        return f"{label} returned an unexpected transcription response."
    if status in (401, 403):
        return f"{label} did not accept this API key (HTTP {status})."
    if status == 402:
        return f"{label} has insufficient balance (HTTP 402)."
    if status == 429:
        return f"{label} rate-limited the request (HTTP 429). Try again later."
    if 500 <= status < 600:
        return f"{label} is temporarily unavailable (HTTP {status}). Try again."
    return f"{label} rejected the transcription request (HTTP {status})."


async def try_deepseek_asr(client: httpx.AsyncClient, base_url: str, api_key: str) -> str | None:
    return await _probe_asr(client, deepseek_asr_endpoint(base_url), api_key, "DeepSeek ASR")


async def try_multipart_asr(
    client: httpx.AsyncClient, base_url: str, api_key: str, model: str
) -> str | None:
    return await _probe_asr(client, _multipart_endpoint(base_url), api_key, model, model)


@dataclass(frozen=True)
class UploadedTranscript:
    text: str
    words: list[dict[str, Any]] = field(default_factory=list)


def _upload_capabilities(choice: Choice) -> SpeechCapabilities:
    caps = choice.caps
    if not caps.supports_upload:
        raise ListenError(choice.live_only_message)
    return caps


async def transcribe_upload(
    client: httpx.AsyncClient,
    choice: Choice,
    pcm: bytes,
    *,
    prompt: str,
    context: list[str],
    vocabulary: Sequence[str] = (),
    title: str = "",
    retry_connection: bool = False,
) -> UploadedTranscript:
    """Submit a 16 kHz window and decode the provider's text and any word times."""

    caps = _upload_capabilities(choice)
    if len(pcm) > caps.max_clip_ms * BYTES_PER_MS:
        seconds = caps.max_clip_ms / 1000
        raise ListenError(f"{choice.label} accepts clips up to {seconds:g} seconds.")
    wav = pcm16_wav(pcm, LIVE_RATE)
    if len(wav) > caps.max_upload_bytes:
        raise ListenError(
            f"{choice.label} accepts uploads up to {caps.max_upload_bytes:,} bytes."
        )
    if caps.wire_format == "dashscope":
        request = _qwen_upload_request(
            choice.base_url,
            choice.api_key or "",
            caps.upload_id,
            wav,
            LIVE_RATE,
            context if caps.hint_mode == "context" else [],
        )
    elif caps.wire_format == "deepseek_asr":
        request = _multipart_request(deepseek_asr_endpoint(choice.base_url), choice.api_key, wav)
    else:
        if caps.wire_format == "sensevoice":
            endpoint = f"{sensevoice_root(choice.base_url)}/v1/audio/transcriptions"
            key = None
            form = {"model": "sensevoice", "response_format": "json"}
        else:
            endpoint = _multipart_endpoint(choice.base_url)
            key = choice.api_key
            form = {"model": caps.upload_id, "response_format": "json"}
            if caps.accepts_language and choice.language:
                form["language"] = choice.language
            if caps.hint_mode == "prompt" and prompt:
                form["prompt"] = prompt
            elif caps.hint_mode == "hotwords":
                # GLM accepts up to 100 hotwords, independent of the user-supplied title.
                words = _normalize_terms(vocabulary)[:100]
                if words:
                    form["hotwords"] = json.dumps(words, ensure_ascii=False)
                if title.strip():
                    form["prompt"] = title.strip()[:RELISTEN_PROMPT_CHARS]
        request = _multipart_request(endpoint, key, wav, form)

    try:
        response = await client.post(**request)
    except (httpx.ConnectError, httpx.RemoteProtocolError):
        # A window check can retry a lost connection once. Timeouts fail on the first try.
        if not retry_connection:
            raise
        response = await client.post(**request)

    if caps.wire_format == "dashscope" and qwen_heard_nothing(
        response, allow_empty_object=caps.allows_empty_400_silence
    ):
        return UploadedTranscript("")
    response.raise_for_status()
    payload = _json_object(response)
    if caps.wire_format == "dashscope":
        return UploadedTranscript(_parse_qwen_text(payload), _qwen_words(payload))
    raw_text = payload.get("text") if isinstance(payload, dict) else None
    if not isinstance(raw_text, str):
        raise ListenError("The transcription server returned an unexpected response.")
    return UploadedTranscript(raw_text.strip())


async def transcribe_segment(
    client: httpx.AsyncClient,
    choice: Choice,
    pcm: bytes,
    *,
    title: str = "",
    vocabulary: Sequence[str] = (),
    recent: str = "",
) -> str:
    del recent  # Never feed machine-generated prior transcript back into ASR.
    prompt, context = build_asr_hints(vocabulary, title)
    heard = await transcribe_upload(
        client,
        choice,
        pcm,
        prompt=prompt,
        context=context,
        vocabulary=vocabulary,
        title=title,
    )
    return heard.text


# Listening again ---------------------------------------------------------------

# Audio is read this much past each end so a word at the edge is not cut.
RELISTEN_PAD_MS = 300
# A minute of 16 kHz audio is ~2.6 MB as base64. On a slow link a check fails within about a
# minute and says so (the live text stays, with Retry) rather than holding up later checks.
RELISTEN_TIMEOUT = httpx.Timeout(60.0, connect=10.0)
RELISTEN_PROMPT_CHARS = 800


def _provider_message(error: Exception, label: str) -> str:
    # Responses and transport errors can echo credentials or proxy addresses.
    if isinstance(error, httpx.HTTPStatusError):
        status = error.response.status_code
        if status in (401, 403):
            return f"{label} answered {status}: Invalid API key or missing access."
        return f"{label} answered {status}."
    return f"{label} could not be reached ({type(error).__name__})."


def _qwen_words(payload: object) -> list[dict[str, Any]]:
    """Word times in the singular or plural sentence field of either envelope."""

    found: list[dict[str, Any]] = []
    for item in _qwen_sentences(_qwen_output(payload)) or ():
        if not isinstance(item, dict):
            # A canonical transcript is still usable without optional word timings.
            return []
        words = item.get("words")
        if isinstance(words, list):
            found.extend(word for word in words if isinstance(word, dict))
    return found


def _canonical_text(text: str) -> str:
    """Normalize runs of whitespace while preserving word boundaries."""

    return " ".join(text.split())


def _unpadded_slice(
    pcm: bytes, audio_start_ms: int, start_ms: int, end_ms: int
) -> tuple[bytes, int]:
    """Slice ``pcm`` to ``[start_ms, end_ms]`` when padded; return ``(slice, slice_start_ms)``."""

    start_byte = max(0, start_ms - audio_start_ms) * BYTES_PER_MS
    end_byte = min(len(pcm), max(0, end_ms - audio_start_ms) * BYTES_PER_MS)
    end_byte -= end_byte % 2
    if end_byte <= start_byte:
        return b"", start_ms
    return pcm[start_byte:end_byte], audio_start_ms + start_byte // BYTES_PER_MS


def _clip_boundaries(pcm: bytes, limit: int) -> list[int]:
    """Prefer the last pause inside each upload limit, preserving every sample between cuts."""

    detector = vad.new_detector()
    ends: list[int] = []
    if detector is not None:
        segmenter = vad.Segmenter(detector, max_piece_ms=limit // BYTES_PER_MS)
        ends = [end for _, end in segmenter.feed(pcm) + segmenter.flush()]
    cuts = [0]
    while len(pcm) - cuts[-1] > limit:
        stop = cuts[-1] + limit
        cuts.append(max((end for end in ends if cuts[-1] < end <= stop), default=stop))
    cuts.append(len(pcm))
    return cuts


async def relisten_audio(
    choice: Choice,
    pcm: bytes,
    *,
    audio_start_ms: int,
    start_ms: int,
    end_ms: int,
    terms: Sequence[str],
    before: str = "",
    after: str = "",
    title: str = "",
    timeout: httpx.Timeout = RELISTEN_TIMEOUT,
) -> dict[str, Any]:
    """Have a job's model write the words of ``pcm`` (16 kHz) again, with user hints.

    ``audio_start_ms`` is where ``pcm`` begins on the recording clock; ``start_ms`` and
    ``end_ms`` are the range asked for, the rest being padding. Machine-generated
    ``before`` / ``after`` transcript text is intentionally ignored so errors never
    reinforce themselves. Qwen answers with word times, which become sentences on the
    recording clock when they cover the canonical text; on padded audio with missing or
    incomplete word timings, retry once on the exact unpadded slice so edge words never
    duplicate into adjacent windows.
    """

    del before, after
    caps = _upload_capabilities(choice)
    clip_bytes = caps.max_clip_ms * BYTES_PER_MS
    prompt, context = build_asr_hints(terms, title)
    audio_end_ms = audio_start_ms + len(pcm) // BYTES_PER_MS
    is_padded = audio_start_ms < start_ms or audio_end_ms > end_ms
    async with asr_http_client(timeout) as client:

        async def hear(clip: bytes, offset_ms: int) -> tuple[str, list[dict[str, Any]]]:
            heard = await transcribe_upload(
                client,
                choice,
                clip,
                prompt=prompt,
                context=context,
                vocabulary=terms,
                title=title,
                retry_connection=True,
            )
            timed = split_sentences(heard.words, offset_ms)
            timed_text = join_sentences_text([sentence["text"] for sentence in timed])
            if _canonical_text(timed_text) != _canonical_text(heard.text):
                timed = []
            return heard.text, timed

        try:
            # Only a timed recogniser can remove words in the padding. If the padding
            # itself would exceed the clip limit, go straight to the exact slice.
            text = ""
            if is_padded and caps.wire_format == "dashscope" and len(pcm) <= clip_bytes:
                text, timed = await hear(pcm, audio_start_ms)
                if timed or not text:
                    sentences = [
                        item for item in timed
                        if item["end_ms"] > start_ms and item["start_ms"] < end_ms
                    ]
                    if len(sentences) != len(timed):
                        text = join_sentences_text([item["text"] for item in sentences])
                    return {"text": text, "sentences": sentences}

            target, offset = _unpadded_slice(pcm, audio_start_ms, start_ms, end_ms)
            if not target:
                # The copy may cover only the padding. Keep any canonical answer we heard.
                return {"text": text, "sentences": []}
            cuts = [0, len(target)]
            if len(target) > clip_bytes:
                cuts = await asyncio.to_thread(_clip_boundaries, target, clip_bytes)
            parts: list[str] = []
            sentences = []
            complete_times = True
            for start, end in pairwise(cuts):
                text, timed = await hear(target[start:end], offset + start // BYTES_PER_MS)
                parts.append(text)
                sentences.extend(timed)
                if text and not timed:
                    complete_times = False
            # Partial times would cause the caller to discard the untimed words.
            return {
                "text": join_sentences_text(parts),
                "sentences": sentences if complete_times else [],
            }
        except (*ASR_HTTP_ERRORS, TypeError, AttributeError) as error:
            raise ListenError(_provider_message(error, choice.provider)) from None
