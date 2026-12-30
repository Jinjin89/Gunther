from __future__ import annotations

import asyncio
import base64
import binascii
import json
import logging
import math
import secrets
import uuid
from collections import deque
from collections.abc import AsyncIterator, Sequence
from contextlib import suppress
from dataclasses import dataclass, field
from typing import Any, Literal

import httpx
from anyio import CancelScope
from fastapi import WebSocket, WebSocketDisconnect
from starlette.websockets import WebSocketState
from websockets.asyncio.client import ClientConnection, connect
from websockets.exceptions import ConnectionClosed, InvalidStatus, WebSocketException
from websockets.protocol import State

from gunther import listen_copy, vad
from gunther.qwen_stream import (
    BYTES_PER_MS,
    LIVE_RATE,
    Pcm16Resampler,
    finish_task_message,
    format_context_turns,
    join_sentences_text,
    run_task_message,
    split_sentences,
    stream_url,
)
from gunther.speech_registry import Choice, is_duplex_stream, qwen_live_id, qwen_upload_id
from gunther.transcription import (
    AsrHttpConfigurationError,
    ListenError,
    asr_http_client,
    build_asr_hints,
    sensevoice_health,
    sensevoice_root,
    transcribe_segment,
    transcribe_upload,
)

logger = logging.getLogger(__name__)


async def _accept(websocket: WebSocket) -> None:
    """Accept the client once; a live Qwen socket is accepted before its model is checked."""

    if websocket.client_state == WebSocketState.CONNECTING:
        await websocket.accept()


# How long Qwen's live socket may take to start a task before the model counts as not live.
TASK_START_TIMEOUT = 10.0
# Leave time within the desktop's 30 s ready deadline for cleanup and upload fallback.
LIVE_SETUP_TIMEOUT = 10.0
# Tighter setup budget for dictation sockets so fields never hang waiting to start.
DICTATION_LIVE_SETUP_TIMEOUT = 5.0
# Idle seconds after finish-task before treating the live task as stalled (matches try_qwen_live).
TASK_END_TIMEOUT = 5.0
# Dictation finishes promptly under one unified budget cleanly under desktop's 2.8 s timeout.
DICTATION_TASK_END_TIMEOUT = 1.0
DICTATION_TOTAL_FINISH_BUDGET = 2.2
# Cap active-result extensions after finish-task so 20 s + upload recovery stays within 30 s.
TASK_END_MAX_MULTIPLIER = 4
# Bound the single-shot HTTP upload fallback when finish-task is never confirmed.
FINISH_UPLOAD_TIMEOUT = 10.0
DICTATION_FINISH_UPLOAD_TIMEOUT = 1.1
# Bound speculative draft requests so a slow draft never lingers.
DRAFT_REQUEST_TIMEOUT = 3.0
# Internal Qwen task rotation thresholds: give DashScope's 500 ms server VAD first crack,
# and cap continuous unresolved speech at 10 s even without Silero.
ROTATION_SILENCE_MS = 1_200
ROTATION_MAX_UNRESOLVED_MS = 10_000
IMMEDIATE_FINISH_TAIL_BYTES = 160 * BYTES_PER_MS
VAD_THRESHOLD = 0.5
VAD_NEGATIVE = 0.35
# How long one frame may take to go out before the live socket counts as stalled.
SEND_TIMEOUT = 10.0
CONNECT_TIMEOUT = 30.0
# Bound the close handshake on a failed setup before starting the fallback.
CLOSE_TIMEOUT = 2.0
# Audio kept to send again if the live socket drops, and queued while it reconnects.
RETAIN_SECONDS = 30.0
# Bound non-audio messages while the client is waiting for its provider to start.
EARLY_CONTROL_LIMIT = 64
RECONNECT_BACKOFF = (0.5, 1.0, 2.0, 4.0)
# The live socket goes direct: websockets would otherwise follow the
# system's proxy settings (a SOCKS proxy from a VPN app needs python-socks, which isn't here,
# and failed the whole request).
LIVE_PROXY = None
FRAME_BYTES = 100 * BYTES_PER_MS  # 100 ms of audio per binary frame


def _parse_event(message: str | bytes) -> tuple[dict[str, Any], dict[str, Any]] | None:
    if isinstance(message, bytes):
        return None
    try:
        data = json.loads(message)
    except ValueError:
        return None
    header = data.get("header") if isinstance(data, dict) else None
    return (header, data) if isinstance(header, dict) else None


def _matches_task(header: dict[str, Any], task_id: str) -> bool:
    """Only one task runs per socket; accept omitted/empty task_id, reject other tasks."""

    return header.get("task_id") in (None, "", task_id)


def _task_event(message: str | bytes, task_id: str) -> tuple[dict[str, Any], dict[str, Any]] | None:
    parsed = _parse_event(message)
    if parsed is None:
        return None
    header, data = parsed
    return (header, data) if _matches_task(header, task_id) else None


def _task_error(header: dict[str, Any]) -> str:
    return str(header.get("error_message") or header.get("error_code") or "task failed")


async def _next_event(socket: ClientConnection, task_id: str, name: str) -> str | None:
    """Read until this task reports the requested event or fails."""

    while True:
        matching = _task_event(await socket.recv(), task_id)
        if matching is None:
            continue
        header, _ = matching
        event = header.get("event")
        if event == name:
            return None
        if event == "task-failed":
            return _task_error(header)


async def _connect_live_socket(base_url: str, api_key: str) -> ClientConnection:
    return await connect(
        stream_url(base_url),
        additional_headers={"Authorization": f"Bearer {api_key}"},
        open_timeout=CONNECT_TIMEOUT,
        close_timeout=CLOSE_TIMEOUT,
        max_size=None,
        proxy=LIVE_PROXY,
    )


async def _start_live_task(
    socket: ClientConnection, model: str, turns: list[dict[str, Any]], number: int
) -> _Task:
    task = _Task(uuid.uuid4().hex, number)
    try:
        async with asyncio.timeout(TASK_START_TIMEOUT):
            await socket.send(run_task_message(task.id, model, turns))
            refusal = await _next_event(socket, task.id, "task-started")
    except TimeoutError as error:
        raise TimeoutError(
            f"no answer to run-task within {TASK_START_TIMEOUT:g} seconds"
        ) from error
    if refusal is not None:
        raise ConnectionError(f"Qwen refused it ({refusal})")
    return task


async def _close_live_socket(socket: ClientConnection) -> None:
    with CancelScope(shield=True), suppress(OSError, WebSocketException):
        await socket.close()


async def _prepare_live_task(
    base_url: str,
    api_key: str,
    model: str,
    context: str = "",
    *,
    vocabulary: Sequence[str] = (),
    timeout: float | None = None,
) -> tuple[tuple[ClientConnection, _Task] | None, str]:
    """Hand off an open socket only after Qwen starts its first task."""

    socket = None
    task = None
    budget = asyncio.timeout(timeout)
    try:
        async with budget:
            socket = await _connect_live_socket(base_url, api_key)
            _, qwen_turns = build_asr_hints(vocabulary, context)
            task = await _start_live_task(socket, model, format_context_turns(qwen_turns), 1)
            return (socket, task), ""
    except InvalidStatus as error:
        return None, f"Qwen answered {error.response.status_code} when connecting"
    except (OSError, WebSocketException) as error:
        if budget.expired():
            return None, f"live setup did not complete within {timeout:g} seconds"
        if socket is None:
            return None, f"could not connect ({error})"
        if isinstance(error, (ConnectionError, TimeoutError)):
            return None, str(error)
        return None, f"the socket closed ({error})"
    finally:
        if socket is not None and task is None:
            await _close_live_socket(socket)


async def try_qwen_live(base_url: str, api_key: str, model: str) -> str | None:
    """Why a Qwen model has no live version here, or None if its live id starts a task."""

    prepared, reason = await _prepare_live_task(base_url, api_key, qwen_live_id(model))
    if prepared is None:
        return reason
    socket, task = prepared
    try:
        # Settings checks that the model starts. An empty task may have no finish reply.
        with suppress(TimeoutError, ConnectionClosed):
            async with asyncio.timeout(5.0):
                await socket.send(finish_task_message(task.id))
                await _next_event(socket, task.id, "task-finished")
        return None
    finally:
        await _close_live_socket(socket)


def _early_pcm_size(message: str) -> int:
    """Count the PCM in an append's base64 field without decoding it twice."""

    try:
        payload = json.loads(message)
    except ValueError:
        return 0
    if isinstance(payload, dict) and payload.get("type") == "input_audio_buffer.append":
        audio = payload.get("audio")
        if isinstance(audio, str):
            padding = int(audio.endswith("=")) + int(audio.endswith("=="))
            return (len(audio) - padding) * 3 // 4
    return 0


class _ClientFrames:
    """Own downstream reads, including the FIFO handed over after live setup."""

    def __init__(self, websocket: WebSocket) -> None:
        self.websocket = websocket
        self.buffered: deque[str] = deque()
        self.pending: asyncio.Task[str] | None = None

    async def buffer_during(self, setup: asyncio.Task[Any], sample_rate: int) -> None:
        pcm_limit = int(RETAIN_SECONDS * sample_rate * 2)
        # Budget for base64 plus JSON framing, including frames that contain no valid PCM.
        wire_limit = 2 * pcm_limit + EARLY_CONTROL_LIMIT * 1024
        pcm_bytes = controls = wire_chars = 0
        while True:
            self.pending = asyncio.create_task(self.websocket.receive_text())
            await asyncio.wait((setup, self.pending), return_when=asyncio.FIRST_COMPLETED)
            if self.pending.done():
                message = self.pending.result()  # A simultaneous disconnect wins over ready.
                self.pending = None
                wire_chars += len(message)
                size = _early_pcm_size(message) if wire_chars <= wire_limit else 0
                pcm_bytes += size
                controls += size == 0
                if (
                    pcm_bytes > pcm_limit
                    or controls > EARLY_CONTROL_LIMIT
                    or wire_chars > wire_limit
                ):
                    raise _Fatal(
                        "startup_buffer_full",
                        "Too much input arrived before transcription was ready.",
                    )
                self.buffered.append(message)
            if setup.done():
                return

    async def __aiter__(self) -> AsyncIterator[str]:
        while self.buffered:
            yield self.buffered.popleft()
        if self.pending is not None:
            # Transfer the in-flight receive so cancellation cannot lose an ASGI frame.
            message = await self.pending
            self.pending = None
            yield message
        while True:
            yield await self.websocket.receive_text()

    async def aclose(self) -> None:
        if self.pending is not None:
            await _cancel_tasks(self.pending)


async def _cancel_tasks(*tasks: asyncio.Task[Any]) -> list[Any]:
    for task in tasks:
        if not task.cancelling():
            task.cancel()
    # Finish joining owned tasks even when the ASGI request scope is already cancelled.
    with CancelScope(shield=True):
        return await asyncio.gather(*tasks, return_exceptions=True)


