"""Provider requests and transcripts for audio sent as a complete WAV or a short window."""

from __future__ import annotations

import base64
import io
import unicodedata
import wave
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any

import httpx
from httpx import AsyncClient

from gunther.qwen_stream import (
    BYTES_PER_MS,
    CONTEXT_TURN_CHARS,
    LIVE_RATE,
    join_sentences_text,
    split_sentences,
)
from gunther.speech_registry import Choice, qwen_upload_id


class AsrHttpConfigurationError(httpx.TransportError):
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
            except (ImportError, ValueError) as error:
                raise AsrHttpConfigurationError(
                    "Speech transcription cannot use the configured HTTP proxy.",
                    request=request,
                ) from error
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


def asr_http_client(timeout: float, transport: httpx.AsyncBaseTransport | None) -> AsyncClient:
    if transport is None:
        return httpx.AsyncClient(timeout=timeout)
    return AsyncClient(timeout=timeout, transport=_BorrowedTransport(transport))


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
    except (httpx.HTTPError, ImportError, ValueError, TypeError):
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


def _parse_qwen_text(payload: object) -> str:
    """Extract Qwen-Audio text, distinguishing legitimate '' from malformed payloads."""

    if not isinstance(payload, dict):
        raise ListenError("The transcription server returned an unexpected response.")
    output = payload.get("output")
    if isinstance(output, dict):
        if "text" in output:
            raw_text = output["text"]
            if isinstance(raw_text, str):
                return raw_text.strip()
            raise ListenError("The transcription server returned an unexpected response.")
        sentence = output.get("sentence")
        if isinstance(sentence, dict) and isinstance(sentence.get("text"), str):
            return sentence["text"].strip()
        choices = output.get("choices")
        if isinstance(choices, list) and choices and isinstance(choices[0], dict):
            message = choices[0].get("message")
            if isinstance(message, dict) and isinstance(message.get("content"), str):
                return message["content"].strip()
    raise ListenError("The transcription server returned an unexpected response.")


def qwen_text(payload: object) -> str:
    """The words in a Qwen-Audio reply: ``output.text``."""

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


def _qwen_suggested_model() -> str:
    from gunther.speech_registry import PRESETS

    models = PRESETS.get("qwen").models if "qwen" in PRESETS else ()
    return models[0] if models else "a supported Qwen-Audio model"


def qwen_allows_empty_400_silence(model: str) -> bool:
    """Legacy Qwen-Audio 3.0 answers silence with HTTP 400 and an empty JSON object."""

    return qwen_upload_id(model).startswith("qwen-audio-3.0")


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

    model = qwen_upload_id(model)
    try:
        response = await client.post(
            **_qwen_upload_request(base_url, api_key, model, pcm16_wav(b"\x00\x00" * 12_000))
        )
    except httpx.HTTPError:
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
    message = str(payload.get("message") or "") if payload else ""
    lowered_message = message.lower()
    if (
        status == 404
        or code in {"ModelNotFound", "MODEL_NOT_FOUND"}
        or "model not exist" in lowered_message
    ):
        return f"{model}: Qwen has no model with this id."
    if status == 429:
        return f"{model}: Qwen rate-limited or ran out of quota (HTTP 429). Try again later."
    if 500 <= status < 600:
        return f"{model}: Qwen is temporarily unavailable (HTTP {status}). Try again."
    if "input should be" in lowered_message:
        suggested = _qwen_suggested_model()
        return (
            f"{model} takes an older kind of request. "
            f"Use a Qwen-Audio model such as {suggested}."
        )
    detail = message.strip()[:160]
    if detail:
        return f"{model}: Qwen rejected the test request (HTTP {status}): {detail}"
    return f"{model}: Qwen rejected the test request (HTTP {status})."


@dataclass(frozen=True)
class UploadedTranscript:
    text: str
    words: list[dict[str, Any]] = field(default_factory=list)


async def transcribe_upload(
    client: httpx.AsyncClient,
    choice: Choice,
    pcm: bytes,
    *,
    prompt: str,
    context: list[str],
    retry_connection: bool = False,
) -> UploadedTranscript:
    """Submit a 16 kHz window and decode the provider's text and any word times."""

    wav = pcm16_wav(pcm, LIVE_RATE)
    if choice.kind == "qwen":
        request = _qwen_upload_request(
            choice.base_url,
            choice.api_key or "",
            qwen_upload_id(choice.model),
            wav,
            LIVE_RATE,
            context,
        )
    else:
        if choice.kind == "sensevoice":
            endpoint = f"{sensevoice_root(choice.base_url)}/v1/audio/transcriptions"
            headers: dict[str, str] = {}
            form = {"model": "sensevoice", "response_format": "json"}
        else:
            endpoint = f"{choice.base_url.rstrip('/')}/audio/transcriptions"
            headers = {"Authorization": f"Bearer {choice.api_key}"} if choice.api_key else {}
            form = {"model": choice.model, "response_format": "json"}
            if choice.language:
                form["language"] = choice.language
            if prompt:
                form["prompt"] = prompt
        request = {
            "url": endpoint,
            "headers": headers,
            "files": {"file": ("segment.wav", wav, "audio/wav")},
            "data": form,
        }

    try:
        response = await client.post(**request)
    except (httpx.ConnectError, httpx.RemoteProtocolError):
        # A window check can retry a lost connection once. Timeouts fail on the first try.
        if not retry_connection:
            raise
        response = await client.post(**request)

    if choice.kind == "qwen" and qwen_heard_nothing(
        response, allow_empty_object=qwen_allows_empty_400_silence(choice.model)
    ):
        return UploadedTranscript("")
    response.raise_for_status()
    payload = response.json()
    if choice.kind == "qwen":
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
    )
    return heard.text


