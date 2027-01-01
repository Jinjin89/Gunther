"""Live text cut at pauses for SenseVoice and OpenAI-style servers.

The pause detector is replaced by a loudness stand-in (a tone is speech, zeros are a
pause), so nothing here needs the model file or the network; the provider is a mock
transport.
"""

import asyncio
import logging
import struct
import threading
import time
import wave
from dataclasses import replace
from io import BytesIO
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

from gunther import realtime
from gunther.main import create_app
from gunther.speech_registry import Choice
from gunther.transcription import transcribe_segment
from tests.test_listen_again import (
    SIDECAR,
    pcm_b64,
    settings_for,
    start_recording,
    tone,
    with_provider,
)


class Loudness:
    """Speech probability from how loud the frame is."""

    def __call__(self, frame: bytes) -> float:
        loud = sum(abs(v) for v in struct.unpack(f"<{len(frame) // 2}h", frame)) / (len(frame) // 2)
        return 0.9 if loud > 500 else 0.05

    def reset(self) -> None:
        pass


def silence(milliseconds: int) -> bytes:
    return bytes(32 * milliseconds)


@pytest.fixture
def pauses(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(realtime.vad, "new_detector", lambda path=None: Loudness())


class Provider:
    """A transcription server that numbers its answers and keeps what it was sent."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, slow_first: float = 0.0) -> None:
        self.requests: list[httpx.Request] = []
        self.slow_first = slow_first

        async def handler(request: httpx.Request) -> httpx.Response:
            path = request.url.path
            if path.endswith("/health"):
                return httpx.Response(200, json={"ok": True})
            if path.endswith("/reset"):
                return httpx.Response(200, json={})
            self.requests.append(request)
            if len(self.requests) == 1 and self.slow_first:
                await asyncio.sleep(self.slow_first)
            return httpx.Response(200, json={"text": f"text {len(self.requests)}"})

        monkeypatch.setattr("gunther.main.AsrHttpTransport", lambda: httpx.MockTransport(handler))

    def uploads(self) -> list[httpx.Request]:
        return [r for r in self.requests if r.url.path.endswith("/audio/transcriptions")]

    @staticmethod
    def wav_rate(request: httpx.Request) -> int:
        body = request.read()
        at = body.find(b"RIFF")
        return struct.unpack("<I", body[at + 24 : at + 28])[0]


def use(client: TestClient, kind: str) -> None:
    if kind == "sensevoice":
        roles = {
            "recording": {"model": "sensevoice/sensevoice-small", "stream": True},
            "dictation": {"model": "sensevoice/sensevoice-small", "stream": False},
        }
        saved = client.put("/api/settings/speech/roles", headers=SIDECAR, json={"roles": roles})
        assert saved.status_code == 200
    else:
        with_provider(client)


def talk(socket: Any, *parts: bytes, start_ms: int = 0, step_ms: int = 100) -> int:
    """Send audio in 100 ms appends stamped on the recording clock; returns the end time."""

    audio = b"".join(parts)
    size = 32 * step_ms
    for at in range(0, len(audio), size):
        socket.send_json(
            {
                "type": "input_audio_buffer.append",
                "audio": pcm_b64(audio[at : at + size]),
                "offset_ms": start_ms + at // 32,
            }
        )
    return start_ms + len(audio) // 32


def until(socket: Any, kind: str) -> list[dict[str, Any]]:
    seen = []
    while True:
        event = socket.receive_json()
        seen.append(event)
        if event["type"] == kind:
            return seen


def url(offset: int = 0, rate: int = 16_000, extra: str = "") -> str:
    return f"/api/recordings/live?sample_rate={rate}&protocol=2&offset_ms={offset}{extra}"


def test_v2_finals_are_cut_at_pauses_on_the_recording_clock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, pauses: None
) -> None:
    provider = Provider(monkeypatch)
    with TestClient(create_app(settings_for(tmp_path))) as client:
        use(client, "compatible")
        with client.websocket_connect(url(10_000), headers=SIDECAR) as socket:
            ready = socket.receive_json()
            assert ready["type"] == "service.ready" and ready["live"] == "segments"
            end = talk(
                socket,
                silence(1000),
                tone(2000),
                silence(1000),
                tone(1500),
                silence(800),
                start_ms=10_000,
            )
            socket.send_json({"type": "input_audio_buffer.commit"})
            events = until(socket, "transcript.flushed")
    pieces = [e for e in events if e["type"] == "transcript.piece"]
    assert [p["final"] for p in pieces] == [True, True]
    first, second = pieces
    # The leading second of silence is never sent; the piece starts 200 ms before speech.
    assert abs(first["start_ms"] - 10_800) <= 40 and abs(first["end_ms"] - 13_200) <= 40
    assert abs(second["start_ms"] - 13_800) <= 40 and abs(second["end_ms"] - 15_700) <= 40
    assert first["sentences"] == [
        {"start_ms": first["start_ms"], "end_ms": first["end_ms"], "text": "text 1"}
    ]
    assert first["id"] != second["id"]
    assert events[-1]["type"] == "transcript.flushed" and events[-1]["until_ms"] == end
    assert len(provider.uploads()) == 2


def test_the_commit_sends_what_is_still_being_heard_before_flushed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, pauses: None
) -> None:
    Provider(monkeypatch)
    with TestClient(create_app(settings_for(tmp_path))) as client:
        use(client, "compatible")
        with client.websocket_connect(url(), headers=SIDECAR) as socket:
            socket.receive_json()
            talk(socket, tone(2000))
            socket.send_json({"type": "input_audio_buffer.commit"})
            events = until(socket, "transcript.flushed")
    assert [e["type"] for e in events] == ["transcript.piece", "transcript.flushed"]
    assert events[0]["start_ms"] == 0 and events[0]["end_ms"] == 2000


def test_short_finals_stay_on_their_side_of_a_partial_vad_frame(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, pauses: None
) -> None:
    provider = Provider(monkeypatch)
    first, second = tone(53, 800), tone(41, 1500)
    with TestClient(create_app(settings_for(tmp_path))) as client:
        use(client, "compatible")
        with client.websocket_connect(url(), headers=SIDECAR) as socket:
            socket.receive_json()
            for start, pcm in ((0, first), (53, second)):
                end = talk(socket, pcm, start_ms=start)
                socket.send_json({"type": "input_audio_buffer.commit"})
                piece, flushed = until(socket, "transcript.flushed")
                assert piece["final"] and (piece["start_ms"], piece["end_ms"]) == (start, end)
                assert flushed["until_ms"] == end
    for request, pcm in zip(provider.uploads(), (first, second), strict=True):
        body = request.read()
        with wave.open(BytesIO(body[body.index(b"RIFF") :])) as wav:
            assert wav.readframes(wav.getnframes()) == pcm


def test_final_piece_keeps_its_position_after_leading_silence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, pauses: None
) -> None:
    Provider(monkeypatch)
    with TestClient(create_app(settings_for(tmp_path))) as client:
        use(client, "compatible")
        with client.websocket_connect(url(), headers=SIDECAR) as socket:
            socket.receive_json()
            talk(socket, silence(500), tone(2000), silence(800))
            event = socket.receive_json()
    assert event["type"] == "transcript.piece" and event["final"] is True
    assert event["text"] == "text 1"
    assert abs(event["start_ms"] - 300) < 50


def test_audio_goes_up_as_16_khz_whatever_the_client_sends(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, pauses: None, mobile_live_v2: dict[str, Any]
) -> None:
    provider = Provider(monkeypatch)
    rate = mobile_live_v2["sample_rate"]
    start = mobile_live_v2["chunks"][0]["offset_ms"]
    duration = 2000
    with TestClient(create_app(settings_for(tmp_path))) as client:
        use(client, "compatible")
        with client.websocket_connect(url(offset=start, rate=rate), headers=SIDECAR) as socket:
            assert socket.receive_json()["protocol"] == 2
            samples = struct.pack("<h", 1000) * (rate * duration // 1000)
            socket.send_json(
                {"type": "input_audio_buffer.append", "audio": pcm_b64(samples), "offset_ms": start}
            )
            socket.send_json({"type": "input_audio_buffer.commit"})
            events = until(socket, "transcript.flushed")
    piece, flushed = events
    assert piece["type"] == "transcript.piece" and piece["final"] is True
    assert piece["start_ms"] == start
    # The resampling filter can keep a sub-millisecond tail.
    assert piece["end_ms"] in (start + duration - 1, start + duration)
    assert flushed == {"type": "transcript.flushed", "until_ms": start + duration}
    assert Provider.wav_rate(provider.uploads()[0]) == 16_000


def test_only_sensevoice_gets_drafts_in_segmented_mode(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, pauses: None
) -> None:
    provider = Provider(monkeypatch)
    with TestClient(create_app(settings_for(tmp_path))) as client:
        use(client, "sensevoice")
        with client.websocket_connect(url(), headers=SIDECAR) as socket:
            ready = socket.receive_json()
            assert ready["provider"] == "sensevoice"
            talk(socket, tone(2400))  # 2 s of the piece have come: a draft
            draft = socket.receive_json()
            assert draft["type"] == "transcript.piece" and draft["final"] is False
            assert draft["end_ms"] is None and draft["text"].startswith("text")
            assert "sentences" not in draft
            talk(socket, tone(600), silence(800), start_ms=2400)
            socket.send_json({"type": "input_audio_buffer.commit"})
            events = until(socket, "transcript.flushed")
        final = next(e for e in events if e["type"] == "transcript.piece" and e["final"])
        assert final["id"] == draft["id"] and final["start_ms"] == draft["start_ms"]
        assert all(e["final"] or e["id"] == draft["id"] for e in events if "final" in e)
        # SenseVoice cannot use what was said before: no prompt, drafts or finals.
        assert all(b'name="prompt"' not in r.read() for r in provider.uploads())

        use(client, "compatible")
        with client.websocket_connect(url(), headers=SIDECAR) as socket:
            socket.receive_json()
            talk(socket, tone(6000), silence(800))
            socket.send_json({"type": "input_audio_buffer.commit"})
            events = until(socket, "transcript.flushed")
        assert [e["final"] for e in events if e["type"] == "transcript.piece"] == [True]


def test_an_empty_answer_promotes_visible_draft_without_emitting_blank_final(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, pauses: None
) -> None:
    answers = iter(["something", ""])

    async def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/health"):
            return httpx.Response(200, json={"ok": True})
        if request.url.path.endswith("/reset"):
            return httpx.Response(200, json={})
        return httpx.Response(200, json={"text": next(answers)})

    monkeypatch.setattr("gunther.main.AsrHttpTransport", lambda: httpx.MockTransport(handler))
    with TestClient(create_app(settings_for(tmp_path))) as client:
        use(client, "sensevoice")
        with client.websocket_connect(url(), headers=SIDECAR) as socket:
            socket.receive_json()
            talk(socket, tone(2400))
            draft = socket.receive_json()
            talk(socket, tone(200), silence(800), start_ms=2400)
            socket.send_json({"type": "input_audio_buffer.commit"})
            events = until(socket, "transcript.flushed")
    assert draft["final"] is False and draft["text"] == "something"
    pieces = [e for e in events if e["type"] == "transcript.piece"]
    assert len(pieces) == 1
    assert pieces[0]["id"] == draft["id"] and pieces[0]["final"] is True
    assert pieces[0]["text"] == "something"


def test_segment_failure_emits_error_and_promotes_visible_draft(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, pauses: None
) -> None:
    count = 0

    async def handler(request: httpx.Request) -> httpx.Response:
        nonlocal count
        if request.url.path.endswith(("/health", "/reset")):
            return httpx.Response(200, json={"ok": True})
        count += 1
        if count == 1:
            return httpx.Response(200, json={"text": "kept draft"})
        return httpx.Response(500, json={"message": "boom"})

    monkeypatch.setattr("gunther.main.AsrHttpTransport", lambda: httpx.MockTransport(handler))
    with TestClient(create_app(settings_for(tmp_path))) as client:
        use(client, "sensevoice")
        with client.websocket_connect(url(), headers=SIDECAR) as socket:
            socket.receive_json()
            talk(socket, tone(2400))
            draft = socket.receive_json()
            talk(socket, tone(200), silence(800), start_ms=2400)
            socket.send_json({"type": "input_audio_buffer.commit"})
            events = until(socket, "transcript.flushed")
    assert draft["final"] is False and draft["text"] == "kept draft"
    assert any(e["type"] == "service.error" and e["code"] == "segment_failed" for e in events)
    pieces = [e for e in events if e["type"] == "transcript.piece"]
    assert len(pieces) == 1
    assert pieces[0]["id"] == draft["id"] and pieces[0]["final"] is True
    assert pieces[0]["text"] == "kept draft"


def test_malformed_http_200_null_text_emits_segment_failed_and_promotes_draft(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, pauses: None
) -> None:
    count = 0

    async def handler(request: httpx.Request) -> httpx.Response:
        nonlocal count
        if request.url.path.endswith(("/health", "/reset")):
            return httpx.Response(200, json={"ok": True})
        count += 1
        if count == 1:
            return httpx.Response(200, json={"text": "kept draft"})
        return httpx.Response(200, json={"text": None})

    monkeypatch.setattr("gunther.main.AsrHttpTransport", lambda: httpx.MockTransport(handler))
    with TestClient(create_app(settings_for(tmp_path))) as client:
        use(client, "sensevoice")
        with client.websocket_connect(url(), headers=SIDECAR) as socket:
            socket.receive_json()
            talk(socket, tone(2400))
            draft = socket.receive_json()
            talk(socket, tone(200), silence(800), start_ms=2400)
            socket.send_json({"type": "input_audio_buffer.commit"})
            events = until(socket, "transcript.flushed")
    assert draft["final"] is False and draft["text"] == "kept draft"
    assert any(e["type"] == "service.error" and e["code"] == "segment_failed" for e in events)
    pieces = [e for e in events if e["type"] == "transcript.piece"]
    assert len(pieces) == 1
    assert pieces[0]["id"] == draft["id"] and pieces[0]["final"] is True
    assert pieces[0]["text"] == "kept draft"


def test_commit_starts_the_full_final_while_the_provider_is_still_computing_a_draft(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, pauses: None
) -> None:
    draft_started, client_cancelled, final_started, draft_finished = (
        threading.Event() for _ in range(4)
    )
    allow_response = asyncio.Event()
    uploads: list[httpx.Request] = []
    context: list[tuple[str, tuple[str, ...]]] = []
    transcribe = realtime.transcribe_segment

    async def record_context(client, choice, pcm, *, title="", vocabulary=(), recent=""):
        assert recent == ""
        context.append((title, tuple(vocabulary)))
        return await transcribe(client, choice, pcm, title=title, vocabulary=vocabulary)

    async def finish_remote_draft() -> httpx.Response:
        draft_started.set()
        await allow_response.wait()
        draft_finished.set()
        return httpx.Response(200, json={"text": "stale draft"})

    async def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith(("/health", "/reset")):
            return httpx.Response(200, json={"ok": True})
        uploads.append(request)
        if len(uploads) == 1:
            return httpx.Response(200, json={"text": "earlier speech"})
        if len(uploads) == 2:
            remote = asyncio.create_task(finish_remote_draft())
            try:
                return await asyncio.shield(remote)
            except asyncio.CancelledError:
                client_cancelled.set()
                raise
        final_started.set()
        return httpx.Response(200, json={"text": "complete speech"})

    monkeypatch.setattr(realtime, "transcribe_segment", record_context)
    monkeypatch.setattr("gunther.main.AsrHttpTransport", lambda: httpx.MockTransport(handler))
    pcm = tone(2400) + tone(90, 800)
    with TestClient(create_app(settings_for(tmp_path))) as client:
        use(client, "sensevoice")
        with client.websocket_connect(url(extra="&context=Terms"), headers=SIDECAR) as socket:
            socket.receive_json()
            start = talk(socket, tone(320))
            socket.send_json({"type": "input_audio_buffer.commit"})
            assert [e.get("text") for e in until(socket, "transcript.flushed")] == [
                "earlier speech",
                None,
            ]
            try:
                at = talk(socket, pcm[: 2400 * 32], start_ms=start)
                assert draft_started.wait(3)
                end = talk(socket, pcm[2400 * 32 :], start_ms=at)
                socket.send_json({"type": "input_audio_buffer.commit"})
                assert client_cancelled.wait(3) and final_started.wait(3)
                assert not draft_finished.is_set()
                final, flushed = until(socket, "transcript.flushed")
                assert final["final"] and final["text"] == "complete speech"
                assert (final["start_ms"], final["end_ms"]) == (start, end)
                assert flushed["until_ms"] == end
            finally:
                client.portal.call(allow_response.set)
            assert draft_finished.wait(3)
            socket.send_json({"type": "input_audio_buffer.commit"})
            assert socket.receive_json() == {"type": "transcript.flushed", "until_ms": end}

    body = uploads[2].read()
    with wave.open(BytesIO(body[body.index(b"RIFF") :])) as wav:
        assert wav.readframes(wav.getnframes()) == pcm
    assert context == [("Terms", ()), ("Terms", ()), ("Terms", ())]
    assert len(uploads) == 3


@pytest.mark.parametrize("boundary", ["pause", "jump", "clear", "disconnect"])
def test_obsolete_drafts_are_cancelled_when_their_piece_is_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, pauses: None, boundary: str
) -> None:
    started, cancelled = threading.Event(), threading.Event()
    uploads = 0

    async def handler(request: httpx.Request) -> httpx.Response:
        nonlocal uploads
        if request.url.path.endswith(("/health", "/reset")):
            return httpx.Response(200, json={"ok": True})
        uploads += 1
        if uploads == 1:
            started.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                cancelled.set()
                if boundary == "clear":
                    return httpx.Response(200, json={"text": "late draft"})
                raise
        return httpx.Response(200, json={"text": "final speech"})

    monkeypatch.setattr("gunther.main.AsrHttpTransport", lambda: httpx.MockTransport(handler))
    with TestClient(create_app(settings_for(tmp_path))) as client:
        use(client, "sensevoice")
        with client.websocket_connect(url(), headers=SIDECAR) as socket:
            socket.receive_json()
            end = talk(socket, tone(2400))
            assert started.wait(3)
            if boundary == "disconnect":
                socket.close()
                assert cancelled.wait(3)
                return
            if boundary == "clear":
                socket.send_json({"type": "input_audio_buffer.clear"})
            elif boundary == "jump":
                end = talk(socket, tone(400), start_ms=4000)
            else:
                end = talk(socket, silence(800), start_ms=end)
            assert cancelled.wait(3)  # The boundary preempts the draft before commit.
            socket.send_json({"type": "input_audio_buffer.commit"})
            events = until(socket, "transcript.flushed")
    expected = {
        "clear": [],
        "jump": ["transcript.piece", "transcript.gap", "transcript.piece"],
        "pause": ["transcript.piece"],
    }
    assert [e["type"] for e in events[:-1]] == expected[boundary]
    assert all(e["final"] for e in events if e["type"] == "transcript.piece")
    if boundary == "jump":
        assert events[1] == {
            "type": "transcript.gap",
            "start_ms": 2400,
            "end_ms": 4000,
            "reason": "missing",
        }
        assert events[2]["start_ms"] == 4000
    assert events[-1]["until_ms"] == end


def test_the_provider_gets_only_title_and_vocabulary_never_prior_transcript(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, pauses: None
) -> None:
    provider = Provider(monkeypatch)
    with TestClient(create_app(settings_for(tmp_path))) as client:
        use(client, "compatible")
        with client.websocket_connect(
            url(extra="&context=Optimisation"), headers=SIDECAR
        ) as socket:
            socket.receive_json()
            talk(socket, tone(1500), silence(800), tone(1500), silence(800))
            socket.send_json({"type": "input_audio_buffer.commit"})
            until(socket, "transcript.flushed")
    first, second = (r.read() for r in provider.uploads())
    assert b"Optimisation" in first and b"text 1" not in first
    assert b"Optimisation" in second and b"text 1" not in second


def test_qwen_upload_gets_vocabulary_and_title_and_ignores_recent() -> None:
    seen: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        import json

        seen.append(json.loads(request.read()))
        return httpx.Response(200, json={"output": {"text": "ok"}})

    choice = Choice(
        kind="qwen",
        provider="Qwen",
        base_url="https://qwen.example",
        api_key="key",
        model="qwen-audio-3.1-asr-flash",
        label="Qwen-Audio",
        stream=True,
        language="",
    )

    async def go() -> None:
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            text = await transcribe_segment(
                client,
                choice,
                bytes(3200),
                title="A title",
                vocabulary=("Gunther", "DashScope"),
                recent="prior machine transcript",
            )
            assert text == "ok"

    asyncio.run(go())
    messages = seen[0]["input"]["messages"]
    texts = [m["content"][0].get("text") for m in messages[:-1]]
    assert texts == ["Gunther, DashScope", "A title"]
    assert all("prior machine transcript" not in t for t in texts)
    assert seen[0]["parameters"]["sample_rate"] == "16000"


@pytest.mark.parametrize("purpose", ["recording", "dictation"])
def test_quiet_speech_survives_vad_trimming_but_silence_and_clear_do_not_upload(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, pauses: None, purpose: str
) -> None:
    provider = Provider(monkeypatch)
    with TestClient(create_app(settings_for(tmp_path))) as client:
        use(client, "compatible")
        with client.websocket_connect(
            url(extra=f"&purpose={purpose}&stream=true"), headers=SIDECAR
        ) as socket:
            assert socket.receive_json()["live"] == "segments"
            # Long enough for the detector to discard its silence lookbehind.
            end = talk(socket, tone(800, 100), silence(1900))
            socket.send_json({"type": "input_audio_buffer.commit"})
            piece, flushed = until(socket, "transcript.flushed")
            assert (piece["start_ms"], piece["end_ms"]) == (0, end)
            assert flushed["until_ms"] == end

            end = talk(socket, tone(500, 100), start_ms=end)
            socket.send_json({"type": "input_audio_buffer.clear"})
            end = talk(socket, silence(800), start_ms=end)
            socket.send_json({"type": "input_audio_buffer.commit"})
            assert socket.receive_json() == {"type": "transcript.flushed", "until_ms": end}
    (request,) = provider.uploads()
    assert tone(800, 100) in request.read()


@pytest.mark.parametrize("purpose", ["recording", "dictation"])
@pytest.mark.parametrize("quiet_ms", [0, 100, 900])
def test_commit_checks_only_the_pcm_after_an_emitted_piece(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, pauses: None, purpose: str, quiet_ms: int
) -> None:
    provider = Provider(monkeypatch)
    with TestClient(create_app(settings_for(tmp_path))) as client:
        use(client, "compatible")
        with client.websocket_connect(
            url(extra=f"&purpose={purpose}&stream=true"), headers=SIDECAR
        ) as socket:
            assert socket.receive_json()["live"] == "segments"
            end = talk(socket, tone(1200), silence(900))
            first = socket.receive_json()
            assert first["final"] and 0 < first["end_ms"] < end
            if quiet_ms:
                end = talk(socket, tone(quiet_ms, 100), start_ms=end)
            socket.send_json({"type": "input_audio_buffer.commit"})
            events = until(socket, "transcript.flushed")
    assert events[-1] == {"type": "transcript.flushed", "until_ms": end}
    assert len(provider.uploads()) == 1 + bool(quiet_ms)
    if quiet_ms:
        tail, _ = events
        assert (tail["start_ms"], tail["end_ms"]) == (first["end_ms"], end)
        assert tone(quiet_ms, 100) in provider.uploads()[1].read()
    else:
        assert len(events) == 1


def test_commit_extends_a_just_closed_phrase_through_its_quiet_tail(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, pauses: None
) -> None:
    provider = Provider(monkeypatch)
    with TestClient(create_app(settings_for(tmp_path))) as client:
        use(client, "compatible")
        with client.websocket_connect(url(), headers=SIDECAR) as socket:
            socket.receive_json()
            end = talk(socket, tone(1200), tone(400, 100))
            socket.send_json({"type": "input_audio_buffer.commit"})
            piece, flushed = until(socket, "transcript.flushed")
    assert (piece["start_ms"], piece["end_ms"]) == (0, end)
    assert flushed["until_ms"] == end
    (request,) = provider.uploads()
    assert tone(400, 100) in request.read()


def test_commit_recovers_only_the_retained_quiet_window_after_a_long_pause(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, pauses: None
) -> None:
    # Exercise the same sliding window with a short provider cap.
    caps = Choice.caps.fget
    monkeypatch.setattr(
        Choice, "caps", property(lambda choice: replace(caps(choice), max_clip_ms=3000))
    )
    provider = Provider(monkeypatch)
    with TestClient(create_app(settings_for(tmp_path))) as client:
        use(client, "compatible")
        with client.websocket_connect(
            url(extra="&purpose=dictation&stream=true"), headers=SIDECAR
        ) as socket:
            socket.receive_json()
            end = talk(socket, tone(1200), silence(900))
            assert socket.receive_json()["final"] is True
            end = talk(socket, silence(4100), tone(600, 100), start_ms=end)
            socket.send_json({"type": "input_audio_buffer.commit"})
            tail, flushed = until(socket, "transcript.flushed")
    assert (tail["start_ms"], tail["end_ms"]) == (end - 3000, end)
    assert flushed == {"type": "transcript.flushed", "until_ms": end}
    first, last = provider.uploads()
    assert tone(600, 100) in last.read() and tone(600, 100) not in first.read()


def test_stop_limits_the_running_upload_and_the_whole_queue_before_acknowledging(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, pauses: None
) -> None:
    first_started = threading.Event()
    uploads = []

    async def slow(request: httpx.Request) -> httpx.Response:
        uploads.append(request)
        first_started.set()
        await asyncio.sleep(1.5)
        return httpx.Response(200, json={"text": f"piece {len(uploads)}"})

    monkeypatch.setattr("gunther.main.AsrHttpTransport", lambda: httpx.MockTransport(slow))
    with TestClient(create_app(settings_for(tmp_path))) as client:
        use(client, "compatible")
        with client.websocket_connect(
            url(extra="&purpose=dictation&stream=true"), headers=SIDECAR
        ) as socket:
            socket.receive_json()
            end = talk(
                socket, tone(1500), silence(800), tone(1500), silence(800), tone(1500)
            )
            assert first_started.wait(2)
            started = time.monotonic()
            socket.send_json({"type": "input_audio_buffer.commit"})
            events = until(socket, "transcript.flushed")
            assert time.monotonic() - started < realtime.DICTATION_SEGMENT_FINISH_BUDGET
    assert [e.get("text") for e in events[:-2]] == ["piece 1", "piece 2"]
    assert events[-2]["code"] == "segment_failed"
    assert events[-1]["until_ms"] == end
    assert len(uploads) == 3


def test_stop_aborts_an_in_flight_piece_and_skips_expired_requests_in_order(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, pauses: None
) -> None:
    monkeypatch.setattr(realtime, "DICTATION_SEGMENT_FINISH_BUDGET", 0.45)
    provider = Provider(monkeypatch, slow_first=30.0)
    with TestClient(create_app(settings_for(tmp_path))) as client:
        use(client, "compatible")
        with client.websocket_connect(
            url(extra="&purpose=dictation&stream=true"), headers=SIDECAR
        ) as socket:
            socket.receive_json()
            end = talk(socket, tone(1200), silence(900), tone(1200), silence(900), tone(1200))
            started = time.monotonic()
            socket.send_json({"type": "input_audio_buffer.commit"})
            events = until(socket, "transcript.flushed")
            assert time.monotonic() - started < 0.8
            assert [e["code"] for e in events[:-1]] == ["segment_failed"] * 3
            assert events[-1]["until_ms"] == end
            assert len(provider.uploads()) == 1
            # A second take on this socket has its own deadline.
            end = talk(socket, tone(500), start_ms=end)
            socket.send_json({"type": "input_audio_buffer.commit"})
            piece, flushed = until(socket, "transcript.flushed")
            assert piece["text"] == "text 2" and flushed["until_ms"] == end


def test_sensevoice_reset_is_bounded_and_a_timed_out_final_keeps_the_draft(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, pauses: None
) -> None:
    monkeypatch.setattr(realtime, "DICTATION_SEGMENT_FINISH_BUDGET", 0.4)
    reset = threading.Event()
    calls = 0

    async def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        if request.url.path.endswith("/health"):
            return httpx.Response(200, json={"ok": True})
        if request.url.path.endswith("/reset"):
            assert request.extensions["timeout"]["read"] == 0.8
            reset.set()
            await asyncio.sleep(30)
        calls += 1
        if calls > 1:
            await asyncio.sleep(30)
        return httpx.Response(200, json={"text": "visible"})

    monkeypatch.setattr("gunther.main.AsrHttpTransport", lambda: httpx.MockTransport(handler))
    with TestClient(create_app(settings_for(tmp_path))) as client:
        use(client, "sensevoice")
        started = time.monotonic()
        with client.websocket_connect(
            url(extra="&purpose=dictation&stream=true"), headers=SIDECAR
        ) as socket:
            assert socket.receive_json()["live"] == "segments"
            assert reset.is_set() and time.monotonic() - started < 1.5
            end = talk(socket, tone(2400))
            draft = socket.receive_json()
            socket.send_json({"type": "input_audio_buffer.commit"})
            error, promoted, flushed = until(socket, "transcript.flushed")
    assert error["code"] == "segment_failed"
    assert promoted["final"] and promoted["id"] == draft["id"]
    assert promoted["text"] == draft["text"] == "visible"
    assert flushed["until_ms"] == end


def configure_dictation(client: TestClient, kind: str, model: str, *, stream: bool) -> None:
    added = client.post(
        "/api/settings/speech/providers",
        headers=SIDECAR,
        json={"kind": kind, "apiKey": "sk-test-speech-key", "models": [model]},
    )
    assert added.status_code == 201
    job = {"dictation": {"model": f"{kind}/{model}", "stream": stream}}
    saved = client.put("/api/settings/speech/roles", headers=SIDECAR, json={"roles": job})
    assert saved.is_success


def test_rolling_clip_cap_recovers_quiet_audio_before_eviction_but_skips_silence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, pauses: None
) -> None:
    provider = Provider(monkeypatch)
    with TestClient(create_app(settings_for(tmp_path))) as client:
        configure_dictation(client, "glm", "glm-asr-2512", stream=True)
        with client.websocket_connect(
            url(extra="&purpose=dictation&stream=true"), headers=SIDECAR
        ) as socket:
            assert socket.receive_json()["live"] == "segments"
            quiet = tone(800, 100)
            end = talk(socket, quiet, silence(28_200))
            socket.send_json({"type": "input_audio_buffer.commit"})
            piece, flushed = until(socket, "transcript.flushed")
            assert piece["start_ms"] == 0 and 800 <= piece["end_ms"] <= 28_000
            assert flushed["until_ms"] == end

            end = talk(socket, silence(30_000), start_ms=end)
            socket.send_json({"type": "input_audio_buffer.commit"})
            assert socket.receive_json() == {"type": "transcript.flushed", "until_ms": end}
    (upload,) = provider.uploads()
    assert quiet in upload.read()


def test_large_append_skips_the_silent_window_ahead_of_an_expiring_quiet_word(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, pauses: None
) -> None:
    provider = Provider(monkeypatch)
    with TestClient(create_app(settings_for(tmp_path))) as client:
        configure_dictation(client, "glm", "glm-asr-2512", stream=True)
        with client.websocket_connect(
            url(extra="&purpose=dictation&stream=true"), headers=SIDECAR
        ) as socket:
            assert socket.receive_json()["live"] == "segments"
            end = talk(socket, silence(28_000), step_ms=28_000)
            quiet = tone(100, 100)
            end = talk(
                socket, silence(100), quiet, silence(28_200), start_ms=end, step_ms=28_400
            )
            socket.send_json({"type": "input_audio_buffer.commit"})
            piece, flushed = until(socket, "transcript.flushed")
            assert 28_000 <= piece["start_ms"] <= 28_100
            assert 28_200 <= piece["end_ms"] <= piece["start_ms"] + 28_000
            assert flushed["until_ms"] == end
    (upload,) = provider.uploads()
    assert quiet in upload.read()


def test_rolling_eviction_keeps_the_open_draft_when_the_quiet_prefix_is_empty(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, pauses: None
) -> None:
    uploads: list[bytes] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/health"):
            return httpx.Response(200, json={"ok": True})
        if request.url.path.endswith("/reset"):
            return httpx.Response(200, json={})
        uploads.append(request.read())
        # Both the evicted prefix and the speech final return empty text.
        return httpx.Response(200, json={"text": "ongoing speech" if len(uploads) == 1 else ""})

    monkeypatch.setattr("gunther.main.AsrHttpTransport", lambda: httpx.MockTransport(handler))
    with TestClient(create_app(settings_for(tmp_path))) as client:
        use(client, "sensevoice")
        with client.websocket_connect(url(), headers=SIDECAR) as socket:
            socket.receive_json()
            end = talk(socket, tone(100, 100), silence(147_500), tone(2300))
            draft = socket.receive_json()
            assert not draft["final"] and draft["text"] == "ongoing speech"
            assert draft["start_ms"] == 147_416
            end = talk(socket, tone(500), start_ms=end)
            socket.send_json({"type": "input_audio_buffer.commit"})
            events = until(socket, "transcript.flushed")
    final, flushed = events
    assert final["final"] and final["id"] == draft["id"]
    assert (final["start_ms"], final["end_ms"], final["text"]) == (
        draft["start_ms"], end, draft["text"]
    )
    assert flushed["until_ms"] == end
    preview, prefix, speech = uploads
    assert tone(100, 100) in prefix and tone(100, 100) not in speech
    assert tone(1000) in preview and tone(2800) in speech


@pytest.mark.parametrize(
    ("kind", "model", "limit_ms"),
    [("deepseek", "deepseek-asr", 115_000), ("glm", "glm-asr-2512", 28_000)],
)
def test_whole_takes_are_cut_before_exceeding_the_providers_clip_cap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kind: str, model: str, limit_ms: int
) -> None:
    provider = Provider(monkeypatch)
    with TestClient(create_app(settings_for(tmp_path))) as client:
        configure_dictation(client, kind, model, stream=False)
        with client.websocket_connect(url(extra="&purpose=dictation"), headers=SIDECAR) as socket:
            assert socket.receive_json()["live"] == "whole"
            end = talk(socket, tone(limit_ms + 200), step_ms=2000)
            socket.send_json({"type": "input_audio_buffer.commit"})
            first, last, flushed = until(socket, "transcript.flushed")
    assert (first["start_ms"], first["end_ms"]) == (0, limit_ms)
    assert (last["start_ms"], last["end_ms"]) == (limit_ms, end)
    assert flushed["until_ms"] == end and len(provider.requests) == 2


def test_pieces_are_written_one_at_a_time_in_order_even_when_the_first_is_slow(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, pauses: None
) -> None:
    Provider(monkeypatch, slow_first=0.4)
    with TestClient(create_app(settings_for(tmp_path))) as client:
        use(client, "compatible")
        with client.websocket_connect(url(), headers=SIDECAR) as socket:
            socket.receive_json()
            talk(socket, tone(1500), silence(800), tone(1500), silence(800))
            socket.send_json({"type": "input_audio_buffer.commit"})
            events = until(socket, "transcript.flushed")
    texts = [e["text"] for e in events if e["type"] == "transcript.piece"]
    assert texts == ["text 1", "text 2"]


def test_without_the_model_file_fixed_blocks_are_used_and_said_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    Provider(monkeypatch)
    monkeypatch.setattr(realtime, "_warned_no_pause_model", False)
    caplog.set_level(logging.WARNING, logger="gunther.realtime")
    with TestClient(create_app(settings_for(tmp_path))) as client:
        use(client, "compatible")
        for _ in range(2):
            with client.websocket_connect(url(), headers=SIDECAR) as socket:
                ready = socket.receive_json()
                assert ready["live"] == "segments-fixed"
                talk(socket, silence(3500))  # silence still goes up in a fixed block
                piece = socket.receive_json()
                assert piece["start_ms"] == 0 and piece["end_ms"] == 3200
    warnings = [r for r in caplog.records if "pause-detection" in r.getMessage()]
    assert len(warnings) == 1


def test_the_minute_check_is_off_by_default_and_can_be_enabled_for_recording(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, pauses: None
) -> None:
    Provider(monkeypatch)
    with TestClient(create_app(settings_for(tmp_path))) as client:
        recording_id = start_recording(client)
        extra = f"&recording_id={recording_id}"
        use(client, "sensevoice")
        with client.websocket_connect(url(extra=extra), headers=SIDECAR) as socket:
            assert socket.receive_json()["check_again"] is False
        use(client, "compatible")
        with client.websocket_connect(url(extra=extra), headers=SIDECAR) as socket:
            assert socket.receive_json()["check_again"] is False
        saved = client.get("/api/settings/speech", headers=SIDECAR).json()
        roles = {
            "recording": {**saved["roles"][0], "check_again": True},
            "dictation": saved["roles"][1],
        }
        roles["recording"].pop("id", None)
        roles["dictation"].pop("id", None)
        saved_roles = client.put(
            "/api/settings/speech/roles", headers=SIDECAR, json={"roles": roles}
        )
        assert saved_roles.status_code == 200
        with client.websocket_connect(url(extra=extra), headers=SIDECAR) as socket:
            assert socket.receive_json()["check_again"] is True