class _V2InputClock:
    # The recording clock counts captured PCM, with pauses excluded. Clients send all
    # PCM preceding a Pause or Stop before committing, and keep the boundary until
    # its flush or a known loss of the needed audio. On reconnect they replay retained
    # PCM at its original offsets. The first stamp sets the clock on each socket.
    # Later frames advance by sample count, absorbing differences under one append frame.
    def __init__(self, offset_ms: int, sample_rate: int) -> None:
        self.sample_rate = sample_rate
        self._byte_rate = sample_rate * 2
        self._position = max(0, offset_ms) * self._byte_rate
        self._started = False

    @property
    def until_ms(self) -> int:
        return self._position // self._byte_rate

    def append(self, pcm: bytes, offset: object) -> tuple[bytes, int | None]:
        """Return new PCM and, on a discontinuity, its new recording-clock origin."""
        frame = len(pcm) * 1000
        jump = None
        if isinstance(offset, int | float) and not isinstance(offset, bool):
            start = max(0, int(offset))
            position = start * self._byte_rate
            difference = position - self._position
            if not self._started or difference >= frame:
                if difference:
                    jump = start
                self._position = position
            elif difference <= -frame:
                return b"", None  # The whole frame precedes the next sample.
        self._started = True
        self._position += frame
        return pcm, jump


def _gap_event(start_ms: int, end_ms: int, reason: str) -> dict[str, object]:
    return {"type": "transcript.gap", "start_ms": start_ms, "end_ms": end_ms, "reason": reason}