# Listening again ---------------------------------------------------------------

# Audio is read this much past each end so a word at the edge is not cut.
RELISTEN_PAD_MS = 300
# A minute of 16 kHz audio is ~2.6 MB as base64. On a slow link a check fails within about a
# minute and says so (the live text stays, with Retry) rather than holding up later checks.
RELISTEN_TIMEOUT = httpx.Timeout(60.0, connect=10.0)
RELISTEN_PROMPT_CHARS = 800


class ListenError(Exception):
    """The model could not listen again; the message is the provider's, for the user."""


def _provider_message(error: Exception, label: str) -> str:
    if isinstance(error, httpx.HTTPStatusError):
        detail = ""
        try:
            body = error.response.json()
        except ValueError:
            body = None
        if isinstance(body, dict):
            nested = body.get("error")
            candidates = [
                body.get("message"),
                nested.get("message") if isinstance(nested, dict) else nested,
                body.get("detail"),
            ]
            detail = next((str(item) for item in candidates if isinstance(item, str) and item), "")
        if not detail:
            detail = error.response.text.strip()[:200]
        status = error.response.status_code
        return f"{label} answered {status}: {detail}" if detail else f"{label} answered {status}."
    # A timeout's message is empty: name the kind of failure instead.
    return f"{label} could not be reached ({str(error) or type(error).__name__})."


def _qwen_words(payload: object) -> list[dict[str, Any]]:
    """The words of a Qwen-Audio reply: ``output.sentence`` is one object, or a list of them."""

    output = payload.get("output") if isinstance(payload, dict) else None
    sentence = output.get("sentence") if isinstance(output, dict) else None
    found: list[dict[str, Any]] = []
    for item in sentence if isinstance(sentence, list) else [sentence]:
        words = item.get("words") if isinstance(item, dict) else None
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
    prompt, context = build_asr_hints(terms, title)
    audio_end_ms = audio_start_ms + len(pcm) // BYTES_PER_MS
    is_padded = audio_start_ms < start_ms or audio_end_ms > end_ms
    async with httpx.AsyncClient(timeout=timeout) as client:
        try:
            if choice.kind != "qwen":
                # Text-only adapters have no word timestamps to trim padding, so send the
                # exact unpadded [start_ms, end_ms] slice once (no double upload, no bleed).
                target_pcm = pcm
                if is_padded:
                    sliced, _ = _unpadded_slice(pcm, audio_start_ms, start_ms, end_ms)
                    if sliced:
                        target_pcm = sliced
                heard = await transcribe_upload(
                    client,
                    choice,
                    target_pcm,
                    prompt=prompt,
                    context=context,
                    retry_connection=True,
                )
                return {"text": heard.text, "sentences": []}
            heard = await transcribe_upload(
                client,
                choice,
                pcm,
                prompt=prompt,
                context=context,
                retry_connection=True,
            )
            timed = split_sentences(heard.words, audio_start_ms)
            sentences = [
                sentence
                for sentence in timed
                if sentence["end_ms"] > start_ms and sentence["start_ms"] < end_ms
            ]
            text = heard.text
            timed_text = join_sentences_text([sentence["text"] for sentence in timed])
            if timed and _canonical_text(timed_text) == _canonical_text(heard.text):
                if len(sentences) != len(timed):
                    # Words that lie only in the padding are not part of the answer.
                    text = join_sentences_text([sentence["text"] for sentence in sentences])
                return {"text": text, "sentences": sentences}
            if heard.text and is_padded:
                unpadded_pcm, unpadded_start_ms = _unpadded_slice(
                    pcm, audio_start_ms, start_ms, end_ms
                )
                if unpadded_pcm:
                    retried = await transcribe_upload(
                        client,
                        choice,
                        unpadded_pcm,
                        prompt=prompt,
                        context=context,
                        retry_connection=True,
                    )
                    retried_timed = split_sentences(retried.words, unpadded_start_ms)
                    retried_text = join_sentences_text(
                        [sentence["text"] for sentence in retried_timed]
                    )
                    if retried_timed and (
                        _canonical_text(retried_text) == _canonical_text(retried.text)
                    ):
                        return {"text": retried.text, "sentences": retried_timed}
                    return {"text": retried.text, "sentences": []}
            return {"text": text, "sentences": []}
        except (httpx.HTTPError, ValueError, TypeError, AttributeError) as error:
            raise ListenError(_provider_message(error, choice.provider)) from error