def _piece_event(
    piece_id: str,
    start_ms: int,
    end_ms: int | None,
    text: str,
    sentences: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    event: dict[str, Any] = {
        "type": "transcript.piece",
        "id": piece_id,
        "start_ms": start_ms,
        "end_ms": end_ms,
        "text": text,
        "final": end_ms is not None,
    }
    if end_ms is not None:
        if sentences is None:
            sentences = [{"start_ms": start_ms, "end_ms": end_ms, "text": text}] if text else []
        event["sentences"] = sentences
    return event


def _flushed_event(until_ms: int) -> dict[str, object]:
    return {"type": "transcript.flushed", "until_ms": until_ms}


_warned_no_pause_model = False


def _warn_no_pause_model() -> None:
    global _warned_no_pause_model
    if not _warned_no_pause_model:
        _warned_no_pause_model = True
        logger.warning(
            "The pause-detection model is not installed (run npm run models:fetch); "
            "live text is cut every few seconds instead of at pauses"
        )


def _normalize_spacing(text: str) -> str:
    return " ".join(text.split())


def _words_within_bounds(words: list[dict[str, Any]], origin_ms: int, max_end_ms: int) -> bool:
    """True when every timed word has finite, ordered timestamps within ``[origin_ms, max]``."""

    for word in words:
        if not isinstance(word, dict):
            return False
        raw_begin = word.get("begin_time")
        if raw_begin is None:
            continue
        if isinstance(raw_begin, bool) or not isinstance(raw_begin, int | float):
            return False
        if not math.isfinite(raw_begin) or raw_begin < 0:
            return False
        raw_end = word.get("end_time")
        if raw_end is None:
            end_val = raw_begin
        else:
            if isinstance(raw_end, bool) or not isinstance(raw_end, int | float):
                return False
            if not math.isfinite(raw_end) or raw_end < raw_begin:
                return False
            end_val = raw_end
        if origin_ms + raw_begin > max_end_ms or origin_ms + end_val > max_end_ms:
            return False
    return True


def _sentences_with_fallback(
    words: list[dict[str, Any]],
    canonical_text: str,
    start_ms: int,
    end_ms: int,
    origin_ms: int,
    *,
    max_end_ms: int | None = None,
) -> list[dict[str, Any]]:
    """Build timed sentences, falling back to canonical text if words differ, overflow, or fail."""

    canonical = canonical_text.strip()
    clamped_end = min(end_ms, max_end_ms) if max_end_ms is not None else end_ms
    if canonical and clamped_end <= start_ms:
        clamped_end = start_ms + 1
    sentences: list[dict[str, Any]] = []
    if words and (max_end_ms is None or _words_within_bounds(words, origin_ms, max_end_ms)):
        try:
            sentences = split_sentences(words, origin_ms)
        except (ValueError, TypeError, KeyError, OverflowError):
            sentences = []
    coarse = [{"start_ms": start_ms, "end_ms": clamped_end, "text": canonical}] if canonical else []
    if not sentences:
        return coarse
    if canonical:
        joined = join_sentences_text([item["text"] for item in sentences])
        if _normalize_spacing(joined) != _normalize_spacing(canonical):
            return coarse
    if max_end_ms is not None and any(
        item["end_ms"] > max_end_ms or item["start_ms"] > max_end_ms for item in sentences
    ):
        return coarse
    return sentences


def _parse_rel_ms(value: Any, max_ms: int) -> int | None:
    """Validate a finite non-negative relative millisecond timestamp clamped to submitted PCM."""

    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    if not math.isfinite(value) or value < 0:
        return None
    return min(int(value), max(0, max_ms))


async def _proxy_segmented_transcription(
    websocket: WebSocket,
    frames: _ClientFrames,
    *,
    choice: Choice,
    context: str,
    segment_seconds: float,
    ready: dict[str, object],
    reset_url: str | None = None,
    sample_rate: int = 24_000,
    pause_cuts: bool = True,
    offset_ms: int = 0,
    listen: listen_copy.ListenCopy | None = None,
    check_again: bool = False,
    group_paragraphs: bool = False,
    vocabulary: Sequence[str] = (),
    transport: httpx.AsyncBaseTransport | None = None,
) -> None:
    """Cut live audio into pieces and have an OpenAI-style server write each one.

    SenseVoice and any ``/audio/transcriptions`` server work alike: audio in, text out,
    one piece at a time, in order, while the socket goes on being read. Audio is turned
    into 16 kHz once. With ``pause_cuts`` a piece ends at a pause (Silero VAD, ``vad.py``);
    without the model file, or for a take that goes up whole, pieces are fixed blocks.
    Final pieces use the recording clock (``offset_ms`` plus the audio received).
    SenseVoice can also send a draft of the open piece outside the final FIFO worker.
    A ``commit`` flushes the current piece and acknowledges its boundary after transcription.
    """

    await _accept(websocket)
    detector = await asyncio.to_thread(vad.new_detector) if pause_cuts else None
    if pause_cuts and detector is None:
        _warn_no_pause_model()
        ready = {**ready, "live": "segments-fixed"}

    def new_segmenter() -> vad.Segmenter | vad.FixedBlocks:
        if detector is not None:
            return vad.Segmenter(detector)
        return vad.FixedBlocks(int(LIVE_RATE * 2 * max(1.0, segment_seconds)))

    segmenter = new_segmenter()
    drafts = choice.kind == "sensevoice" and detector is not None
    audio = bytearray()  # 16 kHz audio from ``audio_base`` on that a piece may still need
    audio_base = 0
    odd = b""  # a half sample when the client's chunk ends inside one
    # 16 kHz bytes before the current segment, counted from ``clock_ms``.
    clock_bytes = 0
    clock_ms = max(0, offset_ms)
    input_clock = _V2InputClock(offset_ms, sample_rate)

    def at_ms(byte: int) -> int:
        return clock_ms + (clock_bytes + byte) // BYTES_PER_MS

    tag = secrets.token_hex(2)
    piece_seq = 0
    piece_ids: dict[int, str] = {}  # internal piece number -> server monotonic piece_id

    def id_for_piece(number: int) -> str:
        nonlocal piece_seq
        existing = piece_ids.get(number)
        if existing is not None:
            return existing
        piece_seq += 1
        assigned = f"{tag}-{piece_seq}"
        piece_ids[number] = assigned
        return assigned

    resampler = Pcm16Resampler(sample_rate, LIVE_RATE) if sample_rate != LIVE_RATE else None
    copy_cursor = max(0, offset_ms) * BYTES_PER_MS
    jobs: asyncio.Queue[tuple[Any, ...]] = asyncio.Queue()
    outstanding = 0  # final piece/event jobs queued or running
    pieces_closed = 0  # the next open piece is number pieces_closed + 1
    draft_marks: dict[int, int] = {}  # piece number -> its end byte when the last draft went
    last_draft_text: dict[int, str] = {}  # piece number -> last non-empty published draft text
    active_draft: tuple[int, asyncio.Task[None]] | None = None
    draft_tasks: set[asyncio.Task[None]] = set()
    send_lock = asyncio.Lock()

    async def send_event(event: dict[str, Any]) -> None:
        async with send_lock:
            await websocket.send_json(event)

    def enqueue(job: tuple[Any, ...]) -> None:
        nonlocal outstanding
        outstanding += 1
        jobs.put_nowait(job)

    def cancel_active_draft() -> None:
        nonlocal active_draft
        if active_draft is not None:
            task = active_draft[1]
            active_draft = None
            if not task.done():
                task.cancel()

    def close_piece() -> int:
        nonlocal pieces_closed
        pieces_closed += 1
        draft_marks.pop(pieces_closed, None)
        if active_draft is not None and active_draft[0] <= pieces_closed:
            cancel_active_draft()
        return pieces_closed

    def enqueue_pieces(found: list[vad.Piece]) -> None:
        for start, end in found:
            number = close_piece()
            chunk = bytes(audio[start - audio_base : end - audio_base])
            enqueue(("piece", number, chunk, at_ms(start), at_ms(end)))

    def reset_segmenter() -> None:
        nonlocal segmenter, audio_base, clock_bytes
        # A partial VAD frame and lookbehind belong to the preceding segment.
        clock_bytes += segmenter.total
        segmenter = new_segmenter()
        audio.clear()
        audio_base = 0

    def flush_pieces() -> None:
        enqueue_pieces(segmenter.flush())
        reset_segmenter()

    try:
        async with asr_http_client(30.0, transport) as client:
            if reset_url:
                with suppress(httpx.HTTPError):
                    await client.post(reset_url)
            await send_event(
                {
                    "type": "service.ready",
                    "provider": choice.kind,
                    **ready,
                    "protocol": 2,
                    "check_again": check_again,
                    "group_paragraphs": group_paragraphs,
                }
            )

            async def write_piece(number: int, chunk: bytes, start_ms: int, end_ms: int) -> None:
                text = ""
                error_event: dict[str, Any] | None = None
                if len(chunk) >= 2:
                    try:
                        text = await transcribe_segment(
                            client, choice, chunk, title=context, vocabulary=vocabulary
                        )
                    except (
                        httpx.HTTPError,
                        ListenError,
                        RuntimeError,
                        ValueError,
                        TypeError,
                    ) as error:
                        error_event = {
                            "type": "service.error",
                            "code": "segment_failed",
                            "message": f"{choice.provider} missed one segment: {error}",
                        }
                piece_id = piece_ids.pop(number, None)
                draft_text = last_draft_text.pop(number, "")
                if error_event is not None:
                    await send_event(error_event)
                final_text = text or draft_text
                if not final_text:
                    return
                if piece_id is None:
                    piece_id = id_for_piece(number)
                    piece_ids.pop(number, None)
                await send_event(_piece_event(piece_id, start_ms, end_ms, final_text))

            async def run_draft(number: int, chunk: bytes, start_ms: int) -> None:
                nonlocal active_draft
                current = asyncio.current_task()
                try:
                    async with asr_http_client(DRAFT_REQUEST_TIMEOUT, transport) as draft_client:
                        text = await transcribe_segment(
                            draft_client, choice, chunk, title=context, vocabulary=vocabulary
                        )
                except asyncio.CancelledError:
                    return
                except (
                    httpx.HTTPError,
                    ListenError,
                    RuntimeError,
                    ValueError,
                    TypeError,
                ) as error:
                    logger.debug("Draft of a live piece failed: %s", error)
                    return
                else:
                    if text and number > pieces_closed:
                        async with send_lock:
                            if number > pieces_closed:
                                last_draft_text[number] = text
                                await websocket.send_json(
                                    _piece_event(id_for_piece(number), start_ms, None, text)
                                )
                            if active_draft is not None and active_draft[1] is current:
                                active_draft = None
                finally:
                    if active_draft is not None and active_draft[1] is current:
                        active_draft = None

            async def work() -> None:
                nonlocal outstanding
                try:
                    while True:
                        job = await jobs.get()
                        try:
                            if job[0] == "piece":
                                await write_piece(*job[1:])
                            else:
                                await send_event(job[1])
                        finally:
                            outstanding -= 1
                except (WebSocketDisconnect, RuntimeError):
                    return
                except Exception as error:
                    with suppress(RuntimeError, WebSocketDisconnect):
                        await send_event(
                            {
                                "type": "service.error",
                                "code": "provider_unavailable",
                                "message": f"{choice.provider} stopped responding: {error}",
                            }
                        )
                        await websocket.close(code=1011)

            def maybe_draft() -> None:
                nonlocal active_draft
                opened = segmenter.open_piece()
                if not drafts or opened is None or outstanding or active_draft is not None:
                    return
                start, end = opened
                number = pieces_closed + 1
                last = draft_marks.get(number, start)
                if end - start < LIVE_RATE * 2 or end - last < LIVE_RATE * 4:
                    return  # the piece is under 1 s, or under 2 s of new audio has come
                draft_marks[number] = end
                chunk = bytes(audio[start - audio_base : end - audio_base])
                task = asyncio.create_task(run_draft(number, chunk, at_ms(start)))
                draft_tasks.add(task)
                task.add_done_callback(draft_tasks.discard)
                active_draft = number, task

            worker = asyncio.create_task(work())
            try:
                async for message in frames:
                    payload = json.loads(message)
                    message_type = payload.get("type")
                    if message_type == "input_audio_buffer.append":
                        encoded = payload.get("audio")
                        if not isinstance(encoded, str):
                            continue
                        raw = b""
                        with suppress(ValueError):
                            raw = base64.b64decode(encoded, validate=True)
                        if not raw:
                            continue
                        until_ms = input_clock.until_ms
                        raw, start = input_clock.append(raw, payload.get("offset_ms"))
                        if start is not None:
                            flush_pieces()
                            if start > until_ms:
                                enqueue(("event", _gap_event(until_ms, start, "missing")))
                            clock_bytes, clock_ms = 0, start
                            copy_cursor = start * BYTES_PER_MS
                            odd = b""
                            if resampler is not None:
                                resampler = Pcm16Resampler(sample_rate, LIVE_RATE)
                        if not raw:
                            continue
                        kept = resampler.feed(raw) if resampler else odd + raw
                        if resampler is None:
                            odd = kept[-1:] if len(kept) % 2 else b""
                            kept = kept[: len(kept) - len(odd)]
                        if listen is not None and kept:
                            listen.write(copy_cursor, kept)
                            copy_cursor += len(kept) - len(kept) % 2
                        audio.extend(kept)
                        enqueue_pieces(segmenter.feed(kept))
                        maybe_draft()
                        keep = max(segmenter.retain_from, audio_base)
                        if keep - audio_base > LIVE_RATE * 2:
                            del audio[: keep - audio_base]
                            audio_base = keep
                    elif message_type == "input_audio_buffer.commit":
                        cancel_active_draft()
                        flush_pieces()
                        enqueue(("event", _flushed_event(input_clock.until_ms)))
                    elif message_type == "input_audio_buffer.clear":
                        opened = segmenter.open_piece()
                        if opened is not None:
                            number = close_piece()
                            piece_ids.pop(number, None)
                            last_draft_text.pop(number, None)
                        cancel_active_draft()
                        segmenter.discard()
                        reset_segmenter()
            finally:
                tasks = [worker, *list(draft_tasks)]
                if active_draft is not None and active_draft[1] not in draft_tasks:
                    tasks.append(active_draft[1])
                await _cancel_tasks(*tasks)
    except WebSocketDisconnect:
        return
    except Exception as error:
        with suppress(RuntimeError, WebSocketDisconnect):
            await websocket.send_json(
                {
                    "type": "service.error",
                    "code": "provider_unavailable",
                    "message": f"{choice.provider} stopped responding: {error}",
                }
            )
            await websocket.close(code=1011)


class _Fatal(Exception):
    """The live stream cannot go on; carries the code and message for ``service.error``."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


@dataclass
class _Chunk:
    """Up to 100 ms of 16 kHz audio; ``start`` counts bytes on the recording clock."""

    start: int
    data: bytes

    @property
    def end(self) -> int:
        return self.start + len(self.data)


@dataclass
class _Task:
    """One upstream task whose timestamps are relative to its first submitted frame."""

    id: str
    number: int
    start_byte: int | None = None  # exact recording-clock origin once audio is submitted
    ended: asyncio.Event = field(default_factory=asyncio.Event)
    activity: asyncio.Event = field(default_factory=asyncio.Event)
    outcome: str = ""  # "finished", or "failed" with ``error``
    error: str = ""
    last_event: str = ""
    finish_sent: bool = False
    submitted_until: int = 0  # recording-clock bytes
    confirmed_until_byte: int = 0  # provider-confirmed recording-clock bytes
    retired: bool = False  # revoked synchronously on retirement; reader may only end itself
    sentence_pieces: dict[Any, str] = field(default_factory=dict)  # provider sid -> server id
    settled_finals: set[tuple[Any, int, int]] = field(default_factory=set)  # (sid, start, end)
    settled_exact: set[tuple[int, int, str]] = field(default_factory=set)  # (start, end, text)

    def end(self, outcome: str, error: str = "") -> None:
        if not self.ended.is_set():
            self.outcome, self.error = outcome, error
        self.ended.set()


def _parse_in_range_rel_ms(value: Any, max_ms: int) -> int | None:
    """Validate a finite relative ms timestamp strictly within ``[0, max_ms]``."""

    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    if not math.isfinite(value) or value < 0 or value > max_ms:
        return None
    return int(value)


def _validated_words_in_order(
    words: Any, submitted_span_ms: int
) -> tuple[list[dict[str, Any]], int | None]:
    """Validate word timing strictly in ``[0, submitted_span_ms]`` with non-reversed order."""
    if not isinstance(words, list) or not words:
        return [], None
    valid: list[dict[str, Any]] = []
    prev_end: int | None = None
    for word in words:
        if not isinstance(word, dict):
            return [], None
        w_start = _parse_in_range_rel_ms(word.get("begin_time"), submitted_span_ms)
        w_end = _parse_in_range_rel_ms(word.get("end_time"), submitted_span_ms)
        if w_start is None or w_end is None or w_start > w_end:
            return [], None
        if prev_end is not None and w_start < prev_end:
            return [], None
        prev_end = w_end
        valid.append(word)
    return valid, prev_end


def _validated_sentence_end_ms(
    sentence: dict[str, Any],
    origin_ms: int,
    begin_rel: int | None,
    submitted_span_ms: int,
    max_end_ms: int,
    *,
    word_end_rel: int | None = None,
) -> int | None:
    end_rel = _parse_in_range_rel_ms(sentence.get("end_time"), submitted_span_ms)
    if end_rel is not None and begin_rel is not None and end_rel < begin_rel:
        end_rel = None
    sentence_end = min(max_end_ms, origin_ms + end_rel) if end_rel is not None else None
    word_end = min(max_end_ms, origin_ms + word_end_rel) if word_end_rel is not None else None
    if sentence_end is not None and word_end is not None:
        return max(sentence_end, word_end)
    return sentence_end if sentence_end is not None else word_end


class _LiveStream:
    """Qwen's streaming model heard through one live socket, for one client.

    Audio from the client is cut into 100 ms frames and sent to a *task* on the upstream
    socket; a pause (``commit``) or internal VAD rotation finishes the task and the next
    audio starts a new one, so no task sits silent or leaves an unbounded mutable window.
    Audio not yet confirmed by a final sentence is kept (up to ``RETAIN_SECONDS``) so a
    task that fails can be started again where the last final ended. All times sent to
    the client are on the recording clock, in milliseconds.
    """

    def __init__(
        self,
        websocket: WebSocket,
        prepared: tuple[ClientConnection, _Task],
        choice: Choice,
        *,
        sample_rate: int,
        offset_ms: int,
        context: str,
        listen: listen_copy.ListenCopy | None = None,
        check_again: bool = False,
        group_paragraphs: bool = False,
        purpose: Literal["recording", "dictation"] = "recording",
        vocabulary: Sequence[str] = (),
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self.websocket = websocket
        self.listen = listen
        self.check_again = check_again
        self.group_paragraphs = group_paragraphs
        self.purpose = purpose
        self.vocabulary = tuple(vocabulary)
        self.transport = transport
        upstream, task = prepared
        self.up: ClientConnection | None = upstream
        self.choice = choice
        self.model = qwen_live_id(choice.model)
        self.context = context
        self.tag = secrets.token_hex(2)
        self._piece_seq = 0
        self.resampler = (
            Pcm16Resampler(sample_rate, LIVE_RATE) if sample_rate != LIVE_RATE else None
        )
        self.cursor = max(0, offset_ms) * BYTES_PER_MS  # where the next audio should start
        self.client_ack_ms = max(0, offset_ms)
        self.input_clock = _V2InputClock(offset_ms, sample_rate)
        self.chunks: list[_Chunk] = []  # audio no final sentence has covered yet
        self.sent = 0  # how many of ``chunks`` went to the current task
        self.task: _Task | None = task
        self.task_count = task.number
        # Track an audio-bearing task whose loss still awaits replay or commit failure.
        self.interrupted_task: _Task | None = None
        self.failures = 0
        # Single replaceable active tail draft slot preserved across failures/recovery.
        self.active_draft_id: str | None = None
        self.active_draft_text: str = ""
        self.active_draft_start_ms: int = max(0, offset_ms)
        self.active_draft_end_ms: int | None = None
        # Observation boundary of the original task when the active draft was published.
        self.active_draft_observed_end_ms: int | None = None
        self.replay_preserved_text: str = ""
        self.replay_active: bool = False
        self.replay_preserved_start_ms: int = max(0, offset_ms)
        self.replay_preserved_end_ms: int | None = None
        # Conservative upper bound from the original task when the preserved draft was untimed.
        self.replay_preserved_bound_ms: int | None = None
        self.replay_task_number: int = 0
        # Ordered untimed provisional finals keyed by (task.number, raw_sid).
        self.replay_provisional_finals: dict[tuple[int, Any], str] = {}
        # Published finals whose end_ms may exceed contiguous confirmed_until_byte:
        # (emit_start_ms, emit_end_ms, piece_id, normalized_text).
        self.published_beyond_confirmed: list[tuple[int, int, str, str]] = []
        # Buffered replay finals awaiting overlapping coverage of the preserved interval:
        # (raw_sid, emit_start_ms, emit_end_ms, coverage_end_ms, confirmed_byte, spoken, sentences).
        self.replay_pending_finals: list[
            tuple[Any, int, int, int, int, str, list[dict[str, Any]]]
        ] = []
        # Finish each task at the next pending boundary:
        # (byte_offset, until_ms, is_client_commit, deadline).
        self.flush_marks: deque[tuple[int, int, bool, float | None]] = deque()
        # Local Silero VAD state for internal rotation when Qwen withholds sentence_end.
        self._detector: vad.SileroVad | None = None
        self._vad_partial = bytearray()
        self._vad_saw_speech = False
        self._vad_quiet_ms = 0
        self._vad_cursor_byte = max(0, offset_ms) * BYTES_PER_MS
        self._vad_scored_from: int | None = None
        self._vad_scored_until: int | None = None
        self._vad_silent_from: int | None = None
        self._vad_silent_until: int | None = None
        self._vad_epoch = 0
        self._vad_needs_reset = False
        self._vad_lock = asyncio.Lock()
        self.wake = asyncio.Event()
        self.send_lock = asyncio.Lock()
        self.reader: asyncio.Task[None] | None = None
        self.retiring: dict[asyncio.Task[None], _Task] = {}
        self.gone = False

    @property
    def _task_end_timeout(self) -> float:
        if self.purpose == "dictation":
            return min(TASK_END_TIMEOUT, DICTATION_TASK_END_TIMEOUT)
        return TASK_END_TIMEOUT

    @property
    def _task_end_max(self) -> float:
        if self.purpose == "dictation":
            return min(
                max(self._task_end_timeout, 0.0) * TASK_END_MAX_MULTIPLIER,
                DICTATION_TOTAL_FINISH_BUDGET,
            )
        return max(TASK_END_TIMEOUT, 0.0) * TASK_END_MAX_MULTIPLIER

    @property
    def _upload_timeout(self) -> float:
        if self.purpose == "dictation":
            return min(FINISH_UPLOAD_TIMEOUT, DICTATION_FINISH_UPLOAD_TIMEOUT)
        return FINISH_UPLOAD_TIMEOUT

    def _next_piece_id(self) -> str:
        self._piece_seq += 1
        return f"{self.tag}-{self._piece_seq}"

    def _clear_replay_guard(self) -> None:
        self.replay_preserved_text = ""
        self.replay_active = False
        self.replay_preserved_start_ms = self.client_ack_ms
        self.replay_preserved_end_ms = None
        self.replay_preserved_bound_ms = None
        self.replay_task_number = 0
        self.replay_provisional_finals.clear()
        self.replay_pending_finals.clear()

    def _record_published_final(
        self, start_ms: int, end_ms: int, piece_id: str, text: str
    ) -> None:
        norm = _normalize_spacing(text)
        if not norm:
            return
        if not any(
            s == start_ms and e == end_ms and t == norm
            for s, e, _, t in self.published_beyond_confirmed
        ):
            self.published_beyond_confirmed.append((start_ms, end_ms, piece_id, norm))

    def _is_already_published(self, start_ms: int, end_ms: int, text: str) -> bool:
        norm = _normalize_spacing(text)
        return bool(norm) and any(
            s == start_ms and e == end_ms and t == norm
            for s, e, _, t in self.published_beyond_confirmed
        )

    def _prune_published_beyond_confirmed(self, confirmed_byte: int) -> None:
        self.published_beyond_confirmed = [
            entry
            for entry in self.published_beyond_confirmed
            if entry[1] * BYTES_PER_MS > confirmed_byte
        ]

    def _clear_active_draft(self) -> None:
        self.active_draft_id = None
        self.active_draft_text = ""
        self.active_draft_start_ms = self.client_ack_ms
        self.active_draft_end_ms = None
        self.active_draft_observed_end_ms = None
        self._clear_replay_guard()

    def _replay_target_end_ms(self) -> int | None:
        if self.replay_preserved_end_ms is not None:
            return self.replay_preserved_end_ms
        return self.replay_preserved_bound_ms

    def _replay_buffer_covered(self) -> bool:
        target_end = self._replay_target_end_ms()
        if target_end is None or not self.replay_pending_finals:
            return False
        # Merge intervals continuously from preserved_start (allowing tiny shifted-start
        # slack) so a suffix-only final or endpoint touch cannot close the whole draft.
        if target_end == self.replay_preserved_start_ms:
            return any(
                item[1] <= target_end and item[3] >= target_end
                for item in self.replay_pending_finals
            )
        intervals = sorted(
            (item[1], item[3])
            for item in self.replay_pending_finals
            if item[1] < target_end and item[3] > self.replay_preserved_start_ms
        )
        if not intervals or intervals[0][0] > self.replay_preserved_start_ms + 50:
            return False
        frontier = intervals[0][1]
        for i_start, i_end in intervals[1:]:
            if i_start > frontier + 150:
                break
            frontier = max(frontier, i_end)
        return frontier >= target_end

    def _retire_piece_mappings(self, task: _Task, piece_id: str, keep_sid: Any = None) -> None:
        for sid, mapped in list(task.sentence_pieces.items()):
            if mapped == piece_id and sid != keep_sid:
                task.sentence_pieces.pop(sid, None)

    async def _flush_replay_pending(self, task: _Task) -> None:
        preserved_id = self.active_draft_id or self._next_piece_id()
        target_end = self._replay_target_end_ms()
        pending = sorted(self.replay_pending_finals, key=lambda item: (item[1], item[3]))
        self._retire_piece_mappings(task, preserved_id)
        self._clear_active_draft()
        await self._emit_buffered_finals(
            task, pending, first_piece_id=preserved_id, contiguous_end=target_end
        )

    async def _emit_buffered_finals(
        self,
        task: _Task,
        pending: list[tuple[Any, int, int, int, int, str, list[dict[str, Any]]]],
        *,
        first_piece_id: str | None = None,
        contiguous_end: int | None = None,
    ) -> None:
        events: list[dict[str, Any]] = []
        max_confirmed = 0
        max_end = 0
        for idx, (
            raw_sid, emit_start_ms, emit_end_ms, cov_end_ms, confirmed_byte, spoken, sentences
        ) in enumerate(pending):
            if (
                self._is_duplicate_final(task, raw_sid, emit_start_ms, emit_end_ms, spoken)
                or self._is_already_published(emit_start_ms, emit_end_ms, spoken)
            ):
                continue
            piece_id = first_piece_id if idx == 0 and first_piece_id else self._next_piece_id()
            self._record_settled(task, raw_sid, emit_start_ms, emit_end_ms, spoken)
            self._record_published_final(emit_start_ms, emit_end_ms, piece_id, spoken)
            if contiguous_end is None or emit_start_ms <= contiguous_end:
                max_confirmed = max(max_confirmed, confirmed_byte)
                contiguous_end = max(contiguous_end or 0, cov_end_ms)
            max_end = max(max_end, emit_end_ms)
            events.append(_piece_event(piece_id, emit_start_ms, emit_end_ms, spoken, sentences))
        if max_confirmed:
            task.confirmed_until_byte = max(task.confirmed_until_byte, max_confirmed)
            self._confirm_until_byte(max_confirmed)
            self._prune_published_beyond_confirmed(task.confirmed_until_byte)
        self.failures = 0
        self._disarm_vad_rotation()
        for event in events:
            await self.send(event)
        if max_end and not self.gone:
            self.client_ack_ms = max(self.client_ack_ms, max_end)

    def _active_finish_deadline(self) -> float | None:
        if self.flush_marks and self.flush_marks[0][3] is not None:
            return self.flush_marks[0][3]
        if self.purpose == "dictation":
            return asyncio.get_running_loop().time() + self._task_end_max
        return None

    def _clear_vad_silence(self) -> None:
        self._vad_scored_from = None
        self._vad_scored_until = None
        self._vad_silent_from = None
        self._vad_silent_until = None

    def _disarm_vad_rotation(self) -> None:
        self._vad_saw_speech = False
        self._vad_quiet_ms = 0

    def _reset_vad_state(self) -> None:
        self._vad_partial.clear()
        self._disarm_vad_rotation()
        self._clear_vad_silence()
        self._vad_epoch += 1
        self._vad_needs_reset = True

    def _tail_confirmed_silent(self, confirmed_until_byte: int, boundary: int) -> bool:
        """True only when local VAD contiguously scored pure silence through ``boundary``."""

        if self._detector is None:
            return False
        if self._vad_silent_from is None or self._vad_silent_until is None:
            return False
        return (
            self._vad_silent_from <= confirmed_until_byte
            and self._vad_silent_until >= boundary
        )

    def _resolve_piece_id(self, task: _Task, raw_sid: Any, *, is_final: bool) -> str:
        if raw_sid is not None and raw_sid in task.sentence_pieces:
            piece_id = task.sentence_pieces[raw_sid]
            if is_final:
                task.sentence_pieces.pop(raw_sid, None)
            return piece_id
        # Reuse the visible active draft slot when resuming from a prior task or when
        # the provider omitted sentence_id, unless another sid on this task owns it.
        active_owned_by_other = (
            self.active_draft_id is not None
            and raw_sid is not None
            and self.active_draft_id in task.sentence_pieces.values()
        )
        if self.active_draft_id is not None and not active_owned_by_other:
            piece_id = self.active_draft_id
        else:
            piece_id = self._next_piece_id()
        if not is_final and raw_sid is not None:
            task.sentence_pieces[raw_sid] = piece_id
        return piece_id

    async def _feed_vad(self, pcm: bytes, pcm_start_byte: int) -> None:
        detector = self._detector
        if detector is None or not pcm:
            return
        if not self._vad_partial:
            self._vad_cursor_byte = pcm_start_byte
        partial_start_byte = self._vad_cursor_byte
        self._vad_partial.extend(pcm)
        frames: list[tuple[int, int, bytes]] = []
        frame_offset = 0
        while len(self._vad_partial) >= vad.FRAME_BYTES:
            start_b = partial_start_byte + frame_offset
            chunk = bytes(self._vad_partial[: vad.FRAME_BYTES])
            frames.append((start_b, start_b + vad.FRAME_BYTES, chunk))
            del self._vad_partial[: vad.FRAME_BYTES]
            frame_offset += vad.FRAME_BYTES
        if not frames:
            return

        epoch = self._vad_epoch

        async with self._vad_lock:
            needs_reset = self._vad_needs_reset
            self._vad_needs_reset = False

            def score_frames() -> list[float]:
                if needs_reset:
                    reset = getattr(detector, "reset", None)
                    if callable(reset):
                        reset()
                return [detector(frame) for _, _, frame in frames]

            probs = await asyncio.to_thread(score_frames)

        # Discard stale scores if reset() ran while scoring off-loop.
        if epoch != self._vad_epoch:
            self._clear_vad_silence()
            return
        for (frame_start, frame_end, _), prob in zip(frames, probs, strict=True):
            if self._vad_scored_until is not None and frame_start != self._vad_scored_until:
                self._clear_vad_silence()
            if self._vad_scored_from is None:
                self._vad_scored_from = frame_start
            self._vad_scored_until = frame_end
            self._vad_cursor_byte = frame_end
            if prob >= VAD_THRESHOLD:
                self._vad_saw_speech = True
                self._vad_quiet_ms = 0
                self._vad_silent_from = None
                self._vad_silent_until = None
            elif prob < VAD_NEGATIVE:
                if self._vad_silent_from is None or self._vad_silent_until != frame_start:
                    self._vad_silent_from = frame_start
                self._vad_silent_until = frame_end
                if self._vad_saw_speech:
                    self._vad_quiet_ms += vad.FRAME_MS
            else:
                # Hysteresis band: treat as continuing speech; require consecutive quiet frames.
                self._vad_quiet_ms = 0
                self._vad_silent_from = None
                self._vad_silent_until = None
            if self._vad_saw_speech and self._vad_quiet_ms >= ROTATION_SILENCE_MS:
                task = self.task
                if (
                    task is not None
                    and not task.retired
                    and task.start_byte is not None
                    and (
                        self.active_draft_id is not None
                        or self.cursor > max(task.start_byte, task.confirmed_until_byte)
                    )
                ):
                    self._schedule_rotation(self.cursor)
                    return
                self._disarm_vad_rotation()

    def _schedule_rotation(self, boundary: int) -> None:
        """Insert an internal rotation fence ahead of any later client commit mark."""

        new_mark = (boundary, boundary // BYTES_PER_MS, False, None)
        for existing_boundary, _, is_client, _ in self.flush_marks:
            if not is_client and existing_boundary == boundary:
                return
        marks = list(self.flush_marks)
        inserted = False
        for idx, (existing_boundary, _, is_client, _) in enumerate(marks):
            if existing_boundary > boundary or (existing_boundary == boundary and is_client):
                marks.insert(idx, new_mark)
                inserted = True
                break
        if not inserted:
            marks.append(new_mark)
        self.flush_marks = deque(marks)
        self._disarm_vad_rotation()
        self.wake.set()

    # Talking to the client ----------------------------------------------------

    async def send(self, payload: dict[str, Any]) -> None:
        if self.gone:
            return
        try:
            async with self.send_lock:
                await self.websocket.send_json(payload)
        except (RuntimeError, WebSocketDisconnect):
            self.gone = True

    async def gap(self, start_byte: int, end_byte: int, reason: str) -> None:
        start_ms, end_ms = start_byte // BYTES_PER_MS, end_byte // BYTES_PER_MS
        if end_ms > start_ms:
            await self.send(_gap_event(start_ms, end_ms, reason))

    async def run(self, frames: _ClientFrames) -> None:
        ready: dict[str, Any] = {
            "type": "service.ready",
            "provider": self.choice.kind,
            "model": self.choice.model,
            "stream": True,
            "local": False,
            "diarize": False,
            "live": "stream",
            "protocol": 2,
            "check_again": self.check_again,
            "group_paragraphs": self.group_paragraphs,
        }
        worker = None
        try:
            self._detector = await asyncio.to_thread(vad.new_detector)
            await self.send(ready)
            assert self.up is not None and self.task is not None
            self._attach(self.up, self.task)
            worker = asyncio.create_task(self._work())
            async for message in frames:
                try:
                    payload = json.loads(message)
                except json.JSONDecodeError:
                    continue
                await self._on_client(payload)
        finally:
            self.gone = True
            if worker is not None:
                await _cancel_tasks(worker)
            retiring = tuple(self.retiring.items())
            for _, task in retiring:
                task.end("failed", "the client disconnected")
            await self._close_upstream()
            if retiring:
                with CancelScope(shield=True):
                    await asyncio.gather(*(job for job, _ in retiring))

    # Audio in -----------------------------------------------------------------

    async def _on_client(self, payload: dict[str, Any]) -> None:
        kind = payload.get("type")
        if kind == "input_audio_buffer.append":
            await self._append(payload)
        elif kind == "input_audio_buffer.commit":
            self._commit(self.input_clock.until_ms)
        elif kind == "input_audio_buffer.clear":
            del self.chunks[self.sent :]

    async def _append(self, payload: dict[str, Any]) -> None:
        encoded = payload.get("audio")
        if not isinstance(encoded, str):
            return
        try:
            pcm = base64.b64decode(encoded, validate=True)
        except (binascii.Error, ValueError):
            return
        if not pcm:
            return
        until_ms = self.input_clock.until_ms
        pcm, start_ms = self.input_clock.append(pcm, payload.get("offset_ms"))
        if start_ms is not None:
            self._reset_vad_state()
            if start_ms > until_ms:
                await self.send(_gap_event(until_ms, start_ms, "missing"))
                if self.chunks or (self.task is not None and self.task.start_byte is not None):
                    # Discontinuity fence is internal: only client commit emits transcript.flushed.
                    self._schedule_rotation(self.cursor)
            self.cursor = start_ms * BYTES_PER_MS
            self._vad_cursor_byte = self.cursor
            if self.resampler is not None:
                self.resampler = Pcm16Resampler(self.input_clock.sample_rate, LIVE_RATE)
        if not pcm:
            return
        if self.resampler is not None:
            pcm = self.resampler.feed(pcm)
        pcm = pcm[: len(pcm) - len(pcm) % 2]
        start = self.cursor
        if not pcm:
            return
        if self.listen is not None:
            self.listen.write(start, pcm)
        for position in range(0, len(pcm), FRAME_BYTES):
            frame = pcm[position : position + FRAME_BYTES]
            self.chunks.append(_Chunk(start + position, frame))
        self.cursor = start + len(pcm)
        await self._trim_queue()
        self.wake.set()
        await self._feed_vad(pcm, start)

    def _commit(self, until_ms: int) -> None:
        """The client paused or stopped: finish the task once everything so far is sent."""

        self._disarm_vad_rotation()
        deadline = (
            asyncio.get_running_loop().time() + DICTATION_TOTAL_FINISH_BUDGET
            if self.purpose == "dictation"
            else None
        )
        self.flush_marks.append((self.cursor, until_ms, True, deadline))
        self.wake.set()

    async def _flush(self) -> None:
        while self.flush_marks:
            boundary, until_ms, is_client_commit, _deadline = self.flush_marks[0]
            if self.chunks and self.chunks[0].start < boundary:
                break  # There is still audio to send (or replay) for this commit.
            interrupted = self.interrupted_task
            if (
                is_client_commit
                and interrupted is not None
                and interrupted.submitted_until <= boundary
            ):
                raise _Fatal(
                    "finish_unconfirmed", "Qwen ended before the audio could be confirmed."
                )
            self.flush_marks.popleft()
            if is_client_commit:
                await self.send(_flushed_event(until_ms))
                if not self.gone:
                    self.client_ack_ms = max(self.client_ack_ms, until_ms)

    def _remove_front(self, count: int) -> None:
        del self.chunks[:count]
        self.sent = max(0, self.sent - count)

    async def _trim_queue(self) -> None:
        limit = int(RETAIN_SECONDS * 1000) * BYTES_PER_MS
        # Audio already sent but not confirmed: keep the newest part only.
        while self.sent and sum(len(c.data) for c in self.chunks[: self.sent]) > limit:
            self._remove_front(1)
        # Audio waiting for a task: past the limit the oldest is lost, and the client is told.
        lost_start: int | None = None
        lost_end = 0
        while sum(len(c.data) for c in self.chunks[self.sent :]) > limit:
            chunk = self.chunks.pop(self.sent)
            lost_start = chunk.start if lost_start is None else lost_start
            lost_end = chunk.end
        if lost_start is not None:
            await self.gap(lost_start, lost_end, "connection")

    def _confirm_until_byte(self, end_byte: int) -> None:
        """A final sentence covered through ``end_byte``: audio before it need not be kept."""

        count = 0
        while count < self.sent and self.chunks[count].end <= end_byte:
            count += 1
        if count:
            self._remove_front(count)

    # The upstream socket ------------------------------------------------------

    def _attach(self, upstream: ClientConnection, task: _Task) -> None:
        assert self.reader is None
        self.reader = asyncio.create_task(self._read(upstream, task))

    async def _stop_reader(self) -> None:
        if self.reader is not None:
            await _cancel_tasks(self.reader)
            self.reader = None

    async def _close_upstream(self) -> None:
        await self._stop_reader()
        if self.up is not None:
            await _close_live_socket(self.up)
            self.up = None

    def _retire_unused(self, upstream: ClientConnection, task: _Task) -> None:
        reader = self.reader
        assert reader is not None
        task.retired = True
        self.reader = self.task = self.up = None
        job = asyncio.create_task(self._finish_unused(upstream, task, reader))
        self.retiring[job] = task
        job.add_done_callback(self.retiring.pop)

    @staticmethod
    async def _finish_unused(
        upstream: ClientConnection, task: _Task, reader: asyncio.Task[None]
    ) -> None:
        try:
            if not task.ended.is_set():
                task.finish_sent = True
                with suppress(OSError, WebSocketException):
                    async with asyncio.timeout(TASK_END_TIMEOUT):
                        await upstream.send(finish_task_message(task.id))
                        await task.ended.wait()
        finally:
            await _cancel_tasks(reader)
            await _close_live_socket(upstream)

    async def _read(self, upstream: ClientConnection, task: _Task) -> None:
        reason = "the connection closed"
        try:
            async for message in upstream:
                await self._on_upstream(task, message)
                if task.ended.is_set():
                    return
        except ConnectionClosed as error:
            reason = f"the connection closed ({error})"
        except Exception as error:  # noqa: BLE001
            reason = f"the connection failed ({error})"
        task.end("failed", reason)
        self.wake.set()

    async def _on_upstream(self, task: _Task, message: str | bytes) -> None:
        parsed = _parse_event(message)
        if parsed is None:
            return
        header, data = parsed
        event = str(header.get("event") or "")
        if not _matches_task(header, task.id):
            if event in ("task-finished", "task-failed"):
                logger.warning(
                    "Ignoring %s for task %s while waiting on %s",
                    event,
                    header.get("task_id"),
                    task.id,
                )
            return
        if event:
            task.last_event = event
        if event == "task-finished":
            if task.finish_sent:
                task.end("finished")
            else:
                task.end("failed", "the task ended on its own")
            if not task.retired and self.task is task:
                self.wake.set()
        elif event == "task-failed":
            task.end("failed", _task_error(header))
            if not task.retired and self.task is task:
                self.wake.set()
        elif (
            event == "result-generated"
            and task.start_byte is not None
            and not task.retired
            and self.task is task
        ):
            output = (data.get("payload") or {}).get("output") or {}
            sentence = output.get("sentence") or {}
            if sentence and not sentence.get("heartbeat"):
                task.activity.set()
                await self._on_result(task, sentence)
        elif event and event not in ("task-started", "result-generated"):
            logger.warning("Ignoring unexpected Qwen event %r for task %s", event, task.id)

    @staticmethod
    def _is_duplicate_final(
        task: _Task, raw_sid: Any, start_ms: int, end_ms: int, text: str
    ) -> bool:
        if raw_sid is not None and (raw_sid, start_ms, end_ms) in task.settled_finals:
            return True
        norm = _normalize_spacing(text)
        return bool(norm) and (start_ms, end_ms, norm) in task.settled_exact

    @staticmethod
    def _record_settled(
        task: _Task, raw_sid: Any, start_ms: int, end_ms: int, text: str
    ) -> None:
        if raw_sid is not None:
            task.settled_finals.add((raw_sid, start_ms, end_ms))
        norm = _normalize_spacing(text)
        if norm:
            task.settled_exact.add((start_ms, end_ms, norm))

    async def _on_result(self, task: _Task, sentence: dict[str, Any]) -> None:
        if task.retired or self.task is not task or task.start_byte is None:
            return
        origin_ms = task.start_byte // BYTES_PER_MS
        submitted_end_ms = task.submitted_until // BYTES_PER_MS
        submitted_span_ms = max(0, (task.submitted_until - task.start_byte) // BYTES_PER_MS)
        text = str(sentence.get("text") or "")
        raw_sid = sentence.get("sentence_id")
        begin_rel = _parse_rel_ms(sentence.get("begin_time"), submitted_span_ms)
        start_ms = origin_ms + (begin_rel if begin_rel is not None else 0)
        if not sentence.get("sentence_end"):
            if not text.strip():
                return
            # During replay, keep shifted-start partials bound to active_draft_id.
            if (
                not self.replay_active
                and self.active_draft_id is not None
                and raw_sid is not None
                and raw_sid not in task.sentence_pieces
                and (
                    self.active_draft_id in task.sentence_pieces.values()
                    or start_ms > self.active_draft_start_ms
                )
            ):
                stale_id = self.active_draft_id
                await self._promote_active_draft(
                    min(task.submitted_until, max(task.start_byte, start_ms * BYTES_PER_MS)),
                    task=task,
                )
                if task.retired or self.task is not task:
                    return
                for sid, mapped in list(task.sentence_pieces.items()):
                    if mapped == stale_id:
                        task.sentence_pieces.pop(sid, None)
            valid_words, word_end_rel = _validated_words_in_order(
                sentence.get("words"), submitted_span_ms
            )
            partial_end_ms = _validated_sentence_end_ms(
                sentence,
                origin_ms,
                begin_rel,
                submitted_span_ms,
                submitted_end_ms,
                word_end_rel=word_end_rel,
            )
            # Resolve replay coverage BEFORE mutating task.sentence_pieces so a suppressed
            # early or disjoint partial can never claim active_draft_id.
            if self.replay_active and self.active_draft_id is not None:
                owned_by_other = (
                    raw_sid is not None
                    and raw_sid not in task.sentence_pieces
                    and self.active_draft_id in task.sentence_pieces.values()
                )
                if not owned_by_other:
                    target_end = self._replay_target_end_ms()
                    positive_overlap = (
                        partial_end_ms is not None
                        and self.replay_preserved_end_ms is not None
                        and start_ms < self.replay_preserved_end_ms
                        and partial_end_ms >= self.replay_preserved_end_ms
                    )
                    if (
                        task.number <= self.replay_task_number
                        or self.replay_pending_finals
                        or target_end is None
                        or not positive_overlap
                    ):
                        return
                    self._retire_piece_mappings(task, self.active_draft_id, keep_sid=raw_sid)
                    self._clear_replay_guard()
            piece_id = self._resolve_piece_id(task, raw_sid, is_final=False)
            if self.active_draft_id is None or self.active_draft_id == piece_id:
                self.active_draft_id = piece_id
                self.active_draft_text = text
                self.active_draft_start_ms = start_ms
                self.active_draft_end_ms = partial_end_ms
                self.active_draft_observed_end_ms = submitted_end_ms
            await self.send(_piece_event(piece_id, start_ms, None, text))
            return
        valid_words, word_end_rel = _validated_words_in_order(
            sentence.get("words"), submitted_span_ms
        )
        validated_end_ms = _validated_sentence_end_ms(
            sentence,
            origin_ms,
            begin_rel,
            submitted_span_ms,
            submitted_end_ms,
            word_end_rel=word_end_rel,
        )
        end_rel = _parse_in_range_rel_ms(sentence.get("end_time"), submitted_span_ms)
        if end_rel is not None and begin_rel is not None and end_rel < begin_rel:
            end_rel = None
        # Derive display span once: prefer validated in-range sentence/word end.
        if validated_end_ms is not None:
            display_end_ms = validated_end_ms
        else:
            fallback_rel = begin_rel if begin_rel is not None else 0
            display_end_ms = min(submitted_end_ms, origin_ms + fallback_rel)
            if text.strip() and display_end_ms <= start_ms:
                display_end_ms = max(start_ms + 1, submitted_end_ms)
        sentences = _sentences_with_fallback(
            valid_words,
            text,
            start_ms,
            display_end_ms,
            origin_ms,
            max_end_ms=submitted_end_ms,
        )
        candidate_text = (
            join_sentences_text([item["text"] for item in sentences]) if sentences else ""
        )
        emit_start_ms = sentences[0]["start_ms"] if sentences else start_ms
        emit_end_ms = sentences[-1]["end_ms"] if sentences else display_end_ms
        if (
            self._is_duplicate_final(task, raw_sid, emit_start_ms, emit_end_ms, candidate_text)
            or self._is_already_published(emit_start_ms, emit_end_ms, candidate_text)
        ):
            return
        validated_end_rel_ms = (
            max(0, validated_end_ms - origin_ms) if validated_end_ms is not None else None
        )
        confirmed_byte = (
            min(task.submitted_until, task.start_byte + validated_end_rel_ms * BYTES_PER_MS)
            if validated_end_rel_ms is not None
            else task.start_byte
        )
        # During replay, keep untimed/partial/disjoint finals provisional and buffer split
        # finals until contiguous validated timing covers the preserved draft extent.
        if self.replay_active and self.active_draft_id is not None:
            if task.number <= self.replay_task_number:
                return
            target_end = self._replay_target_end_ms()
            if not sentences:
                if (
                    target_end is None
                    or validated_end_ms is None
                    or validated_end_ms < target_end
                ):
                    return
                if self._replay_buffer_covered():
                    await self._flush_replay_pending(task)
                    return
                disjoint = sorted(
                    (item for item in self.replay_pending_finals if item[1] >= target_end),
                    key=lambda item: (item[1], item[3]),
                )
                if self.active_draft_text.strip() or self.replay_preserved_text.strip():
                    await self._promote_active_draft(confirmed_byte, task=task, raw_sid=raw_sid)
                    if task.retired or self.task is not task:
                        return
                    task.confirmed_until_byte = max(task.confirmed_until_byte, confirmed_byte)
                    self._confirm_until_byte(confirmed_byte)
                    self._prune_published_beyond_confirmed(task.confirmed_until_byte)
                    self._disarm_vad_rotation()
                else:
                    self._clear_active_draft()
                if disjoint:
                    await self._emit_buffered_finals(
                        task, disjoint, contiguous_end=validated_end_ms
                    )
                return
            if target_end is None or validated_end_ms is None:
                # Retain untimed replay finals per (task.number, raw_sid) for terminal settlement.
                if candidate_text.strip():
                    self.replay_provisional_finals[(task.number, raw_sid)] = candidate_text.strip()
                return
            spoken = candidate_text
            norm_spoken = _normalize_spacing(spoken)
            already_buffered = any(
                b_start == emit_start_ms
                and b_cov == validated_end_ms
                and _normalize_spacing(b_text) == norm_spoken
                for _, b_start, _, b_cov, _, b_text, _ in self.replay_pending_finals
            )
            if not already_buffered:
                self.replay_pending_finals.append(
                    (
                        raw_sid,
                        emit_start_ms,
                        emit_end_ms,
                        validated_end_ms,
                        confirmed_byte,
                        spoken,
                        sentences,
                    )
                )
            if self._replay_buffer_covered():
                await self._flush_replay_pending(task)
            return
        # If this final belongs to a newer sentence confirming past an older unfinalized draft,
        # seal the superseded draft first so it never stays stuck as active_draft_id.
        if (
            self.active_draft_id is not None
            and raw_sid is not None
            and raw_sid not in task.sentence_pieces
            and self.active_draft_id in task.sentence_pieces.values()
        ):
            stale_id = self.active_draft_id
            await self._promote_active_draft(
                min(task.submitted_until, max(task.start_byte, emit_start_ms * BYTES_PER_MS)),
                task=task,
            )
            if task.retired or self.task is not task:
                return
            self._retire_piece_mappings(task, stale_id)
        has_draft_for_sentence = raw_sid is not None and raw_sid in task.sentence_pieces
        piece_id = self._resolve_piece_id(task, raw_sid, is_final=True)
        if not sentences:
            # Empty sentence_end: seal any active readable draft and clear mapping together
            # so a dangling active_draft_id can never be hijacked by a later sentence.
            if (has_draft_for_sentence or raw_sid is None) and self.active_draft_id == piece_id:
                if self.active_draft_text.strip() or self.replay_preserved_text.strip():
                    await self._promote_active_draft(confirmed_byte, task=task, raw_sid=raw_sid)
                    if task.retired or self.task is not task:
                        return
                    if validated_end_rel_ms is not None:
                        task.confirmed_until_byte = max(task.confirmed_until_byte, confirmed_byte)
                        self._confirm_until_byte(confirmed_byte)
                    self._disarm_vad_rotation()
                else:
                    self._clear_active_draft()
            elif (
                not has_draft_for_sentence
                and not self.active_draft_id
                and validated_end_rel_ms is not None
            ):
                task.confirmed_until_byte = max(task.confirmed_until_byte, confirmed_byte)
                self._confirm_until_byte(confirmed_byte)
            return
        spoken = candidate_text
        if (
            self._is_duplicate_final(task, raw_sid, emit_start_ms, emit_end_ms, spoken)
            or self._is_already_published(emit_start_ms, emit_end_ms, spoken)
        ):
            return
        self._record_settled(task, raw_sid, emit_start_ms, emit_end_ms, spoken)
        self._record_published_final(emit_start_ms, emit_end_ms, piece_id, spoken)
        task.confirmed_until_byte = max(task.confirmed_until_byte, confirmed_byte)
        self.failures = 0
        self._confirm_until_byte(confirmed_byte)
        self._prune_published_beyond_confirmed(task.confirmed_until_byte)
        self._disarm_vad_rotation()
        if self.active_draft_id == piece_id:
            self._clear_active_draft()
        await self.send(_piece_event(piece_id, emit_start_ms, emit_end_ms, spoken, sentences))
        if not self.gone:
            self.client_ack_ms = max(self.client_ack_ms, emit_end_ms)

    # Keeping a task going -----------------------------------------------------

    async def _work(self) -> None:
        try:
            while True:
                await self.wake.wait()
                self.wake.clear()
                await self._drain()
        except _Fatal as error:
            try:
                await self.send(
                    {"type": "service.error", "code": error.code, "message": error.message}
                )
                with suppress(RuntimeError, WebSocketDisconnect):
                    await self.websocket.close(code=1011)
            finally:
                self.gone = True
                await self._close_upstream()

    async def _drain(self) -> None:
        while True:
            task = self.task
            if task is not None and task.ended.is_set():
                await self._settle(task, deadline=self._active_finish_deadline())
                continue
            if task is None:
                await self._flush()
                if not self.chunks:
                    return
                await self._start_task()
                continue
            upstream = self.up
            assert upstream is not None
            try:
                max_unresolved_bytes = ROTATION_MAX_UNRESOLVED_MS * BYTES_PER_MS
                while (
                    not task.ended.is_set()
                    and not task.finish_sent
                    and self.sent < len(self.chunks)
                ):
                    chunk = self.chunks[self.sent]
                    if self.flush_marks and chunk.start >= self.flush_marks[0][0]:
                        break
                    if task.start_byte is not None:
                        unresolved_from = max(task.start_byte, task.confirmed_until_byte)
                        cap_byte = unresolved_from + max_unresolved_bytes
                        if chunk.start > unresolved_from and chunk.start >= cap_byte:
                            self._schedule_rotation(chunk.start)
                            break
                        if chunk.start < cap_byte < chunk.end:
                            split_at = (cap_byte - chunk.start) & ~1
                            if split_at >= 2 and split_at < len(chunk.data):
                                first_half = _Chunk(chunk.start, chunk.data[:split_at])
                                second_half = _Chunk(
                                    chunk.start + split_at, chunk.data[split_at:]
                                )
                                self.chunks[self.sent] = first_half
                                self.chunks.insert(self.sent + 1, second_half)
                                self._schedule_rotation(first_half.end)
                                chunk = first_half
                    if task.start_byte is None:
                        # The provider may receive this frame before send() returns.
                        task.start_byte = chunk.start
                        task.confirmed_until_byte = chunk.start
                        self.interrupted_task = None
                    task.submitted_until = chunk.end
                    self.sent += 1
                    await asyncio.wait_for(upstream.send(chunk.data), SEND_TIMEOUT)
                if self.flush_marks and not task.finish_sent and not task.ended.is_set():
                    if task.start_byte is None:
                        self._retire_unused(upstream, task)
                        continue
                    boundary, _, is_client_commit, _deadline = self.flush_marks[0]
                    confirmed_until = max(task.start_byte, task.confirmed_until_byte)
                    remaining = max(0, boundary - confirmed_until)
                    if (
                        is_client_commit
                        and self.purpose == "dictation"
                        and not self.active_draft_id
                        and (
                            remaining <= 0
                            or (
                                remaining <= IMMEDIATE_FINISH_TAIL_BYTES
                                and self._tail_confirmed_silent(confirmed_until, boundary)
                            )
                        )
                    ):
                        # Exact coverage or VAD-confirmed silent tail with no open draft.
                        self._retire_unused(upstream, task)
                        self.interrupted_task = None
                        self._remove_front(self.sent)
                        continue
                    task.finish_sent = True
                    await asyncio.wait_for(
                        upstream.send(finish_task_message(task.id)), SEND_TIMEOUT
                    )
            except TimeoutError:
                task.end("failed", f"Qwen stopped receiving for {SEND_TIMEOUT:g} seconds")
                await self._close_upstream()
            except (OSError, WebSocketException) as error:
                task.end("failed", f"the connection closed ({error})")
                await self._close_upstream()
            if task.finish_sent and not task.ended.is_set():
                loop = asyncio.get_running_loop()
                mark_deadline = self.flush_marks[0][3] if self.flush_marks else None
                finish_deadline = (
                    mark_deadline if mark_deadline is not None else loop.time() + self._task_end_max
                )
                if not await self._wait_task_end(task, deadline=finish_deadline):
                    task.retired = True
                    await self._close_upstream()
                    if task.ended.is_set() and task.outcome == "finished":
                        await self._settle(task, deadline=finish_deadline)
                        continue
                    self.task = None
                    boundary, _, _is_client_commit, _ = self.flush_marks[0]
                    effective_boundary = min(boundary, task.submitted_until)
                    logger.warning(
                        "Qwen did not confirm finish-task for task %s within %gs "
                        "(submitted=%dB, confirmed=%dB, active_draft=%s, last_event=%s)",
                        task.id,
                        self._task_end_timeout,
                        task.submitted_until - (task.start_byte or 0),
                        max(0, task.confirmed_until_byte - (task.start_byte or 0)),
                        bool(self.active_draft_id),
                        task.last_event or "none",
                    )
                    upload_budget = (
                        min(self._upload_timeout, max(0.0, finish_deadline - loop.time()))
                        if self.purpose == "dictation"
                        else self._upload_timeout
                    )
                    if await self._recover_finish_via_upload(
                        task, effective_boundary, timeout=upload_budget
                    ):
                        continue
                    if self.active_draft_text.strip() or self.replay_preserved_text.strip():
                        await self._promote_active_draft(effective_boundary, task=task)
                        self.failures = 0
                        self._remove_front(self.sent)
                        continue
                    raise _Fatal(
                        "finish_unconfirmed",
                        f"Qwen did not confirm finish within {self._task_end_timeout:g} s.",
                    ) from None
                continue
            if not task.ended.is_set():
                return

    async def _wait_task_end(self, task: _Task, *, deadline: float | None = None) -> bool:
        """Wait for ``task`` to end; each non-heartbeat result resets the idle window."""

        loop = asyncio.get_running_loop()
        idle_window = self._task_end_timeout
        end_deadline = deadline if deadline is not None else loop.time() + self._task_end_max
        while not task.ended.is_set():
            remaining = end_deadline - loop.time()
            if remaining <= 0:
                return False
            task.activity.clear()
            ended = asyncio.create_task(task.ended.wait())
            activity = asyncio.create_task(task.activity.wait())
            try:
                await asyncio.wait(
                    (ended, activity),
                    timeout=min(idle_window, remaining),
                    return_when=asyncio.FIRST_COMPLETED,
                )
            finally:
                await _cancel_tasks(ended, activity)
            if task.ended.is_set():
                return True
            if not task.activity.is_set():
                return False
        return True

    async def _promote_active_draft(
        self, boundary: int, *, task: _Task | None = None, raw_sid: Any = None
    ) -> None:
        """Finalize the visible tail draft in place instead of hanging or wiping text."""

        text = (
            join_sentences_text(list(self.replay_provisional_finals.values()))
            if self.replay_active and self.replay_provisional_finals
            else (
                self.replay_preserved_text
                if self.replay_active and self.replay_preserved_text.strip()
                else self.active_draft_text
            )
        ).strip()
        if not text:
            self._clear_active_draft()
            return
        piece_id = self.active_draft_id or self._next_piece_id()
        start_ms = self.active_draft_start_ms
        end_ms = max(start_ms + 1, boundary // BYTES_PER_MS)
        sentences = [{"start_ms": start_ms, "end_ms": end_ms, "text": text}]
        if task is not None:
            self._record_settled(task, raw_sid, start_ms, end_ms, text)
        self._clear_active_draft()
        await self.send(_piece_event(piece_id, start_ms, end_ms, text, sentences))
        if not self.gone:
            self.client_ack_ms = max(self.client_ack_ms, end_ms)

    def _contiguous_unconfirmed(self, task: _Task, boundary: int) -> tuple[int, bytes] | None:
        if task.start_byte is None or boundary <= 0:
            return None
        resume = max(task.start_byte, task.confirmed_until_byte)
        pcm = bytearray()
        cursor = resume
        for chunk in self.chunks[: self.sent]:
            if chunk.end <= resume:
                continue
            if chunk.start > cursor:
                return None
            pcm.extend(chunk.data[cursor - chunk.start :])
            cursor = chunk.end
        if cursor != boundary or len(pcm) < 2:
            return None
        return resume, bytes(pcm)

    async def _recover_finish_via_upload(
        self, task: _Task, boundary: int, *, timeout: float | None = None
    ) -> bool:
        """Finish retained unconfirmed audio via the paired HTTP upload model after a hang."""

        if is_duplex_stream(self.choice.kind, qwen_upload_id(self.choice.model)):
            return False
        effective_timeout = self._upload_timeout if timeout is None else timeout
        if effective_timeout <= 0.05:
            return False
        unconfirmed = self._contiguous_unconfirmed(task, boundary)
        if unconfirmed is None:
            return False
        resume, pcm = unconfirmed
        _, context = build_asr_hints(self.vocabulary, self.context)
        try:
            async with asr_http_client(effective_timeout, self.transport) as client:
                heard = await asyncio.wait_for(
                    transcribe_upload(
                        client,
                        self.choice,
                        pcm,
                        prompt="",
                        context=context,
                    ),
                    timeout=effective_timeout,
                )
        except (TimeoutError, httpx.HTTPError, ValueError, TypeError) as error:
            logger.warning("Upload recovery after finish-task timeout failed: %s", error)
            return False
        if self.gone:
            return False
        resume_ms = resume // BYTES_PER_MS
        boundary_ms = max(resume_ms, boundary // BYTES_PER_MS)
        sentences = _sentences_with_fallback(
            heard.words, heard.text, resume_ms, boundary_ms, resume_ms, max_end_ms=boundary_ms
        )
        if not sentences:
            if self.active_draft_text.strip() or self.replay_preserved_text.strip():
                # Let caller promote the visible draft & clear ownership before flushing.
                return False
            self._clear_active_draft()
            self.failures = 0
            self._remove_front(self.sent)
            return True
        start_ms, end_ms = sentences[0]["start_ms"], sentences[-1]["end_ms"]
        spoken = join_sentences_text([item["text"] for item in sentences])
        piece_id = self.active_draft_id or self._next_piece_id()
        self._record_settled(task, None, start_ms, end_ms, spoken)
        self._clear_active_draft()
        await self.send(_piece_event(piece_id, start_ms, end_ms, spoken, sentences))
        if not self.gone:
            self.client_ack_ms = max(self.client_ack_ms, end_ms)
        self.failures = 0
        self._remove_front(self.sent)
        logger.warning(
            "Recovered %d ms for task %s via %s after finish-task timeout",
            len(pcm) // BYTES_PER_MS,
            task.id,
            qwen_upload_id(self.choice.model),
        )
        return True

    async def _settle(self, task: _Task, *, deadline: float | None = None) -> None:
        task.retired = True
        await self._stop_reader()
        self.task = None
        if task.outcome == "finished":
            if self.active_draft_id is not None and task.start_byte is not None:
                boundary = task.submitted_until
                upload_timeout = self._upload_timeout
                if deadline is not None:
                    remaining = max(0.0, deadline - asyncio.get_running_loop().time())
                    upload_timeout = min(upload_timeout, remaining)
                if await self._recover_finish_via_upload(task, boundary, timeout=upload_timeout):
                    return
                if self.active_draft_text.strip() or self.replay_preserved_text.strip():
                    await self._promote_active_draft(boundary, task=task)
                    self.failures = 0
                    self._remove_front(self.sent)
                    return
                self._clear_active_draft()
            self._remove_front(self.sent)
            return
        if task.start_byte is None:
            return
        self.interrupted_task = task
        logger.warning("Live transcription task failed: %s", task.error)
        await self._recover(f"the task failed ({task.error})", task)

    async def _recover(self, why: str, task: _Task | None) -> None:
        """Count a failure, wait a little, and prepare to start again where the last final ended."""

        self.failures += 1
        if self.failures > len(RECONNECT_BACKOFF):
            raise _Fatal(
                "provider_unavailable", f"{self.choice.provider} stopped responding: {why}"
            )
        self.sent = 0
        if task is not None:
            assert task.start_byte is not None
            # Preserve the active draft across reconnect using validated timing ONLY for
            # replay_preserved_end_ms, and the original task's observation boundary as a
            # conservative upper bound when the original draft was untimed.
            # Discard superseded pending finals because the new attempt resubmits all
            # unconfirmed PCM from the resume offset.
            if self.active_draft_text.strip():
                self.replay_pending_finals.clear()
                self.replay_provisional_finals.clear()
                if not self.replay_active:
                    self.replay_preserved_text = self.active_draft_text
                    self.replay_preserved_start_ms = self.active_draft_start_ms
                    self.replay_preserved_end_ms = self.active_draft_end_ms
                    self.replay_preserved_bound_ms = (
                        self.active_draft_end_ms
                        if self.active_draft_end_ms is not None
                        else self.active_draft_observed_end_ms
                    )
                    self.replay_task_number = task.number
                else:
                    if self.active_draft_end_ms is not None and (
                        self.replay_preserved_end_ms is None
                        or self.active_draft_end_ms >= self.replay_preserved_end_ms
                    ):
                        self.replay_preserved_text = self.active_draft_text
                        self.replay_preserved_end_ms = self.active_draft_end_ms
                        self.replay_preserved_bound_ms = self.active_draft_end_ms
                    self.replay_task_number = max(self.replay_task_number, task.number)
                self.replay_active = True
            resume = max(task.start_byte, task.confirmed_until_byte)
            while self.chunks and self.chunks[0].end <= resume:
                self._remove_front(1)
            if self.chunks and self.chunks[0].start < resume:
                cut = (resume - self.chunks[0].start) & ~1
                first = self.chunks[0]
                self.chunks[0] = _Chunk(first.start + cut, first.data[cut:])
            if self.chunks and self.chunks[0].start > resume:
                gap_end_ms = self.chunks[0].start // BYTES_PER_MS
                await self.gap(resume, self.chunks[0].start, "connection")
                if self.replay_active:
                    target_end = self._replay_target_end_ms()
                    if target_end is not None and gap_end_ms >= target_end:
                        # The entire preserved interval was evicted; replay can never cover it.
                        self._clear_replay_guard()
                    elif gap_end_ms > self.replay_preserved_start_ms:
                        self.replay_preserved_start_ms = gap_end_ms
        await asyncio.sleep(RECONNECT_BACKOFF[self.failures - 1])

    async def _start_task(self) -> None:
        """Open a task at the first audio waiting, reconnecting first if the socket closed."""

        try:
            if self.up is not None and self.up.state != State.OPEN:
                await self._close_upstream()
            if self.up is None:
                self.up = await _connect_live_socket(
                    self.choice.base_url, self.choice.api_key or ""
                )
            self.task_count += 1
            _, qwen_turns = build_asr_hints(self.vocabulary, self.context)
            self.task = await _start_live_task(
                self.up, self.model, format_context_turns(qwen_turns), self.task_count
            )
            self._attach(self.up, self.task)
        except (OSError, WebSocketException) as error:
            await self._close_upstream()
            await self._recover(str(error) or type(error).__name__, None)


async def _prepare_for_client(
    frames: _ClientFrames,
    choice: Choice,
    live_model: str,
    context: str,
    sample_rate: int,
    *,
    vocabulary: Sequence[str] = (),
    timeout: float = LIVE_SETUP_TIMEOUT,
) -> tuple[tuple[ClientConnection, _Task] | None, str]:
    setup = asyncio.create_task(
        _prepare_live_task(
            choice.base_url,
            choice.api_key or "",
            live_model,
            context,
            vocabulary=vocabulary,
            timeout=timeout,
        )
    )
    try:
        await frames.buffer_during(setup, sample_rate)
        return setup.result()
    except BaseException:
        (result,) = await _cancel_tasks(setup)
        if not isinstance(result, BaseException):
            prepared, _ = result
            if prepared is not None:
                await _close_live_socket(prepared[0])
        raise


# A take sent whole is cut only when it gets long (Qwen takes about five minutes).
WHOLE_TAKE_SECONDS = 150.0


async def _fail(websocket: WebSocket, code: str, message: str) -> None:
    await _accept(websocket)
    await websocket.send_json({"type": "service.error", "code": code, "message": message})
    await websocket.close(code=1011)


async def proxy_realtime_transcription(
    websocket: WebSocket,
    *,
    choice: Choice | None,
    problem: str = "",
    segment_seconds: float = 3.2,
    context: str = "",
    sample_rate: int = 24_000,
    offset_ms: int = 0,
    listen: listen_copy.ListenCopy | None = None,
    check_again: bool = False,
    group_paragraphs: bool = False,
    purpose: Literal["recording", "dictation"] = "recording",
    vocabulary: Sequence[str] = (),
    transport: httpx.AsyncBaseTransport | None = None,
) -> None:
    """Have the model chosen for a job write the words of audio sent over the socket.

    Live works in short segments as the audio arrives; otherwise the take waits
    until it ends and goes up whole, which reads better. A live Qwen model is heard as
    one continuous stream when its live id works for this key; if not, it falls back to
    short uploaded segments (once, for the whole socket) and the recording goes on.
    """

    frames = _ClientFrames(websocket)
    try:
        if choice is None:
            await _fail(
                websocket,
                "not_configured",
                f"No transcription is set up. {problem} Choose one in Settings → Transcription.",
            )
            return
        seconds = max(1.0, min(segment_seconds, 10.0)) if choice.stream else WHOLE_TAKE_SECONDS
        ready = {"model": choice.model, "stream": choice.stream, "local": False, "diarize": False}
        reset_url = None
        if choice.kind == "sensevoice":
            status = await sensevoice_health(choice.base_url, transport=transport)
            if status is None:
                await _fail(
                    websocket,
                    "provider_unavailable",
                    f"SenseVoice is not running at {choice.base_url}. Start it, or choose "
                    "another model, such as Qwen, in Settings → Transcription.",
                )
                return
            ready = {**ready, "local": True, "diarize": bool(status.get("diarize"))}
            reset_url = f"{sensevoice_root(choice.base_url)}/reset"
        elif choice.kind == "qwen" and choice.stream:
            await _accept(websocket)
            live_model = qwen_live_id(choice.model)
            setup_timeout = (
                min(LIVE_SETUP_TIMEOUT, DICTATION_LIVE_SETUP_TIMEOUT)
                if purpose == "dictation"
                else LIVE_SETUP_TIMEOUT
            )
            prepared, reason = await _prepare_for_client(
                frames,
                choice,
                live_model,
                context,
                sample_rate,
                vocabulary=vocabulary,
                timeout=setup_timeout,
            )
            if prepared is not None:
                live = _LiveStream(
                    websocket,
                    prepared,
                    choice,
                    sample_rate=sample_rate,
                    offset_ms=offset_ms,
                    context=context,
                    listen=listen,
                    check_again=check_again,
                    group_paragraphs=group_paragraphs,
                    purpose=purpose,
                    vocabulary=vocabulary,
                    transport=transport,
                )
                await live.run(frames)
                return
            if is_duplex_stream(choice.kind, qwen_upload_id(choice.model)):
                raise _Fatal(
                    "provider_unavailable",
                    f"{live_model} has no live text here ({reason}), "
                    "and has no upload fallback.",
                )
            logger.warning(
                "%s has no live text here (%s); recording sends short pieces instead",
                live_model,
                reason,
            )
            ready = {**ready, "live": "segments"}
        await _proxy_segmented_transcription(
            websocket,
            frames,
            choice=choice,
            context=context,
            segment_seconds=seconds,
            ready=ready,
            reset_url=reset_url,
            sample_rate=sample_rate,
            pause_cuts=choice.stream,
            offset_ms=offset_ms,
            listen=listen,
            check_again=check_again,
            group_paragraphs=group_paragraphs,
            vocabulary=vocabulary,
            transport=transport,
        )
    except WebSocketDisconnect:
        return
    except _Fatal as error:
        with suppress(WebSocketDisconnect):
            await _fail(websocket, error.code, error.message)
    except AsrHttpConfigurationError as error:
        await _fail(websocket, "provider_unavailable", str(error))
    finally:
        if listen is not None:
            listen.close()
        await frames.aclose()
