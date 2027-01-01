"""Live sentences from Qwen's streaming model, heard through a fake upstream socket.

The fake speaks the real flow (run-task, task-started, binary PCM, result-generated,
finish-task, task-finished) on localhost, so no test touches the network.
"""

import asyncio
import base64
import json
import logging
import sys
import threading
import time
import wave
from collections.abc import Callable, Iterator
from concurrent.futures import Future
from contextlib import contextmanager
from io import BytesIO
from pathlib import Path
from typing import Any

import httpx
import numpy as np
import pytest
from fastapi.testclient import TestClient
from starlette.websockets import WebSocket, WebSocketDisconnect
from websockets.asyncio.server import serve
from websockets.exceptions import ConnectionClosed
from websockets.protocol import State

from gunther import realtime, speech_api, transcription
from gunther.config import Settings
from gunther.main import create_app
from gunther.qwen_stream import (
    BYTES_PER_MS,
    Pcm16Resampler,
    format_context_turns,
    join_sentences_text,
    resample_pcm16,
    run_task_message,
    split_sentences,
    stream_url,
)
from gunther.speech_registry import is_duplex_stream, qwen_live_id, qwen_upload_id
from gunther.transcription import build_asr_hints

SIDECAR_TOKEN = "sidecar-token-for-tests"
SIDECAR = {"X-Gunther-Token": SIDECAR_TOKEN}
KEY = "sk-test-key-1234"
FRAME = 3_200  # 100 ms of 16 kHz audio


class FakeQwen:
    """A Qwen live socket on localhost that answers a scripted sentence in every task.

    In a task: a draft after the 2nd frame, a final sentence after the 4th (times count
    from the task's start, like the real service). ``mode`` can be "refuse" (run-task
    fails) or "silent" (run-task is never answered). ``drop_at`` closes the first real
    task's connection after that many frames.
    """

    def __init__(
        self,
        mode: str = "ok",
        drop_at: int | None = None,
        draft_at: int | None = 2,
        finals: bool = True,
        never_finish: bool = False,
        hold_start: bool = False,
        empty_final: bool = False,
    ) -> None:
        self.finals = finals
        self.never_finish = never_finish
        self.mode = mode
        self.drop_at = drop_at
        self.draft_at = draft_at
        self.empty_final = empty_final
        self.tasks: list[dict[str, Any]] = []
        self.connections = 0
        self.loop = asyncio.new_event_loop()
        self.start_gate = asyncio.Event()
        self.stop_event = asyncio.Event()
        ready: Future[int] = Future()

        def serve_forever() -> None:
            asyncio.set_event_loop(self.loop)

            async def run() -> None:
                if not hold_start:
                    self.start_gate.set()
                async with serve(self.handle, "127.0.0.1", 0) as server:
                    ready.set_result(server.sockets[0].getsockname()[1])
                    await self.stop_event.wait()

            try:
                self.loop.run_until_complete(run())
            except Exception as error:
                if ready.done():
                    raise
                ready.set_exception(error)
            finally:
                self.loop.close()

        self.thread = threading.Thread(target=serve_forever, daemon=True)
        self.thread.start()
        self.port = ready.result(timeout=5)

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def real_tasks(self) -> list[dict[str, Any]]:
        """Filter out empty tasks when checking replayed audio."""

        return [task for task in self.tasks if task["frames"] > 0]

    @staticmethod
    def result(task_id: str, sentence: dict[str, Any]) -> str:
        return json.dumps(
            {
                "header": {"event": "result-generated", "task_id": task_id},
                "payload": {"output": {"sentence": sentence}},
            }
        )

    @staticmethod
    def event(task_id: str, name: str, **fields: str) -> str:
        return json.dumps({"header": {"event": name, "task_id": task_id, **fields}})

    def send(self, task: dict[str, Any], message: str) -> None:
        asyncio.run_coroutine_threadsafe(task["socket"].send(message), self.loop).result(timeout=5)

    def end(self, task: dict[str, Any], name: str = "task-finished") -> None:
        task["ended"] = True
        self.send(task, self.event(task["id"], name))

    def disconnect(self, task: dict[str, Any]) -> None:
        asyncio.run_coroutine_threadsafe(task["socket"].close(), self.loop).result(timeout=3)

    def wait_closed(self, task: dict[str, Any]) -> None:
        asyncio.run_coroutine_threadsafe(task["socket"].wait_closed(), self.loop).result(timeout=3)

    async def handle(self, socket) -> None:
        self.connections += 1
        task: dict[str, Any] | None = None
        async for message in socket:
            if isinstance(message, bytes):
                assert task is not None
                task["frames"] += 1
                task["bytes"] += len(message)
                task["pcm"].extend(message)
                if task["frames"] == self.draft_at:
                    await socket.send(
                        self.result(
                            task["id"],
                            {
                                "sentence_id": 1,
                                "text": "We'll use",
                                "begin_time": 0,
                                "end_time": self.draft_at * 100,
                            },
                        )
                    )
                if task["frames"] == 4 and self.finals:
                    words = [
                        {"text": "We'll", "punctuation": "", "begin_time": 0, "end_time": 100},
                        {"text": " use", "punctuation": "", "begin_time": 100, "end_time": 200},
                        {"text": " it", "punctuation": ".", "begin_time": 200, "end_time": 300},
                    ]
                    await socket.send(
                        self.result(
                            task["id"],
                            {
                                "sentence_id": 1,
                                "sentence_end": True,
                                "text": "" if self.empty_final else "We'll use it.",
                                "begin_time": 0,
                                "end_time": 300,
                                "words": [] if self.empty_final else words,
                            },
                        )
                    )
                if self.drop_at and not self.dropped and task["frames"] == self.drop_at:
                    self.dropped = True
                    await socket.close()
                    return
                continue
            data = json.loads(message)
            action = data["header"]["action"]
            if action == "run-task":
                assert task is None or task["ended"], "a new task overlapped the preceding task"
                task = {
                    "id": data["header"]["task_id"],
                    "payload": data["payload"],
                    "frames": 0,
                    "bytes": 0,
                    "pcm": bytearray(),
                    "finished": False,
                    "ended": False,
                    "socket": socket,
                }
                self.tasks.append(task)
                await self.start_gate.wait()
                if self.mode == "silent":
                    continue
                if self.mode == "refuse":
                    task["ended"] = True
                    message = self.event(
                        task["id"], "task-failed", error_message="url error, please check url"
                    )
                else:
                    message = self.event(task["id"], "task-started")
                try:
                    await socket.send(message)
                except ConnectionClosed:
                    return
            elif action == "finish-task" and task is not None:
                task["finished"] = True
                if self.never_finish:
                    continue
                task["ended"] = True
                await socket.send(self.event(task["id"], "task-finished"))

    dropped = False

    def stop(self) -> None:
        self.loop.call_soon_threadsafe(self.start_gate.set)
        self.loop.call_soon_threadsafe(self.stop_event.set)
        self.thread.join(timeout=5)


@pytest.fixture
def fake() -> Iterator[Callable[..., FakeQwen]]:
    made: list[FakeQwen] = []

    def make(**kwargs: Any) -> FakeQwen:
        server = FakeQwen(**kwargs)
        made.append(server)
        return server

    yield make
    for server in made:
        server.stop()


@contextmanager
def make_app(tmp_path: Path, server: FakeQwen, model: str, **job: Any) -> Iterator[TestClient]:
    settings = Settings(
        database_url=f"sqlite+pysqlite:///{tmp_path / 'gunther.sqlite'}",
        assets_dir=tmp_path / "assets",
        recordings_dir=tmp_path / "recordings",
        deepseek_api_key=None,
        auth_token=SIDECAR_TOKEN,
        processing_worker_enabled=False,
        service_settings_file=tmp_path / "service-settings.json",
    )
    with TestClient(create_app(settings)) as client:
        added = client.post(
            "/api/settings/speech/providers",
            headers=SIDECAR,
            json={"kind": "qwen", "apiKey": KEY, "baseUrl": server.url, "models": [model]},
        )
        assert added.status_code == 201
        roles = {
            "recording": {"model": f"qwen/{model}", "stream": True, **job},
            "dictation": {"model": f"qwen/{model}", "stream": False},
        }
        saved = client.put("/api/settings/speech/roles", headers=SIDECAR, json={"roles": roles})
        assert saved.status_code == 200
        yield client


def audio(milliseconds: int, rate: int = 16_000) -> str:
    return base64.b64encode(bytes(rate * 2 * milliseconds // 1000)).decode()


def wait_for(condition: Callable[[], bool], seconds: float = 5.0) -> None:
    deadline = time.monotonic() + seconds
    while not condition():
        assert time.monotonic() < deadline, "timed out"
        time.sleep(0.02)


V2 = "/api/recordings/live?protocol=2&sample_rate=16000&offset_ms={offset}"


def test_live_dictation_overrides_only_this_request_and_keeps_saved_jobs(tmp_path: Path, fake):
    server = fake()
    with make_app(tmp_path, server, "qwen-audio-3.1-asr-flash", stream=False) as client:
        with client.websocket_connect(
            V2.format(offset=0) + "&purpose=dictation&stream=true", headers=SIDECAR
        ) as socket:
            assert socket.receive_json()["live"] == "stream"
            socket.send_json({"type": "input_audio_buffer.append", "audio": audio(600)})
            draft, final = socket.receive_json(), socket.receive_json()
            assert draft["final"] is False and final["final"] is True
            assert draft["id"] == final["id"]
            socket.send_json({"type": "input_audio_buffer.commit"})
            assert socket.receive_json() == {"type": "transcript.flushed", "until_ms": 600}
        saved = client.get("/api/settings/speech", headers=SIDECAR).json()["roles"]
        assert all(role["stream"] is False for role in saved)
        # The runtime override is never applied to the Recorder, even if supplied.
        with client.websocket_connect(
            V2.format(offset=0) + "&stream=true", headers=SIDECAR
        ) as socket:
            assert socket.receive_json()["stream"] is False


@pytest.fixture(autouse=True)
def quick_reconnects(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(realtime, "RECONNECT_BACKOFF", (0.01, 0.01, 0.01, 0.01))


def test_drafts_and_a_final_share_an_id_and_times_follow_the_recording_clock(
    tmp_path: Path, fake
) -> None:
    server = fake()
    app = make_app(tmp_path, server, "qwen-audio-3.1-asr-flash")
    with (
        app as client,
        client.websocket_connect(V2.format(offset=60_000), headers=SIDECAR) as socket,
    ):
        ready = socket.receive_json()
        assert ready["live"] == "stream" and ready["protocol"] == 2
        socket.send_json(
            {"type": "input_audio_buffer.append", "audio": audio(600), "offset_ms": 60_000}
        )
        draft = socket.receive_json()
        final = socket.receive_json()
        assert draft["type"] == "transcript.piece" and draft["final"] is False
        assert draft["end_ms"] is None and draft["start_ms"] == 60_000
        assert "sentences" not in draft
        assert final["id"] == draft["id"] and final["final"] is True
        assert final["sentences"] == [
            {"start_ms": 60_000, "end_ms": 60_300, "text": "We'll use it."}
        ]

        # A pause finishes the task; the next audio starts a new one where it begins.
        socket.send_json({"type": "input_audio_buffer.commit"})
        wait_for(lambda: server.real_tasks()[0]["finished"])
        # Once the task has ended the client hears how far the commit reached.
        assert socket.receive_json() == {"type": "transcript.flushed", "until_ms": 60_600}
        socket.send_json(
            {"type": "input_audio_buffer.append", "audio": audio(600), "offset_ms": 75_000}
        )
        # The audio in between never arrived, and the client is told.
        gap = socket.receive_json()
        assert (gap["type"], gap["start_ms"], gap["end_ms"]) == ("transcript.gap", 60_600, 75_000)
        socket.receive_json()
        second = socket.receive_json()
        assert second["id"] != final["id"]
        assert second["sentences"][0]["start_ms"] == 75_000
        assert second["sentences"][0]["end_ms"] == 75_300
    assert len(server.real_tasks()) == 2
    # The streaming id goes to the socket, whichever of the pair was saved.
    assert {task["payload"]["model"] for task in server.tasks} == {
        "qwen-audio-3.1-asr-flash-streaming"
    }


def test_24_khz_stream_matches_the_mobile_v2_event_fixture(
    tmp_path: Path, fake, mobile_live_v2: dict[str, Any]
) -> None:
    server = fake()
    ready = mobile_live_v2["ready"]
    chunks = mobile_live_v2["chunks"]
    rate = mobile_live_v2["sample_rate"]
    first_offset = chunks[0]["offset_ms"]
    url = f"/api/recordings/live?protocol=2&sample_rate={rate}&offset_ms={first_offset - 100}"
    with (
        make_app(tmp_path, server, ready["model"]) as client,
        client.websocket_connect(url, headers=SIDECAR) as socket,
    ):
        assert socket.receive_json() == ready
        ids: dict[str, str] = {}
        for index, chunk in enumerate(chunks):
            socket.send_json(
                {
                    "type": "input_audio_buffer.append",
                    "audio": audio(chunk["duration_ms"], rate),
                    "offset_ms": chunk["offset_ms"],
                }
            )
            if index == 0:
                assert socket.receive_json() == {
                    "type": "transcript.gap",
                    "reason": "missing",
                    "start_ms": first_offset - 100,
                    "end_ms": first_offset,
                }
            for expected in chunk["events"]:
                actual = socket.receive_json()
                if "id" in actual:
                    actual["id"] = ids.setdefault(actual["id"], f"piece-{len(ids) + 1}")
                assert actual == expected
        socket.send_json({"type": "input_audio_buffer.commit"})
        assert socket.receive_json() == mobile_live_v2["commit"]
    assert len(server.real_tasks()) == 2
    for task, chunk in zip(server.real_tasks(), chunks, strict=True):
        # Mobile sends 24 kHz and the provider hears 16 kHz, within the resampler tail.
        assert abs(task["bytes"] - chunk["duration_ms"] * BYTES_PER_MS) <= BYTES_PER_MS


def test_empty_task_cleanup_does_not_hold_another_commit_or_resumed_pcm(
    tmp_path: Path, fake, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(realtime, "TASK_END_TIMEOUT", 3.0)
    server = fake(never_finish=True)
    app = make_app(tmp_path, server, "qwen-audio-3.1-asr-flash")
    with (
        app as client,
        client.websocket_connect(V2.format(offset=5_000), headers=SIDECAR) as socket,
    ):
        socket.receive_json()
        (task,) = server.tasks
        assert not task["finished"]
        socket.send_json({"type": "input_audio_buffer.commit"})
        assert socket.receive_json() == {"type": "transcript.flushed", "until_ms": 5_000}
        wait_for(lambda: task["finished"])
        assert task["bytes"] == 0

        socket.send_json({"type": "input_audio_buffer.commit"})
        assert socket.receive_json() == {"type": "transcript.flushed", "until_ms": 5_000}
        assert task["socket"].state == State.OPEN

        socket.send_json({"type": "input_audio_buffer.append", "audio": audio(400)})
        assert socket.receive_json()["final"] is False
        final = socket.receive_json()
        assert final["final"] and final["start_ms"] == 5_000
        assert task["socket"].state == State.OPEN
        socket.send_json({"type": "input_audio_buffer.commit"})
        wait_for(lambda: len(server.tasks) == 2 and server.tasks[1]["finished"])
        resumed = server.tasks[1]
        assert resumed["bytes"] == 4 * FRAME
        assert resumed["socket"] is not task["socket"]
        server.end(resumed)
        assert socket.receive_json() == {"type": "transcript.flushed", "until_ms": 5_400}
        socket.close()
        server.wait_closed(task)
    assert not task["ended"]  # The provider never acknowledged the unused task.


def test_an_expired_unused_task_restarts_only_when_pcm_arrives(
    tmp_path: Path, fake, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(realtime, "RECONNECT_BACKOFF", ())
    retired = threading.Event()
    settle = realtime._LiveStream._settle

    async def track_retirement(self, task, *args, **kwargs):
        await settle(self, task, *args, **kwargs)
        retired.set()

    monkeypatch.setattr(realtime._LiveStream, "_settle", track_retirement)
    server = fake()
    with (
        make_app(tmp_path, server, "qwen-audio-3.1-asr-flash") as client,
        client.websocket_connect(V2.format(offset=0), headers=SIDECAR) as socket,
    ):
        assert socket.receive_json()["live"] == "stream"
        (task,) = server.tasks
        server.end(task, "task-failed")
        assert retired.wait(3)
        assert len(server.tasks) == 1 and task["bytes"] == 0
        socket.send_json({"type": "input_audio_buffer.append", "audio": audio(400)})
        assert socket.receive_json()["final"] is False
        assert socket.receive_json()["final"] is True
        socket.send_json({"type": "input_audio_buffer.commit"})
        assert socket.receive_json() == {"type": "transcript.flushed", "until_ms": 400}
    assert len(server.tasks) == 2


@pytest.mark.parametrize(
    "early_audio", [False, True], ids=["disconnect", "append-commit-disconnect"]
)
def test_disconnect_while_waiting_for_task_started_closes_upstream(
    tmp_path: Path, fake, monkeypatch: pytest.MonkeyPatch, early_audio: bool
) -> None:
    server = fake(hold_start=True)
    published = []
    send = WebSocket.send_json

    async def capture(self, event, *args, **kwargs):
        published.append(event["type"])
        await send(self, event, *args, **kwargs)

    monkeypatch.setattr(WebSocket, "send_json", capture)
    with (
        make_app(tmp_path, server, "qwen-audio-3.1-asr-flash") as client,
        client.websocket_connect(V2.format(offset=0), headers=SIDECAR) as socket,
    ):
        wait_for(lambda: len(server.tasks) == 1)
        (task,) = server.tasks
        if early_audio:
            socket.send_json({"type": "input_audio_buffer.append", "audio": audio(100)})
            socket.send_json({"type": "input_audio_buffer.commit"})
        socket.close()
        server.wait_closed(task)
    assert task["bytes"] == 0 and not task["finished"]
    assert "service.ready" not in published


@pytest.mark.parametrize("limit", ["pcm", "controls"])
def test_overflowing_the_early_input_buffer_reports_an_error_and_closes(
    tmp_path: Path, fake, monkeypatch: pytest.MonkeyPatch, limit: str
) -> None:
    monkeypatch.setattr(realtime, "RETAIN_SECONDS", 0.1)
    monkeypatch.setattr(realtime, "EARLY_CONTROL_LIMIT", 2)
    server = fake(hold_start=True)
    with (
        make_app(tmp_path, server, "qwen-audio-3.1-asr-flash") as client,
        client.websocket_connect(V2.format(offset=0), headers=SIDECAR) as socket,
    ):
        wait_for(lambda: len(server.tasks) == 1)
        if limit == "pcm":
            for _ in range(2):
                socket.send_json({"type": "input_audio_buffer.append", "audio": audio(60)})
        else:
            for _ in range(3):
                socket.send_json({"type": "input_audio_buffer.commit"})
        event = socket.receive_json()
        assert event["type"] == "service.error" and event["code"] == "startup_buffer_full"
        with pytest.raises(WebSocketDisconnect):
            socket.receive_json()
        server.wait_closed(server.tasks[0])


def _expect_unheard_tail(socket: WebSocket) -> dict[str, Any]:
    assert socket.receive_json() == {
        "type": "transcript.gap",
        "start_ms": 200,
        "end_ms": 400,
        "reason": "connection",
    }
    return socket.receive_json()


def test_audio_without_finish_ack_promotes_draft_and_fails_when_empty(
    tmp_path: Path, fake, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(realtime, "TASK_END_TIMEOUT", 0.4)
    server = fake(finals=False, never_finish=True)
    with (
        make_app(tmp_path, server, "qwen-audio-3.1-asr-flash") as client,
        client.websocket_connect(V2.format(offset=0), headers=SIDECAR) as socket,
    ):
        socket.receive_json()
        socket.send_json({"type": "input_audio_buffer.append", "audio": audio(400), "offset_ms": 0})
        draft = socket.receive_json()
        socket.send_json({"type": "input_audio_buffer.commit"})
        wait_for(lambda: server.real_tasks()[0]["finished"])
        promoted = socket.receive_json()
        flushed = _expect_unheard_tail(socket)
        assert promoted["id"] == draft["id"] and promoted["final"] is True
        assert promoted["text"] == draft["text"]
        assert flushed == {"type": "transcript.flushed", "until_ms": 400}

    no_draft_dir = tmp_path / "no_draft"
    no_draft_dir.mkdir()
    no_draft_server = fake(draft_at=None, finals=False, never_finish=True)
    with (
        make_app(no_draft_dir, no_draft_server, "qwen-audio-3.1-asr-flash") as client,
        client.websocket_connect(V2.format(offset=0), headers=SIDECAR) as socket,
    ):
        socket.receive_json()
        socket.send_json(
            {"type": "input_audio_buffer.append", "audio": audio(400), "offset_ms": 0}
        )
        socket.send_json({"type": "input_audio_buffer.commit"})
        error = socket.receive_json()
        assert error["type"] == "service.error" and error["code"] == "finish_unconfirmed"
        with pytest.raises(WebSocketDisconnect) as disconnected:
            socket.receive_json()
        assert disconnected.value.code == 1011


@pytest.mark.parametrize("omitted", [None, ""])
def test_task_finished_without_task_id_flushes_while_other_task_id_is_ignored(
    tmp_path: Path, fake, monkeypatch: pytest.MonkeyPatch, omitted: str | None
) -> None:
    monkeypatch.setattr(realtime, "TASK_END_TIMEOUT", 1.5)
    server = fake(never_finish=True, draft_at=None, finals=False)
    with (
        make_app(tmp_path, server, "qwen-audio-3.1-asr-flash") as client,
        client.websocket_connect(V2.format(offset=0), headers=SIDECAR) as socket,
    ):
        assert socket.receive_json()["live"] == "stream"
        (task,) = server.tasks
        socket.send_json({"type": "input_audio_buffer.append", "audio": audio(100)})
        socket.send_json({"type": "input_audio_buffer.commit"})
        wait_for(lambda: task["finished"])
        server.send(task, server.event("unrelated-task", "task-finished"))
        header = (
            {"event": "task-finished"}
            if omitted is None
            else {
                "event": "task-finished",
                "task_id": omitted,
            }
        )
        server.send(task, json.dumps({"header": header}))
        assert socket.receive_json() == {"type": "transcript.flushed", "until_ms": 100}


@pytest.mark.parametrize("reply_text", ["对模型设定敏感是啥意思呀？", ""])
def test_finish_timeout_recovers_unconfirmed_audio_via_upload(
    tmp_path: Path, fake, monkeypatch: pytest.MonkeyPatch, reply_text: str
) -> None:
    monkeypatch.setattr(realtime, "TASK_END_TIMEOUT", 0.3)
    uploads: list[dict[str, Any]] = []

    def answer(request: httpx.Request) -> httpx.Response:
        uploads.append(json.loads(request.content))
        if not reply_text:
            return httpx.Response(400, json={"code": "ASR_RESPONSE_HAVE_NO_WORDS"})
        return httpx.Response(200, json={"output": {"text": reply_text}})

    server = fake(finals=False, never_finish=True)
    monkeypatch.setattr("gunther.main.AsrHttpTransport", lambda: httpx.MockTransport(answer))
    with (
        make_app(tmp_path, server, "qwen-audio-3.1-asr-flash") as client,
        client.websocket_connect(V2.format(offset=0), headers=SIDECAR) as socket,
    ):
        assert socket.receive_json()["live"] == "stream"
        first_task = server.tasks[0]
        socket.send_json({"type": "input_audio_buffer.append", "audio": audio(400)})
        draft = socket.receive_json()
        assert draft["type"] == "transcript.piece" and draft["final"] is False
        socket.send_json({"type": "input_audio_buffer.commit"})
        final = socket.receive_json()
        assert final["type"] == "transcript.piece" and final["final"] is True
        assert final["id"] == draft["id"]
        assert final["text"] == (reply_text or draft["text"])
        end_ms = 400 if reply_text else 200
        assert final["start_ms"] == 0 and final["end_ms"] == end_ms
        flushed = socket.receive_json() if reply_text else _expect_unheard_tail(socket)
        assert flushed == {"type": "transcript.flushed", "until_ms": 400}
        server.wait_closed(first_task)
    assert [item["model"] for item in uploads] == ["qwen-audio-3.1-asr-flash"]


def test_finish_wait_resets_on_results_and_skips_upload_for_duplex_only_model(
    tmp_path: Path, fake, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(realtime, "TASK_END_TIMEOUT", 0.35)
    uploads: list[httpx.Request] = []

    def answer(request: httpx.Request) -> httpx.Response:
        uploads.append(request)
        return httpx.Response(200, json={"output": {"text": "unexpected"}})

    server = fake(draft_at=None, finals=False, never_finish=True)
    monkeypatch.setattr("gunther.main.AsrHttpTransport", lambda: httpx.MockTransport(answer))
    with (
        make_app(tmp_path, server, "fun-asr-realtime") as client,
        client.websocket_connect(V2.format(offset=0), headers=SIDECAR) as socket,
    ):
        assert socket.receive_json()["live"] == "stream"
        (task,) = server.tasks
        socket.send_json({"type": "input_audio_buffer.append", "audio": audio(100)})
        socket.send_json({"type": "input_audio_buffer.commit"})
        wait_for(lambda: task["finished"])
        time.sleep(0.2)
        server.send(task, server.result(task["id"], {"sentence_id": 1, "text": "still going"}))
        draft = socket.receive_json()
        assert draft["text"] == "still going" and draft["final"] is False
        time.sleep(0.2)
        server.end(task)
        promoted = socket.receive_json()
        assert promoted["id"] == draft["id"] and promoted["final"] is True
        assert promoted["text"] == "still going"
        assert socket.receive_json() == {"type": "transcript.flushed", "until_ms": 100}

    duplex_dir = tmp_path / "duplex"
    duplex_dir.mkdir()
    with (
        make_app(duplex_dir, server, "fun-asr-realtime") as client,
        client.websocket_connect(V2.format(offset=0), headers=SIDECAR) as socket,
    ):
        assert socket.receive_json()["live"] == "stream"
        socket.send_json({"type": "input_audio_buffer.append", "audio": audio(100)})
        socket.send_json({"type": "input_audio_buffer.commit"})
        error = socket.receive_json()
        assert error["type"] == "service.error" and error["code"] == "finish_unconfirmed"
    assert uploads == []


@pytest.mark.parametrize("terminal", ["task-finished", "task-failed"])
def test_late_results_and_task_completion_precede_flush_after_exact_coverage(
    tmp_path: Path, fake, terminal: str
) -> None:
    server = fake(never_finish=True)
    with (
        make_app(tmp_path, server, "qwen-audio-3.1-asr-flash") as client,
        client.websocket_connect(V2.format(offset=5_000), headers=SIDECAR) as socket,
    ):
        assert socket.receive_json()["live"] == "stream"
        (task,) = server.tasks
        socket.send_json({"type": "input_audio_buffer.append", "audio": audio(100)})
        wait_for(lambda: task["bytes"] == FRAME)

        def final(number: int, text: str) -> None:
            sentence = {"sentence_id": number, "text": text, "sentence_end": True, "end_time": 100}
            server.send(task, server.result(task["id"], sentence))

        final(1, "first")
        piece = socket.receive_json()
        assert piece["final"] and piece["end_ms"] == 5_100
        socket.send_json({"type": "input_audio_buffer.commit"})
        socket.send_json({"type": "input_audio_buffer.commit"})
        wait_for(lambda: task["finished"])
        final(2, "late")
        assert socket.receive_json()["text"] == "late"
        server.end(task, terminal)
        for _ in range(2):
            assert socket.receive_json() == {"type": "transcript.flushed", "until_ms": 5_100}


def test_qwen_empty_final_promotes_draft_and_clears_slot(tmp_path: Path, fake) -> None:
    server = fake(empty_final=True)
    with (
        make_app(tmp_path, server, "qwen-audio-3.1-asr-flash") as client,
        client.websocket_connect(V2.format(offset=8_000), headers=SIDECAR) as socket,
    ):
        socket.receive_json()
        socket.send_json({"type": "input_audio_buffer.append", "audio": audio(400)})
        draft = socket.receive_json()
        promoted = socket.receive_json()
        assert draft["text"] and draft["final"] is False
        assert promoted["id"] == draft["id"] and promoted["final"] is True
        assert promoted["text"] == draft["text"]
        # Subsequent sentence with a different sid gets a brand-new monotonic ID.
        task = server.tasks[0]
        server.send(
            task,
            server.result(
                task["id"],
                {
                    "sentence_id": 2,
                    "sentence_end": True,
                    "text": "next sentence",
                    "begin_time": 300,
                    "end_time": 400,
                },
            ),
        )
        second = socket.receive_json()
        assert second["id"] != draft["id"] and second["text"] == "next sentence"
        socket.send_json({"type": "input_audio_buffer.commit"})
        assert socket.receive_json() == {"type": "transcript.flushed", "until_ms": 8_400}


def test_early_frames_go_onto_the_only_live_startup_task_in_order(tmp_path: Path, fake) -> None:
    server = fake(hold_start=True)
    early = b"\x01\x00" * 1_600
    later = b"\x02\x00" * 4_800
    with (
        make_app(tmp_path, server, "qwen-audio-3.1-asr-flash") as client,
        client.websocket_connect(V2.format(offset=0) + "&context=Terms", headers=SIDECAR) as socket,
    ):
        socket.send_json(
            {"type": "input_audio_buffer.append", "audio": base64.b64encode(early).decode()}
        )
        socket.send_json(
            {"type": "input_audio_buffer.append", "audio": base64.b64encode(later).decode()}
        )
        socket.send_json({"type": "input_audio_buffer.commit"})
        wait_for(lambda: len(server.tasks) == 1)
        (task,) = server.tasks
        assert task["payload"]["input"]["context"] == format_context_turns(
            build_asr_hints((), "Terms")[1]
        )
        assert task["bytes"] == 0 and not task["finished"]
        server.loop.call_soon_threadsafe(server.start_gate.set)
        ready = socket.receive_json()
        assert ready["type"] == "service.ready" and ready["live"] == "stream"
        assert socket.receive_json()["final"] is False
        assert socket.receive_json()["final"] is True
        assert socket.receive_json() == {"type": "transcript.flushed", "until_ms": 400}
    assert len(server.tasks) == 1 and task["pcm"] == early + later


def test_the_fallback_sends_v2_clients_final_pieces_on_the_recording_clock(
    tmp_path: Path, fake, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(realtime, "TASK_START_TIMEOUT", 0.3)
    texts = iter(["first piece", "second piece"])

    def answer(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"output": {"text": next(texts)}})

    server = fake(mode="refuse")
    app = make_app(tmp_path, server, "qwen-audio-3.1-asr-flash")
    monkeypatch.setattr("gunther.main.AsrHttpTransport", lambda: httpx.MockTransport(answer))
    with (
        app as client,
        client.websocket_connect(V2.format(offset=10_000), headers=SIDECAR) as socket,
    ):
        ready = socket.receive_json()
        assert ready["live"] == "segments-fixed" and ready["protocol"] == 2
        socket.send_json({"type": "input_audio_buffer.append", "audio": audio(3_200)})
        first = socket.receive_json()
        assert first["type"] == "transcript.piece" and first["final"] is True
        assert (first["start_ms"], first["end_ms"]) == (10_000, 13_200)
        assert first["sentences"] == [{"start_ms": 10_000, "end_ms": 13_200, "text": "first piece"}]
        socket.send_json({"type": "input_audio_buffer.append", "audio": audio(1_500)})
        socket.send_json({"type": "input_audio_buffer.commit"})
        second = socket.receive_json()
        assert (second["start_ms"], second["end_ms"]) == (13_200, 14_700)
        assert second["id"] != first["id"]
        assert socket.receive_json() == {"type": "transcript.flushed", "until_ms": 14_700}


def test_a_dropped_task_starts_again_where_the_last_final_ended(tmp_path: Path, fake) -> None:
    server = fake(drop_at=3)
    app = make_app(tmp_path, server, "qwen-audio-3.1-asr-flash")
    with (
        app as client,
        client.websocket_connect(V2.format(offset=60_000), headers=SIDECAR) as socket,
    ):
        socket.receive_json()
        socket.send_json(
            {"type": "input_audio_buffer.append", "audio": audio(600), "offset_ms": 60_000}
        )
        draft, replacement, final = [socket.receive_json() for _ in range(3)]
    assert draft["final"] is False and draft["text"]
    assert replacement["id"] == draft["id"] and replacement["final"] is False
    assert final["id"] == draft["id"]
    assert final["final"] is True and final["sentences"][0]["start_ms"] == 60_000
    assert server.connections == 2
    assert server.real_tasks()[1]["bytes"] == 6 * FRAME  # all of it was sent again


def test_disconnect_keeps_draft_visible_and_replays_unheard_audio(tmp_path: Path, fake) -> None:
    server = fake(draft_at=None, finals=False)
    pcm = b"\x01\x00\x02\x00" * 8_000
    with (
        make_app(tmp_path, server, "qwen-audio-3.1-asr-flash") as client,
        client.websocket_connect(V2.format(offset=0), headers=SIDECAR) as socket,
    ):
        assert socket.receive_json()["live"] == "stream"
        (task,) = server.tasks
        socket.send_json(
            {"type": "input_audio_buffer.append", "audio": base64.b64encode(pcm).decode()}
        )
        wait_for(lambda: task["bytes"] == len(pcm))
        draft = {"sentence_id": 1, "text": "late speech", "begin_time": 650}
        server.send(task, server.result(task["id"], draft))
        preview = socket.receive_json()
        assert preview["final"] is False and preview["start_ms"] == 650
        server.disconnect(task)

        wait_for(lambda: len(server.tasks) == 2 and server.tasks[1]["bytes"] == len(pcm))
        assert server.tasks[1]["pcm"] == pcm
        socket.send_json({"type": "input_audio_buffer.commit"})
        promoted = socket.receive_json()
        assert promoted["id"] == preview["id"] and promoted["final"] is True
        assert promoted["text"] == "late speech"
        assert socket.receive_json() == {"type": "transcript.flushed", "until_ms": 1_000}


def test_disconnect_after_a_word_timed_final_preserves_the_clients_replay(
    tmp_path: Path, fake
) -> None:
    server = fake(draft_at=None, finals=False)
    pcm = np.arange(19_200, dtype="<i2").tobytes()  # 1.2 s at 16 kHz
    with make_app(tmp_path, server, "qwen-audio-3.1-asr-flash") as client:
        with client.websocket_connect(V2.format(offset=0), headers=SIDECAR) as socket:
            assert socket.receive_json()["live"] == "stream"
            (task,) = server.tasks
            socket.send_json(
                {"type": "input_audio_buffer.append", "audio": base64.b64encode(pcm).decode()}
            )
            wait_for(lambda: task["bytes"] == len(pcm))
            final = {
                "sentence_id": 1,
                "sentence_end": True,
                "text": "confirmed",
                "end_time": 900,
                "words": [{"text": "confirmed", "begin_time": 0, "end_time": 300}],
            }
            server.send(task, server.result(task["id"], final))
            piece = socket.receive_json()
            assert piece["final"] and piece["end_ms"] == 300
            assert piece["sentences"] == [{"start_ms": 0, "end_ms": 300, "text": "confirmed"}]

            upstream_replay = pcm[900 * BYTES_PER_MS :]
            retained_ms = piece["end_ms"]
            for index, origin_ms in enumerate((0, 900)):
                task = server.tasks[index]
                draft = {
                    "sentence_id": 2,
                    "text": "pending",
                    "begin_time": 950 - origin_ms,
                    "end_time": 1100 - origin_ms,
                }
                server.send(task, server.result(task["id"], draft))
                preview = socket.receive_json()
                assert preview["final"] is False and preview["start_ms"] == 950
                server.disconnect(task)
                wait_for(
                    lambda next_index=index + 1: (
                        len(server.tasks) == next_index + 1
                        and server.tasks[next_index]["pcm"] == upstream_replay
                    )
                )

        retained = pcm[retained_ms * BYTES_PER_MS :]
        with client.websocket_connect(V2.format(offset=retained_ms), headers=SIDECAR) as socket:
            assert socket.receive_json()["live"] == "stream"
            socket.send_json(
                {
                    "type": "input_audio_buffer.append",
                    "audio": base64.b64encode(retained).decode(),
                    "offset_ms": retained_ms,
                }
            )
            socket.send_json({"type": "input_audio_buffer.commit"})
            assert socket.receive_json() == {"type": "transcript.flushed", "until_ms": 1_200}
    assert server.tasks[3]["pcm"] == pcm[300 * BYTES_PER_MS :]


def test_a_task_starting_between_milliseconds_replays_without_a_gap(tmp_path: Path, fake) -> None:
    server = fake(draft_at=None, finals=False)
    first = b"\x15\x00" * 341  # 682 bytes, or 21.3125 ms
    second = b"\x12\x00\x34\x00" * 3_200
    with (
        make_app(tmp_path, server, "qwen-audio-3.1-asr-flash") as client,
        client.websocket_connect(V2.format(offset=0), headers=SIDECAR) as socket,
    ):
        assert socket.receive_json()["live"] == "stream"
        socket.send_json(
            {"type": "input_audio_buffer.append", "audio": base64.b64encode(first).decode()}
        )
        socket.send_json({"type": "input_audio_buffer.commit"})
        assert socket.receive_json() == {"type": "transcript.flushed", "until_ms": 21}

        socket.send_json(
            {"type": "input_audio_buffer.append", "audio": base64.b64encode(second).decode()}
        )
        wait_for(lambda: len(server.tasks) == 2 and server.tasks[1]["pcm"] == second)
        server.disconnect(server.tasks[1])
        wait_for(lambda: len(server.tasks) == 3 and server.tasks[2]["pcm"] == second)
        socket.send_json({"type": "input_audio_buffer.commit"})
        assert socket.receive_json() == {"type": "transcript.flushed", "until_ms": 421}


@pytest.mark.parametrize("first_samples", [336, 341])
def test_final_on_fractional_origin_confirms_the_exact_byte_boundary(
    tmp_path: Path, fake, first_samples: int
) -> None:
    server = fake(draft_at=None, finals=False)
    first = b"\x15\x00" * first_samples
    second = b"\x22\x00" * 1_600  # exactly 100 ms (3,200 bytes)
    with (
        make_app(tmp_path, server, "qwen-audio-3.1-asr-flash") as client,
        client.websocket_connect(V2.format(offset=0), headers=SIDECAR) as socket,
    ):
        assert socket.receive_json()["live"] == "stream"
        socket.send_json(
            {"type": "input_audio_buffer.append", "audio": base64.b64encode(first).decode()}
        )
        socket.send_json({"type": "input_audio_buffer.commit"})
        assert socket.receive_json() == {"type": "transcript.flushed", "until_ms": 21}

        socket.send_json(
            {"type": "input_audio_buffer.append", "audio": base64.b64encode(second).decode()}
        )
        wait_for(lambda: len(server.tasks) == 2 and server.tasks[1]["pcm"] == second)
        final = {"sentence_id": 1, "text": "done", "sentence_end": True, "end_time": 100}
        server.send(server.tasks[1], server.result(server.tasks[1]["id"], final))
        piece = socket.receive_json()
        assert piece["final"] and piece["text"] == "done"

        server.never_finish = True
        socket.send_json({"type": "input_audio_buffer.commit"})
        wait_for(lambda: server.tasks[1]["finished"])
        server.disconnect(server.tasks[1])
        assert socket.receive_json() == {"type": "transcript.flushed", "until_ms": 121}
    assert len(server.tasks) == 2


def test_disconnect_after_queue_eviction_never_emits_blank_final(
    tmp_path: Path, fake, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(realtime, "RETAIN_SECONDS", 0.2)
    server = fake(draft_at=None, finals=False, never_finish=True)
    with (
        make_app(tmp_path, server, "qwen-audio-3.1-asr-flash") as client,
        client.websocket_connect(
            "/api/recordings/live?protocol=2&sample_rate=24000&offset_ms=0", headers=SIDECAR
        ) as socket,
    ):
        assert socket.receive_json()["live"] == "stream"
        socket.send_json({"type": "input_audio_buffer.append", "audio": audio(100, rate=24_000)})
        socket.send_json({"type": "input_audio_buffer.commit"})
        wait_for(lambda: server.tasks[0]["finished"])

        # Overflow the 200 ms retain window while task 1's finish reply is held.
        socket.send_json({"type": "input_audio_buffer.append", "audio": audio(350, rate=24_000)})
        gap = socket.receive_json()
        assert gap["type"] == "transcript.gap" and gap["reason"] == "connection"
        assert gap["end_ms"] > 100

        server.end(server.tasks[0])
        assert socket.receive_json() == {"type": "transcript.flushed", "until_ms": 100}

        wait_for(lambda: len(server.tasks) == 2 and server.tasks[1]["frames"] > 0)
        server.send(
            server.tasks[1],
            server.result(
                server.tasks[1]["id"],
                {"sentence_id": 7, "text": "Post-gap draft", "begin_time": 0},
            ),
        )
        draft = socket.receive_json()
        assert draft["type"] == "transcript.piece" and not draft["final"]
        server.disconnect(server.tasks[1])
        wait_for(lambda: len(server.tasks) == 3)
        socket.send_json({"type": "input_audio_buffer.commit"})
        event = socket.receive_json()
        assert not (event["type"] == "transcript.piece" and event["text"] == "")


@pytest.mark.parametrize("next_event", ["audio", "commit"])
def test_upstream_loss_after_full_coverage_stays_idle_until_pcm_or_commit(
    tmp_path: Path, fake, monkeypatch: pytest.MonkeyPatch, next_event: str
) -> None:
    server = fake()
    idle = threading.Event()
    drain = realtime._LiveStream._drain

    async def observe_idle(self):
        await drain(self)
        if self.task is None:
            idle.set()

    monkeypatch.setattr(realtime._LiveStream, "_drain", observe_idle)
    with (
        make_app(tmp_path, server, "qwen-audio-3.1-asr-flash") as client,
        client.websocket_connect(V2.format(offset=0), headers=SIDECAR) as socket,
    ):
        assert socket.receive_json()["live"] == "stream"
        (task,) = server.tasks
        socket.send_json({"type": "input_audio_buffer.append", "audio": audio(100)})
        wait_for(lambda: task["bytes"] == FRAME)
        final = {"sentence_id": 1, "text": "first", "sentence_end": True, "end_time": 100}
        server.send(task, server.result(task["id"], final))
        piece = socket.receive_json()
        assert piece["final"] and piece["end_ms"] == 100
        server.disconnect(task)
        assert idle.wait(3)
        assert len(server.tasks) == 1 and not task["finished"]

        if next_event == "audio":
            socket.send_json({"type": "input_audio_buffer.append", "audio": audio(400)})
            assert socket.receive_json()["final"] is False
            resumed = socket.receive_json()
            assert resumed["final"] and resumed["start_ms"] == 100
            socket.send_json({"type": "input_audio_buffer.commit"})
            assert socket.receive_json() == {"type": "transcript.flushed", "until_ms": 500}
        else:
            socket.send_json({"type": "input_audio_buffer.commit"})
            assert socket.receive_json() == {"type": "transcript.flushed", "until_ms": 100}


def test_a_stalled_live_socket_is_dropped_and_the_task_starts_again_on_a_new_one(
    tmp_path: Path, fake, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Qwen stops taking audio on the first socket (a starved machine or a stuck link): the
    # send times out, that socket is dropped, and the task runs again on a new one.
    monkeypatch.setattr(realtime, "SEND_TIMEOUT", 0.3)
    original = realtime.connect
    opened = {"count": 0}

    async def stalling_connect(*args: Any, **kwargs: Any):
        socket = await original(*args, **kwargs)
        opened["count"] += 1
        if opened["count"] == 1:
            real_send = socket.send
            frames = {"count": 0}

            async def send(message: Any, *rest: Any, **options: Any) -> None:
                if isinstance(message, bytes):
                    frames["count"] += 1
                    if frames["count"] >= 3:
                        await asyncio.sleep(3600)
                await real_send(message, *rest, **options)

            socket.send = send  # type: ignore[method-assign]
        return socket

    monkeypatch.setattr(realtime, "connect", stalling_connect)
    server = fake()
    app = make_app(tmp_path, server, "qwen-audio-3.1-asr-flash")
    with (
        app as client,
        client.websocket_connect(V2.format(offset=60_000), headers=SIDECAR) as socket,
    ):
        socket.receive_json()
        socket.send_json(
            {"type": "input_audio_buffer.append", "audio": audio(600), "offset_ms": 60_000}
        )
        final = None
        for _ in range(10):
            event = socket.receive_json()
            assert event["type"] != "transcript.gap"
            if event.get("final") and event["text"]:
                final = event
                break
    assert final is not None and final["sentences"][0]["start_ms"] == 60_000
    assert opened["count"] == 2


def test_audio_queued_past_the_limit_is_reported_as_a_gap(
    tmp_path: Path, fake, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(realtime, "RETAIN_SECONDS", 0.3)
    server = fake()
    with (
        make_app(tmp_path, server, "qwen-audio-3.1-asr-flash") as client,
        client.websocket_connect(V2.format(offset=0), headers=SIDECAR) as socket,
    ):
        socket.receive_json()
        socket.send_json({"type": "input_audio_buffer.append", "audio": audio(600), "offset_ms": 0})
        gap = socket.receive_json()
    assert gap == {"type": "transcript.gap", "start_ms": 0, "end_ms": 300, "reason": "connection"}


def test_audio_dropped_from_the_kept_copy_is_a_gap_when_a_task_has_to_start_again(
    tmp_path: Path, fake, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(realtime, "RETAIN_SECONDS", 0.3)
    server = fake(drop_at=7, finals=False)
    with (
        make_app(tmp_path, server, "qwen-audio-3.1-asr-flash") as client,
        client.websocket_connect(V2.format(offset=0), headers=SIDECAR) as socket,
    ):
        socket.receive_json()
        for start in (0, 300):
            socket.send_json(
                {"type": "input_audio_buffer.append", "audio": audio(300), "offset_ms": start}
            )
            wait_for(lambda s=start: sum(t["frames"] for t in server.real_tasks()) >= s // 100 + 3)
        socket.send_json(
            {"type": "input_audio_buffer.append", "audio": audio(100), "offset_ms": 600}
        )
        events = [socket.receive_json() for _ in range(3)]
    # The first 300 ms had been trimmed from the kept copy when the connection dropped.
    gaps = [event for event in events if event["type"] == "transcript.gap"]
    assert gaps == [
        {"type": "transcript.gap", "start_ms": 0, "end_ms": 300, "reason": "connection"}
    ]


def test_run_task_carries_only_title_and_vocabulary_never_prior_transcript(
    tmp_path: Path, fake
) -> None:
    server = fake()
    app = make_app(tmp_path, server, "qwen-audio-3.1-asr-flash")
    title = "x" * 500
    with (
        app as client,
        client.websocket_connect(V2.format(offset=0) + f"&context={title}", headers=SIDECAR) as s,
    ):
        assert s.receive_json()["live"] == "stream"
        assert len(server.tasks) == 1 and not server.tasks[0]["finished"]
        s.send_json({"type": "input_audio_buffer.append", "audio": audio(600), "offset_ms": 0})
        s.receive_json()
        s.receive_json()
        s.send_json({"type": "input_audio_buffer.commit"})
        wait_for(lambda: server.real_tasks()[0]["finished"])
        s.send_json({"type": "input_audio_buffer.append", "audio": audio(100), "offset_ms": 700})
        wait_for(lambda: len(server.real_tasks()) == 2)
    first, second = (task["payload"]["input"]["context"] for task in server.real_tasks())
    texts = [[turn["content"][0]["text"] for turn in turns] for turns in (first, second)]
    assert texts[0] == ["x" * 400]
    assert texts[1] == ["x" * 400]
    assert all("We'll use it." not in t for t in texts[1])


@pytest.mark.parametrize("mode", ["refuse", "silent", "connect-error", "connect-timeout"])
def test_live_start_failure_falls_back_once_and_keeps_early_frames_in_order(
    tmp_path: Path, fake, monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    monkeypatch.setattr(realtime, "TASK_START_TIMEOUT", 0.3)
    uploads: list[dict] = []

    def answer(request: httpx.Request) -> httpx.Response:
        uploads.append(json.loads(request.content))
        return httpx.Response(200, json={"output": {"text": "piece"}})

    server = fake(mode=mode, hold_start=True)
    cancelled = threading.Event()
    if mode == "connect-error":
        allow_failure = threading.Event()

        async def refused_connection(*args, **kwargs):
            assert await asyncio.to_thread(allow_failure.wait, 3)
            raise OSError("connection refused")

        monkeypatch.setattr(realtime, "connect", refused_connection)
    elif mode == "connect-timeout":
        monkeypatch.setattr(realtime, "LIVE_SETUP_TIMEOUT", 0.3)

        async def stalled_connection(*args, **kwargs):
            try:
                await asyncio.Event().wait()
            finally:
                cancelled.set()

        monkeypatch.setattr(realtime, "connect", stalled_connection)
    app = make_app(tmp_path, server, "qwen-audio-3.1-asr-flash")
    monkeypatch.setattr("gunther.main.AsrHttpTransport", lambda: httpx.MockTransport(answer))
    first, second = b"\x01\x00" * 16_000, b"\x02\x00" * 16_000
    with (
        app as client,
        client.websocket_connect(V2.format(offset=1_000), headers=SIDECAR) as socket,
    ):
        started = time.monotonic()
        for pcm, start in ((first, 1_000), (second, 2_000)):
            socket.send_json(
                {
                    "type": "input_audio_buffer.append",
                    "audio": base64.b64encode(pcm).decode(),
                    "offset_ms": start,
                }
            )
            socket.send_json({"type": "input_audio_buffer.commit"})
        if mode == "connect-error":
            allow_failure.set()
        elif mode == "connect-timeout":
            assert cancelled.wait(2)
        else:
            server.loop.call_soon_threadsafe(server.start_gate.set)
        ready = socket.receive_json()
        assert ready["type"] == "service.ready" and ready["live"] == "segments-fixed"
        if mode == "connect-timeout":
            assert time.monotonic() - started < 2
        for start in (1_000, 2_000):
            event = socket.receive_json()
            assert event["type"] == "transcript.piece" and event["text"] == "piece"
            assert event["start_ms"] == start
            assert socket.receive_json() == {"type": "transcript.flushed", "until_ms": start + 1000}
    assert len(server.tasks) == (0 if mode.startswith("connect-") else 1)
    for request, pcm in zip(uploads, (first, second), strict=True):
        assert request["model"] == "qwen-audio-3.1-asr-flash"
        data = request["input"]["messages"][-1]["content"][0]["input_audio"]["data"]
        with wave.open(BytesIO(base64.b64decode(data.split(",", 1)[1]))) as wav:
            assert wav.readframes(wav.getnframes()) == pcm


def test_a_saved_streaming_id_uploads_without_the_suffix(
    tmp_path: Path, fake, monkeypatch: pytest.MonkeyPatch
) -> None:
    uploads: list[dict] = []

    def answer(request: httpx.Request) -> httpx.Response:
        uploads.append(json.loads(request.content))
        return httpx.Response(200, json={"output": {"text": "hello"}})

    server = fake()
    app = make_app(tmp_path, server, "qwen-audio-3.1-asr-flash-streaming")
    monkeypatch.setattr("gunther.main.AsrHttpTransport", lambda: httpx.MockTransport(answer))
    with app as client:
        with client.websocket_connect(
            "/api/recordings/live?purpose=dictation", headers=SIDECAR
        ) as socket:
            assert socket.receive_json()["stream"] is False
            socket.send_json({"type": "input_audio_buffer.append", "audio": audio(500, 24_000)})
            socket.send_json({"type": "input_audio_buffer.commit"})
            assert socket.receive_json()["text"] == "hello"
        # Recording still goes live, on the same id.
        with client.websocket_connect("/api/recordings/live", headers=SIDECAR) as socket:
            assert socket.receive_json()["live"] == "stream"
    assert [upload["model"] for upload in uploads] == ["qwen-audio-3.1-asr-flash"]
    assert server.tasks[0]["payload"]["model"] == "qwen-audio-3.1-asr-flash-streaming"


def test_the_two_ids_of_a_qwen_model_are_one_choice() -> None:
    assert qwen_live_id("qwen-audio-3.1-asr-flash") == "qwen-audio-3.1-asr-flash-streaming"
    assert (
        qwen_live_id("qwen-audio-3.1-asr-flash-streaming") == "qwen-audio-3.1-asr-flash-streaming"
    )
    assert qwen_upload_id("qwen-audio-3.1-asr-flash-streaming") == "qwen-audio-3.1-asr-flash"
    assert qwen_upload_id("qwen-audio-3.1-asr-flash") == "qwen-audio-3.1-asr-flash"
    assert is_duplex_stream("qwen", "qwen-audio-3.1-asr-flash-streaming")
    assert not is_duplex_stream("qwen", "qwen-audio-3.1-asr-flash")
    assert not is_duplex_stream("compatible", "whisper-streaming")
    # A realtime Fun-ASR id is already a live id and is left alone.
    assert qwen_live_id("fun-asr-realtime") == "fun-asr-realtime"


def test_test_connection_checks_both_halves_of_the_pair(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from gunther.service_settings import CheckResult

    async def listed(url, key, name, *, key_optional=False):
        return CheckResult(True, "Connected, and the key works."), ["qwen-plus"]

    outcomes = {"upload": None, "live": None}

    async def upload(client, base_url, api_key, model):
        return outcomes["upload"]

    async def live(base_url, api_key, model):
        outcomes["asked_live"] = model
        return outcomes["live"]

    monkeypatch.setattr(speech_api, "list_models", listed)
    monkeypatch.setattr(speech_api, "try_qwen_model", upload)
    monkeypatch.setattr(speech_api, "try_qwen_live", live)
    settings = Settings(
        database_url=f"sqlite+pysqlite:///{tmp_path / 'gunther.sqlite'}",
        assets_dir=tmp_path / "assets",
        recordings_dir=tmp_path / "recordings",
        auth_token=SIDECAR_TOKEN,
        service_settings_file=tmp_path / "service-settings.json",
    )
    with TestClient(create_app(settings)) as client:
        client.post(
            "/api/settings/speech/providers",
            headers=SIDECAR,
            json={"kind": "qwen", "apiKey": KEY, "models": ["qwen-audio-3.1-asr-flash"]},
        )

        def check() -> dict[str, Any]:
            return client.post(
                "/api/settings/speech/providers/qwen/test", headers=SIDECAR, json={}
            ).json()

        result = check()
        assert result["ok"] and result["warning"] is None
        outcomes["live"] = "no answer to run-task within 10 seconds"
        result = check()  # only the upload half works
        assert result["ok"]
        note = result["warning"]
        assert note == (
            "qwen-audio-3.1-asr-flash: live text isn't available for this model; "
            "recording will send short pieces instead."
        )
        outcomes["upload"] = "qwen-audio-3.1-asr-flash: Qwen has no model with this id."
        outcomes.pop("asked_live")
        failed = check()
        assert failed["ok"] is False and failed["warning"] is None
        assert outcomes["upload"] in failed["message"]
        assert outcomes["asked_live"] == "qwen-audio-3.1-asr-flash-streaming"


def test_the_live_check_reports_a_refusal_and_a_silence_plainly(
    fake, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(realtime, "TASK_START_TIMEOUT", 0.3)

    async def check(server: FakeQwen) -> str | None:
        return await realtime.try_qwen_live(server.url, KEY, "qwen-audio-3.1-asr-flash")

    server = fake()
    assert asyncio.run(check(server)) is None
    (task,) = server.tasks
    assert task["finished"] and task["ended"] and task["bytes"] == 0
    refused = asyncio.run(check(fake(mode="refuse")))
    assert refused and "refused" in refused and "url error" not in refused
    silent = asyncio.run(check(fake(mode="silent")))
    assert silent and "no answer" in silent


def test_silence_answered_with_an_empty_400_is_empty_text_but_other_400s_are_errors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def response(status: int, body: str) -> httpx.Response:
        return httpx.Response(status, content=body.encode())

    assert transcription.qwen_heard_nothing(response(400, "{}"), allow_empty_object=True)
    assert not transcription.qwen_heard_nothing(response(400, "{}"), allow_empty_object=False)
    assert transcription.qwen_heard_nothing(
        response(400, '{"message": "ASR_RESPONSE_HAVE_NO_WORDS"}')
    )
    assert not transcription.qwen_heard_nothing(response(400, '{"message": "boom"}'))
    assert not transcription.qwen_heard_nothing(response(500, "{}"))

    body = {"text": "{}"}

    def answer(request: httpx.Request) -> httpx.Response:
        return response(400, body["text"])

    monkeypatch.setattr("gunther.main.AsrHttpTransport", lambda: httpx.MockTransport(answer))

    async def probe(model: str) -> str | None:
        async with httpx.AsyncClient(transport=httpx.MockTransport(answer)) as client:
            return await transcription.try_qwen_model(client, "https://qwen.example", KEY, model)

    assert asyncio.run(probe("qwen-audio-3.0-asr-flash")) is None
    assert asyncio.run(probe("qwen-audio-3.1-asr-flash")) is not None
    settings = Settings(
        database_url=f"sqlite+pysqlite:///{tmp_path / 'gunther.sqlite'}",
        assets_dir=tmp_path / "assets",
        recordings_dir=tmp_path / "recordings",
        auth_token=SIDECAR_TOKEN,
        stt_provider="qwen",
        qwen_stt_api_key=KEY,
        qwen_stt_model="qwen-audio-3.0-asr-flash",
        service_settings_file=tmp_path / "service-settings.json",
    )
    with TestClient(create_app(settings)) as client:
        roles = {"recording": {"model": "qwen/qwen-audio-3.0-asr-flash", "stream": False}}
        client.put("/api/settings/speech/roles", headers=SIDECAR, json={"roles": roles})
        silence = audio(4_000, 24_000)
        with client.websocket_connect("/api/recordings/live", headers=SIDECAR) as socket:
            socket.receive_json()
            socket.send_json({"type": "input_audio_buffer.append", "audio": silence})
            socket.send_json({"type": "input_audio_buffer.commit"})
            # An empty result emits no piece. A provider error is still reported.
            assert socket.receive_json()["type"] == "transcript.flushed"
            body["text"] = '{"message": "boom"}'
            socket.send_json({"type": "input_audio_buffer.append", "audio": silence})
            socket.send_json({"type": "input_audio_buffer.commit"})
            event = socket.receive_json()
    assert event["type"] == "service.error" and event["code"] == "segment_failed"


def test_resampling_24k_to_16k_keeps_the_tone_and_two_thirds_of_the_samples() -> None:
    seconds = 1
    t = np.arange(24_000 * seconds) / 24_000
    tone = (np.sin(2 * np.pi * 440 * t) * 10_000).astype("<i2")
    out = np.frombuffer(resample_pcm16(tone.tobytes(), 24_000, 16_000), dtype="<i2")
    assert abs(len(out) - 16_000) <= 32
    middle = out[1_000:-1_000].astype(float)
    assert 6_500 < np.abs(middle).max() / 1.0 < 10_500
    freq = np.argmax(np.abs(np.fft.rfft(middle))) * 16_000 / len(middle)
    assert abs(freq - 440) < 5
    # Fed in pieces (even with an odd byte count) it gives the same samples.
    resampler = Pcm16Resampler(24_000, 16_000)
    raw = tone.tobytes()
    pieces = b"".join(resampler.feed(raw[i : i + 1_001]) for i in range(0, len(raw), 1_001))
    assert len(pieces) == len(out) * 2
    assert np.abs(np.frombuffer(pieces, dtype="<i2")[:100] - out[:100]).max() <= 1


def test_a_high_tone_is_removed_before_downsampling_not_folded_back() -> None:
    t = np.arange(24_000) / 24_000
    tone = (np.sin(2 * np.pi * 11_000 * t) * 10_000).astype("<i2")  # above 8 kHz
    out = np.frombuffer(resample_pcm16(tone.tobytes(), 24_000, 16_000), dtype="<i2")
    assert np.abs(out[500:-500]).max() < 1_500


def test_sentences_come_from_word_times_and_ending_marks() -> None:
    words = [
        {"text": "梯度", "punctuation": "", "begin_time": 0, "end_time": 400},
        {"text": "下降。", "punctuation": "", "begin_time": 400, "end_time": 900},
        {"text": "Then", "punctuation": "", "begin_time": 1_500, "end_time": 1_700},
        {"text": " why", "punctuation": "?", "begin_time": 1_700, "end_time": 2_000},
        {"text": " so", "punctuation": "", "begin_time": 2_100, "end_time": 2_200},
        {"text": "", "punctuation": "", "begin_time": 2_200, "end_time": 2_300},
        {"text": "skipped", "punctuation": "", "begin_time": None, "end_time": None},
    ]
    assert split_sentences(words, offset_ms=10_000) == [
        {"start_ms": 10_000, "end_ms": 10_900, "text": "梯度下降。"},
        {"start_ms": 11_500, "end_ms": 12_000, "text": "Then why?"},
        {"start_ms": 12_100, "end_ms": 12_300, "text": "so"},
    ]
    assert split_sentences([{"text": "", "punctuation": "", "begin_time": 0}]) == []


def test_build_asr_hints_and_format_context_turns_pack_whole_terms() -> None:
    _, title_turns = build_asr_hints((), "a" * 500)
    assert [t["content"][0]["text"] for t in format_context_turns(title_turns)] == ["a" * 400]
    assert format_context_turns([]) == []
    _, vocab_turns = build_asr_hints(["alpha", "beta", "gamma" * 16], title="My Lecture")
    texts = [turn["content"][0]["text"] for turn in format_context_turns(vocab_turns)]
    assert texts == ["alpha, beta, " + "gamma" * 16, "My Lecture"]
    assert all(len(text) <= 400 for text in texts)


def test_canonical_text_fallback_preserves_spaces_when_words_merge(tmp_path: Path, fake) -> None:
    server = fake(draft_at=None, finals=False)
    with (
        make_app(tmp_path, server, "qwen-audio-3.1-asr-flash") as client,
        client.websocket_connect(V2.format(offset=0), headers=SIDECAR) as socket,
    ):
        socket.receive_json()
        (task,) = server.tasks
        socket.send_json({"type": "input_audio_buffer.append", "audio": audio(400)})
        wait_for(lambda: task["bytes"] == 4 * FRAME)
        server.send(
            task,
            server.result(
                task["id"],
                {
                    "sentence_id": 1,
                    "sentence_end": True,
                    "text": "ice cream",
                    "begin_time": 0,
                    "end_time": 400,
                    "words": [
                        {"text": "ice", "begin_time": 0, "end_time": 200},
                        {"text": "cream", "begin_time": 200, "end_time": 400},
                    ],
                },
            ),
        )
        final = socket.receive_json()
    assert final["text"] == "ice cream"
    assert final["sentences"] == [{"start_ms": 0, "end_ms": 400, "text": "ice cream"}]


def test_duplicate_final_is_suppressed_and_replay_keeps_longer_draft(tmp_path: Path, fake) -> None:
    server = fake(draft_at=None, finals=False)
    with (
        make_app(tmp_path, server, "qwen-audio-3.1-asr-flash") as client,
        client.websocket_connect(V2.format(offset=0), headers=SIDECAR) as socket,
    ):
        socket.receive_json()
        (task1,) = server.tasks
        socket.send_json({"type": "input_audio_buffer.append", "audio": audio(400)})
        wait_for(lambda: task1["bytes"] == 4 * FRAME)
        dup_final = {
            "sentence_id": 1,
            "sentence_end": True,
            "text": "once only",
            "begin_time": 0,
            "end_time": 200,
        }
        server.send(task1, server.result(task1["id"], dup_final))
        server.send(task1, server.result(task1["id"], dup_final))
        first = socket.receive_json()
        assert first["final"] is True and first["text"] == "once only"

        # Publish a draft with explicit end_time on task 1, drop, send an earlier-frontier
        # replay partial (held), then a catching-up partial (accepted).
        server.send(
            task1,
            server.result(
                task1["id"],
                {
                    "sentence_id": 2,
                    "text": "longer live draft text",
                    "begin_time": 200,
                    "end_time": 400,
                },
            ),
        )
        long_draft = socket.receive_json()
        assert long_draft["text"] == "longer live draft text"
        server.disconnect(task1)
        wait_for(lambda: len(server.tasks) == 2 and server.tasks[1]["bytes"] == 2 * FRAME)
        task2 = server.tasks[1]
        server.send(
            task2,
            server.result(
                task2["id"],
                {"sentence_id": 1, "text": "early", "begin_time": 0, "end_time": 100},
            ),
        )
        server.send(
            task2,
            server.result(
                task2["id"],
                {
                    "sentence_id": 1,
                    "text": "longer live draft text complete",
                    "begin_time": 0,
                    "end_time": 200,
                },
            ),
        )
        caught_up = socket.receive_json()
        assert caught_up["id"] == long_draft["id"]
        assert caught_up["text"] == "longer live draft text complete"


def test_replay_accepts_shorter_corrected_final_covering_same_audio(tmp_path: Path, fake) -> None:
    server = fake(draft_at=None, finals=False)
    with (
        make_app(tmp_path, server, "qwen-audio-3.1-asr-flash") as client,
        client.websocket_connect(V2.format(offset=0), headers=SIDECAR) as socket,
    ):
        socket.receive_json()
        (task1,) = server.tasks
        socket.send_json({"type": "input_audio_buffer.append", "audio": audio(600)})
        wait_for(lambda: task1["bytes"] == 6 * FRAME)
        server.send(
            task1,
            server.result(
                task1["id"],
                {
                    "sentence_id": 1,
                    "text": "we will probably be using this one right here",
                    "begin_time": 0,
                    "end_time": 600,
                },
            ),
        )
        draft = socket.receive_json()
        assert draft["final"] is False
        server.disconnect(task1)
        wait_for(lambda: len(server.tasks) == 2 and server.tasks[1]["bytes"] == 6 * FRAME)
        task2 = server.tasks[1]
        server.send(
            task2,
            server.result(
                task2["id"],
                {
                    "sentence_id": 1,
                    "sentence_end": True,
                    "text": "we'll use this",
                    "begin_time": 0,
                    "end_time": 600,
                },
            ),
        )
        final = socket.receive_json()
    assert final["id"] == draft["id"]
    assert final["final"] is True
    assert final["text"] == "we'll use this"


def test_replay_keeps_preserved_draft_on_empty_or_incomplete_final(tmp_path: Path, fake) -> None:
    server = fake(draft_at=None, finals=False)
    with (
        make_app(tmp_path, server, "qwen-audio-3.1-asr-flash") as client,
        client.websocket_connect(V2.format(offset=0), headers=SIDECAR) as socket,
    ):
        socket.receive_json()
        (task1,) = server.tasks
        socket.send_json({"type": "input_audio_buffer.append", "audio": audio(600)})
        wait_for(lambda: task1["bytes"] == 6 * FRAME)
        server.send(
            task1,
            server.result(
                task1["id"],
                {
                    "sentence_id": 1,
                    "text": "preserved draft words",
                    "begin_time": 0,
                    "end_time": 600,
                },
            ),
        )
        draft = socket.receive_json()
        server.disconnect(task1)
        wait_for(lambda: len(server.tasks) == 2 and server.tasks[1]["bytes"] == 6 * FRAME)
        task2 = server.tasks[1]
        # An early empty final (0..200ms) must NOT promote the 0..600ms preserved draft.
        server.send(
            task2,
            server.result(
                task2["id"],
                {
                    "sentence_id": 1,
                    "sentence_end": True,
                    "text": "",
                    "begin_time": 0,
                    "end_time": 200,
                },
            ),
        )
        server.send(
            task2,
            server.result(
                task2["id"],
                {
                    "sentence_id": 1,
                    "sentence_end": True,
                    "text": "",
                    "begin_time": 0,
                    "end_time": 600,
                },
            ),
        )
        promoted = socket.receive_json()
    assert promoted["id"] == draft["id"]
    assert promoted["final"] is True
    assert promoted["text"] == "preserved draft words"
    assert promoted["end_ms"] == 600


def test_untimed_replay_partial_never_erases_preserved_draft_from_send_cursor(
    tmp_path: Path, fake
) -> None:
    server = fake(draft_at=None, finals=False)
    with (
        make_app(tmp_path, server, "qwen-audio-3.1-asr-flash") as client,
        client.websocket_connect(V2.format(offset=0), headers=SIDECAR) as socket,
    ):
        socket.receive_json()
        (task1,) = server.tasks
        socket.send_json({"type": "input_audio_buffer.append", "audio": audio(600)})
        wait_for(lambda: task1["bytes"] == 6 * FRAME)
        server.send(
            task1,
            server.result(
                task1["id"],
                {"sentence_id": 1, "text": "one two", "begin_time": 0, "end_time": 600},
            ),
        )
        draft = socket.receive_json()
        server.disconnect(task1)
        wait_for(lambda: len(server.tasks) == 2 and server.tasks[1]["bytes"] == 6 * FRAME)
        task2 = server.tasks[1]
        # Untimed partial arrives after all 6 frames were sent — must stay held.
        server.send(
            task2,
            server.result(task2["id"], {"sentence_id": 1, "text": "one", "begin_time": 0}),
        )
        # Covering timed final replaces the preserved slot cleanly.
        server.send(
            task2,
            server.result(
                task2["id"],
                {
                    "sentence_id": 1,
                    "sentence_end": True,
                    "text": "one two.",
                    "begin_time": 0,
                    "end_time": 600,
                },
            ),
        )
        final = socket.receive_json()
    assert final["id"] == draft["id"]
    assert final["final"] is True
    assert final["text"] == "one two."


def test_split_replay_finals_wait_for_combined_coverage_and_replace_once(
    tmp_path: Path, fake
) -> None:
    server = fake(draft_at=None, finals=False)
    with (
        make_app(tmp_path, server, "qwen-audio-3.1-asr-flash") as client,
        client.websocket_connect(V2.format(offset=0), headers=SIDECAR) as socket,
    ):
        socket.receive_json()
        (task1,) = server.tasks
        socket.send_json({"type": "input_audio_buffer.append", "audio": audio(600)})
        wait_for(lambda: task1["bytes"] == 6 * FRAME)
        server.send(
            task1,
            server.result(
                task1["id"],
                {"sentence_id": 1, "text": "alpha beta", "begin_time": 0, "end_time": 600},
            ),
        )
        draft = socket.receive_json()
        server.disconnect(task1)
        wait_for(lambda: len(server.tasks) == 2 and server.tasks[1]["bytes"] == 6 * FRAME)
        task2 = server.tasks[1]
        server.send(
            task2,
            server.result(
                task2["id"],
                {
                    "sentence_id": 1,
                    "sentence_end": True,
                    "text": "alpha",
                    "begin_time": 0,
                    "end_time": 200,
                },
            ),
        )
        server.send(
            task2,
            server.result(
                task2["id"],
                {
                    "sentence_id": 2,
                    "sentence_end": True,
                    "text": "beta",
                    "begin_time": 200,
                    "end_time": 600,
                },
            ),
        )
        first = socket.receive_json()
        second = socket.receive_json()
    assert first["id"] == draft["id"]
    assert first["final"] is True and first["text"] == "alpha"
    assert (first["start_ms"], first["end_ms"]) == (0, 200)
    assert second["id"] != draft["id"]
    assert second["final"] is True and second["text"] == "beta"
    assert (second["start_ms"], second["end_ms"]) == (200, 600)


def test_suppressed_replay_partial_does_not_hijack_slot_for_covering_final(
    tmp_path: Path, fake
) -> None:
    server = fake(draft_at=None, finals=False)
    with (
        make_app(tmp_path, server, "qwen-audio-3.1-asr-flash") as client,
        client.websocket_connect(V2.format(offset=0), headers=SIDECAR) as socket,
    ):
        socket.receive_json()
        (task1,) = server.tasks
        socket.send_json({"type": "input_audio_buffer.append", "audio": audio(600)})
        wait_for(lambda: task1["bytes"] == 6 * FRAME)
        server.send(
            task1,
            server.result(
                task1["id"],
                {"sentence_id": 1, "text": "alpha beta", "begin_time": 0, "end_time": 600},
            ),
        )
        draft = socket.receive_json()
        server.disconnect(task1)
        wait_for(lambda: len(server.tasks) == 2 and server.tasks[1]["bytes"] == 6 * FRAME)
        task2 = server.tasks[1]
        # Sentence 1 emits a suppressed 100ms partial; sentence 2 supplies the covering final.
        server.send(
            task2,
            server.result(
                task2["id"],
                {"sentence_id": 1, "text": "a", "begin_time": 0, "end_time": 100},
            ),
        )
        server.send(
            task2,
            server.result(
                task2["id"],
                {
                    "sentence_id": 2,
                    "sentence_end": True,
                    "text": "alpha beta.",
                    "begin_time": 0,
                    "end_time": 600,
                },
            ),
        )
        final = socket.receive_json()
    assert final["id"] == draft["id"]
    assert final["final"] is True
    assert final["text"] == "alpha beta."


def test_try_qwen_model_classifies_http_statuses_and_validates_json() -> None:
    async def probe(
        status: int, content: bytes, model: str = "qwen-audio-3.1-asr-flash"
    ) -> str | None:
        def answer(request: httpx.Request) -> httpx.Response:
            return httpx.Response(status, content=content)

        async with httpx.AsyncClient(transport=httpx.MockTransport(answer)) as client:
            return await transcription.try_qwen_model(
                client, "https://qwen.example", KEY, model
            )

    # Healthy responses (empty 400 {} allowed ONLY on legacy Qwen-Audio 3.0)
    assert asyncio.run(probe(200, b'{"output": {"text": ""}}')) is None
    assert asyncio.run(probe(400, b"{}", "qwen-audio-3.0-asr-flash")) is None
    assert asyncio.run(probe(400, b"{}", "qwen-audio-3.1-asr-flash")) is not None
    assert asyncio.run(probe(400, b'{"code": "ASR_RESPONSE_HAVE_NO_WORDS"}')) is None
    assert asyncio.run(probe(400, b'{"message": "ASR_RESPONSE_HAVE_NO_WORDS"}')) is None

    # Upload path also scopes empty 400 {} strictly to legacy Qwen-Audio 3.0.
    async def upload_with(model: str, body: bytes) -> transcription.UploadedTranscript:
        def answer(request: httpx.Request) -> httpx.Response:
            return httpx.Response(400, content=body)

        choice = transcription.Choice(
            "qwen", "Qwen", "https://qwen.example", KEY, model, model, False, "auto"
        )
        async with httpx.AsyncClient(transport=httpx.MockTransport(answer)) as client:
            return await transcription.transcribe_upload(
                client, choice, b"\x00\x00" * 160, prompt="", context=[]
            )

    assert asyncio.run(upload_with("qwen-audio-3.0-asr-flash", b"{}")).text == ""
    with pytest.raises(httpx.HTTPStatusError):
        asyncio.run(upload_with("qwen-audio-3.1-asr-flash", b"{}"))
    assert (
        asyncio.run(
            upload_with("qwen-audio-3.1-asr-flash", b'{"code": "ASR_RESPONSE_HAVE_NO_WORDS"}')
        ).text
        == ""
    )
    with pytest.raises(httpx.HTTPStatusError):
        asyncio.run(upload_with("qwen-audio-3.1-asr-flash", b"ASR_RESPONSE_HAVE_NO_WORDS"))

    # Raw substring in non-JSON body must NOT count as silence
    raw_sub = httpx.Response(400, content=b"<html>ASR_RESPONSE_HAVE_NO_WORDS</html>")
    assert not transcription.qwen_heard_nothing(raw_sub)
    assert asyncio.run(probe(400, b"<html>ASR_RESPONSE_HAVE_NO_WORDS</html>")) is not None

    # Unhealthy/unexpected responses must NEVER return None
    assert asyncio.run(probe(200, b"<html>login portal</html>")) is not None
    assert asyncio.run(probe(302, b"")) is not None
    assert asyncio.run(probe(400, b'{"message": "bad payload"}')) is not None
    assert asyncio.run(probe(429, b'{"message": "rate limited"}')) is not None
    assert asyncio.run(probe(500, b'{"message": "server error"}')) is not None

    # Older request format guidance uses speech_registry preset model id
    err = asyncio.run(probe(400, b'{"message": "Input should be a valid string"}'))
    assert err is not None
    assert speech_api.PRESETS["qwen"].models[0] in err


def test_buffered_audio_over_ten_seconds_plus_commit_rotates_at_cap(
    tmp_path: Path, fake, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(realtime.vad, "new_detector", lambda path=None: None)
    server = fake(draft_at=None, finals=False)
    with (
        make_app(tmp_path, server, "qwen-audio-3.1-asr-flash") as client,
        client.websocket_connect(V2.format(offset=0), headers=SIDECAR) as socket,
    ):
        socket.receive_json()
        socket.send_json({"type": "input_audio_buffer.append", "audio": audio(11_500)})
        socket.send_json({"type": "input_audio_buffer.commit"})
        event = socket.receive_json()
    assert event == {"type": "transcript.flushed", "until_ms": 11_500}
    first, second = server.real_tasks()
    assert first["bytes"] == 10_000 * BYTES_PER_MS
    assert second["bytes"] == 1_500 * BYTES_PER_MS


def test_clock_gap_never_emits_spurious_flushed(tmp_path: Path, fake) -> None:
    server = fake(draft_at=None, finals=False)
    with (
        make_app(tmp_path, server, "qwen-audio-3.1-asr-flash") as client,
        client.websocket_connect(V2.format(offset=0), headers=SIDECAR) as socket,
    ):
        socket.receive_json()
        socket.send_json({"type": "input_audio_buffer.append", "audio": audio(200), "offset_ms": 0})
        wait_for(lambda: bool(server.real_tasks()) and server.real_tasks()[0]["frames"] == 2)
        socket.send_json(
            {"type": "input_audio_buffer.append", "audio": audio(200), "offset_ms": 2_000}
        )
        gap = socket.receive_json()
        assert gap == {
            "type": "transcript.gap",
            "start_ms": 200,
            "end_ms": 2_000,
            "reason": "missing",
        }
        wait_for(lambda: len(server.real_tasks()) == 2 and server.real_tasks()[1]["frames"] == 2)
        socket.send_json({"type": "input_audio_buffer.commit"})
        flushed = socket.receive_json()
    assert flushed == {"type": "transcript.flushed", "until_ms": 2_200}


def test_qwen_streaming_params_and_cjk_sentence_joining() -> None:
    qwen_msg = json.loads(run_task_message("t1", "qwen-audio-3.1-asr-flash-streaming", []))
    assert qwen_msg["payload"]["parameters"]["max_sentence_silence"] == 500
    assert qwen_msg["payload"]["parameters"]["multi_threshold_mode_enabled"] is True

    fun_msg = json.loads(run_task_message("t2", "fun-asr-realtime", []))
    assert "max_sentence_silence" not in fun_msg["payload"]["parameters"]
    assert "multi_threshold_mode_enabled" not in fun_msg["payload"]["parameters"]

    assert join_sentences_text(["你好。", "世界！"]) == "你好。世界！"
    assert join_sentences_text(["Hello.", "World!"]) == "Hello. World!"


def test_canonical_text_fallback_when_words_are_incomplete(tmp_path: Path, fake) -> None:
    server = fake(draft_at=None, finals=False)
    with (
        make_app(tmp_path, server, "qwen-audio-3.1-asr-flash") as client,
        client.websocket_connect(V2.format(offset=0), headers=SIDECAR) as socket,
    ):
        socket.receive_json()
        (task,) = server.tasks
        socket.send_json({"type": "input_audio_buffer.append", "audio": audio(600)})
        wait_for(lambda: task["bytes"] == 6 * FRAME)
        server.send(
            task,
            server.result(
                task["id"],
                {
                    "sentence_id": 1,
                    "sentence_end": True,
                    "text": "We'll keep every single word.",
                    "begin_time": 0,
                    "end_time": 600,
                    "words": [{"text": "We'll", "begin_time": 0, "end_time": 200}],
                },
            ),
        )
        final = socket.receive_json()
    assert final["final"] is True
    assert final["text"] == "We'll keep every single word."
    assert final["sentences"] == [
        {"start_ms": 0, "end_ms": 600, "text": "We'll keep every single word."}
    ]


@pytest.mark.parametrize("explicit_final", [True, False])
def test_settled_sentence_ids_cannot_seal_or_rewrite_the_next_draft(
    tmp_path: Path, fake, explicit_final: bool
) -> None:
    server = fake(draft_at=None, finals=False)
    with (
        make_app(tmp_path, server, "qwen-audio-3.1-asr-flash") as client,
        client.websocket_connect(V2.format(offset=0), headers=SIDECAR) as socket,
    ):
        socket.receive_json()
        (task,) = server.tasks
        socket.send_json({"type": "input_audio_buffer.append", "audio": audio(600)})
        wait_for(lambda: task["bytes"] == 6 * FRAME)
        first = {
            "sentence_id": 1, "text": "first", "begin_time": 0, "sentence_end": explicit_final,
        }
        if explicit_final:
            first["end_time"] = 200
        server.send(task, server.result(task["id"], first))
        second = {"sentence_id": 2, "text": "second draft", "begin_time": 200}
        server.send(task, server.result(task["id"], second))
        if not explicit_final:
            assert not socket.receive_json()["final"]
        e1, draft = socket.receive_json(), socket.receive_json()
        assert e1["final"] and e1["text"] == "first"
        assert not draft["final"] and draft["text"] == "second draft"
        for late in (
            {"sentence_id": 1, "begin_time": 0, "text": "late partial"},
            {"sentence_id": 1, "sentence_end": True, "text": "First.", "end_time": 350},
            {**second, "text": "second", "sentence_end": True, "end_time": 400},
        ):
            server.send(task, server.result(task["id"], late))
        e2 = socket.receive_json()
        assert e2["id"] == draft["id"] and e2["final"] and e2["text"] == "second"
        # Omitted sentence_id draft followed by omitted sentence_id final share one new ID.
        server.send(task, server.result(task["id"], {"text": "third draft", "begin_time": 400}))
        server.send(
            task,
            server.result(
                task["id"],
                {"sentence_end": True, "text": "third final", "begin_time": 400, "end_time": 600},
            ),
        )
        e3, e4 = socket.receive_json(), socket.receive_json()
    assert e1["id"] != e2["id"]
    assert e3["id"] == e4["id"] and e3["id"] not in (e1["id"], e2["id"])
    assert [e1["text"], e2["text"], e4["text"]] == ["first", "second", "third final"]
    assert [int(e["id"].rsplit("-", 1)[1]) for e in (e1, e2, e4)] == [1, 2, 3]


@pytest.mark.parametrize("starts_with_draft", [False, True])
def test_explicit_new_sentence_can_reuse_a_settled_provider_id(
    tmp_path: Path, fake, starts_with_draft: bool
) -> None:
    server = fake(draft_at=None, finals=False)
    with (
        make_app(tmp_path, server, "qwen-audio-3.1-asr-flash") as client,
        client.websocket_connect(V2.format(offset=0), headers=SIDECAR) as socket,
    ):
        socket.receive_json()
        (task,) = server.tasks
        socket.send_json({"type": "input_audio_buffer.append", "audio": audio(600)})
        wait_for(lambda: task["bytes"] == 6 * FRAME)
        first = {"sentence_id": 1, "begin_time": 0, "end_time": 200, "text": "first"}
        server.send(task, server.result(task["id"], {**first, "sentence_end": True}))
        e1 = socket.receive_json()
        for late in (
            {**first, "sentence_begin": True, "begin_time": 199},
            {**first, "begin_time": 200, "sentence_end": True, "end_time": 350},
            {"sentence_id": 1, "sentence_begin": True, "text": "missing origin"},
        ):
            server.send(task, server.result(task["id"], late))
        second = {"sentence_id": 1, "begin_time": 200, "sentence_begin": True, "text": "second"}
        if starts_with_draft:
            server.send(task, server.result(task["id"], second))
            draft = socket.receive_json()
            assert not draft["final"] and draft["id"] != e1["id"]
        for sentence in (
            {**second, "end_time": 400, "sentence_begin": not starts_with_draft},
            {"sentence_id": 2, "begin_time": 400, "end_time": 600, "text": "third"},
        ):
            server.send(task, server.result(task["id"], {**sentence, "sentence_end": True}))
        socket.send_json({"type": "input_audio_buffer.commit"})
        e2, e3 = socket.receive_json(), socket.receive_json()
        assert socket.receive_json() == {"type": "transcript.flushed", "until_ms": 600}
        if starts_with_draft:
            assert draft["id"] == e2["id"]
    assert [e["text"] for e in (e1, e2, e3)] == ["first", "second", "third"]
    assert [e["end_ms"] for e in (e1, e2, e3)] == [200, 400, 600]
    assert [int(e["id"].rsplit("-", 1)[1]) for e in (e1, e2, e3)] == [1, 2, 3]


def test_dictation_rotation_waits_for_the_provider_on_the_same_connection(
    tmp_path: Path, fake, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(realtime.vad, "new_detector", lambda path=None: None)
    server = fake(draft_at=None, finals=False, never_finish=True)
    with (
        make_app(tmp_path, server, "qwen-audio-3.1-asr-flash") as client,
        client.websocket_connect(
            V2.format(offset=0) + "&purpose=dictation&stream=true", headers=SIDECAR
        ) as socket,
    ):
        assert socket.receive_json()["live"] == "stream"
        socket.send_json({"type": "input_audio_buffer.append", "audio": audio(10_100)})
        first = server.tasks[0]
        wait_for(lambda: first["finished"])
        assert first["bytes"] == 320_000
        time.sleep(1.35)
        server.never_finish = False
        server.end(first)
        wait_for(lambda: len(server.tasks) == 2 and server.tasks[1]["bytes"] == FRAME)
        assert server.connections == 1
        second = server.tasks[1]
        final = {"text": "next", "sentence_end": True, "end_time": 100}
        server.send(second, server.result(second["id"], final))
        assert socket.receive_json()["text"] == "next"  # No flush at the internal boundary.
        socket.send_json({"type": "input_audio_buffer.commit"})
        assert socket.receive_json() == {"type": "transcript.flushed", "until_ms": 10_100}
    assert not [
        r for r in caplog.records if r.levelno >= logging.WARNING and r.name == realtime.__name__
    ]


def test_stop_wakes_an_in_progress_rotation_and_flushes_the_remainder(
    tmp_path: Path, fake, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(realtime.vad, "new_detector", lambda path=None: None)
    server = fake(never_finish=True, finals=False, draft_at=None)
    uploads = []

    def answer(request: httpx.Request) -> httpx.Response:
        uploads.append(request)
        return httpx.Response(200, json={"output": {"text": "restored"}})

    monkeypatch.setattr("gunther.main.AsrHttpTransport", lambda: httpx.MockTransport(answer))
    with (
        make_app(tmp_path, server, "qwen-audio-3.1-asr-flash") as client,
        client.websocket_connect(
            V2.format(offset=0) + "&purpose=dictation&stream=true", headers=SIDECAR
        ) as socket,
    ):
        socket.receive_json()
        socket.send_json({"type": "input_audio_buffer.append", "audio": audio(10_100)})
        wait_for(lambda: server.tasks[0]["finished"])
        server.never_finish = False
        started = time.monotonic()
        socket.send_json({"type": "input_audio_buffer.commit"})
        restored = socket.receive_json()
        assert restored["text"] == "restored" and restored["end_ms"] == 10_000
        # Once the first repair uses its live window, the tail may use HTTP immediately.
        event = socket.receive_json()
        if event["type"] == "transcript.piece":
            assert event["start_ms"] == 10_000 and event["end_ms"] == 10_100
            event = socket.receive_json()
        assert event == {"type": "transcript.flushed", "until_ms": 10_100}
        assert time.monotonic() - started < 2.6
    assert 1 <= len(uploads) <= 2
    assert [t["bytes"] for t in server.real_tasks()] == [320_000, FRAME]


@pytest.mark.parametrize("model", ["paraformer-realtime-v2", "fun-asr-realtime"])
def test_live_only_dictation_keeps_the_full_finish_budget_for_late_sentences(
    tmp_path: Path, fake, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
    model: str,
) -> None:
    uploads = []

    async def upload(*args, **kwargs):
        uploads.append(args)
        raise AssertionError("a live-only recognizer has no paired upload")

    monkeypatch.setattr(realtime, "transcribe_upload", upload)
    server = fake(never_finish=True, finals=False, draft_at=None)
    with (
        make_app(tmp_path, server, model) as client,
        client.websocket_connect(
            V2.format(offset=0) + "&purpose=dictation", headers=SIDECAR
        ) as socket,
    ):
        assert socket.receive_json()["live"] == "stream"
        (task,) = server.tasks
        socket.send_json({"type": "input_audio_buffer.append", "audio": audio(600)})
        socket.send_json({"type": "input_audio_buffer.commit"})
        wait_for(lambda: task["finished"])
        time.sleep(1.45)
        final = {"text": "late", "sentence_end": True, "end_time": 600}
        server.send(task, server.result(task["id"], final))
        server.end(task)
        assert socket.receive_json()["text"] == "late"
        assert socket.receive_json() == {"type": "transcript.flushed", "until_ms": 600}
    assert not uploads
    assert not [
        r for r in caplog.records if r.levelno >= logging.WARNING and r.name == realtime.__name__
    ]


def test_trickling_partials_reserve_upload_and_slow_close_is_off_the_stop_path(
    tmp_path: Path, fake, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO, logger=realtime.__name__)
    server = fake(finals=False, never_finish=True, draft_at=None)
    original_close = realtime._close_live_socket
    closing = threading.Event()
    uploaded = threading.Event()

    async def slow_close(socket):
        closing.set()
        await asyncio.sleep(1.7)
        await original_close(socket)

    async def answer(request: httpx.Request) -> httpx.Response:
        uploaded.set()
        await asyncio.sleep(0.35)
        return httpx.Response(200, json={"output": {"text": "repaired"}})

    monkeypatch.setattr(realtime, "_close_live_socket", slow_close)
    monkeypatch.setattr("gunther.main.AsrHttpTransport", lambda: httpx.MockTransport(answer))
    with (
        make_app(tmp_path, server, "qwen-audio-3.1-asr-flash") as client,
        client.websocket_connect(
            V2.format(offset=0) + "&purpose=dictation&stream=true", headers=SIDECAR
        ) as socket,
    ):
        socket.receive_json()
        (task,) = server.tasks
        socket.send_json({"type": "input_audio_buffer.append", "audio": audio(600)})
        started = time.monotonic()
        socket.send_json({"type": "input_audio_buffer.commit"})
        wait_for(lambda: task["finished"])
        for draft in ("in", "in progress"):
            time.sleep(0.4)
            server.send(task, server.result(task["id"], {"text": draft}))
            assert socket.receive_json()["text"] == draft
        assert uploaded.wait(0.65)
        # The mock HTTP handler can signal before the scheduled close job gets a turn.
        # Both operations must overlap the repair, which takes 350 ms.
        assert closing.wait(0.35)
        assert socket.receive_json()["text"] == "repaired"
        assert socket.receive_json() == {"type": "transcript.flushed", "until_ms": 600}
        assert time.monotonic() - started < 2.6
    records = [r for r in caplog.records if r.name == realtime.__name__]
    assert [r.levelno for r in records] == [logging.INFO]
    assert "fence=commit reason=deadline" in records[0].getMessage()


@pytest.mark.parametrize("stall", ["pcm", "finish", "connect", "run-task"])
def test_stop_caps_in_progress_sends_and_restarts(
    tmp_path: Path, fake, monkeypatch: pytest.MonkeyPatch, stall: str
) -> None:
    monkeypatch.setattr(realtime, "DICTATION_TOTAL_FINISH_BUDGET", 0.4)
    monkeypatch.setattr(realtime, "RECONNECT_BACKOFF", (0.01, 1.0))
    server = fake(draft_at=None, finals=False)
    blocked = threading.Event()
    cancelled = threading.Event()
    original = realtime.connect
    opens = 0

    async def hang() -> None:
        blocked.set()
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.set()

    async def connect(*args, **kwargs):
        nonlocal opens
        opens += 1
        if opens == 2 and stall == "connect":
            await hang()
        upstream = await original(*args, **kwargs)
        send = upstream.send

        async def slow_send(message, *args, **kwargs):
            if isinstance(message, bytes):
                if stall == "pcm":
                    await hang()
            else:
                action = json.loads(message)["header"]["action"]
                if stall == "finish" and action == "finish-task":
                    await hang()
                if stall == "run-task" and action == "run-task" and opens == 2:
                    await hang()
            await send(message, *args, **kwargs)

        upstream.send = slow_send  # type: ignore[method-assign]
        return upstream

    monkeypatch.setattr(realtime, "connect", connect)
    with (
        make_app(tmp_path, server, "qwen-audio-3.1-asr-flash") as client,
        client.websocket_connect(
            V2.format(offset=0) + "&purpose=dictation&stream=true", headers=SIDECAR
        ) as socket,
    ):
        socket.receive_json()
        socket.send_json({"type": "input_audio_buffer.append", "audio": audio(100)})
        if stall in ("connect", "run-task"):
            wait_for(lambda: server.tasks[0]["frames"] == 1)
            server.disconnect(server.tasks[0])
        if stall != "finish":
            assert blocked.wait(2)  # Stop must tighten an operation that is already running.
        started = time.monotonic()
        socket.send_json({"type": "input_audio_buffer.commit"})
        assert socket.receive_json()["type"] == "transcript.gap"
        assert socket.receive_json() == {"type": "transcript.flushed", "until_ms": 100}
        assert time.monotonic() - started < 0.9
        assert blocked.is_set() and cancelled.is_set()
    assert opens == (2 if stall in ("connect", "run-task") else 1)


def test_confirmed_audio_needs_no_repair_if_finish_ack_never_arrives(
    tmp_path: Path, fake, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(realtime, "TASK_END_TIMEOUT", 0.3)
    server = fake(never_finish=True, draft_at=None, finals=False)
    with (
        make_app(tmp_path, server, "qwen-audio-3.1-asr-flash") as client,
        client.websocket_connect(V2.format(offset=0), headers=SIDECAR) as socket,
    ):
        socket.receive_json()
        (task,) = server.tasks
        socket.send_json({"type": "input_audio_buffer.append", "audio": audio(300)})
        socket.send_json({"type": "input_audio_buffer.commit"})
        wait_for(lambda: task["finished"])
        final = {"text": "confirmed", "sentence_end": True, "end_time": 300}
        server.send(task, server.result(task["id"], final))
        assert socket.receive_json()["text"] == "confirmed"
        assert socket.receive_json() == {"type": "transcript.flushed", "until_ms": 300}
    assert not [r for r in caplog.records if r.name == realtime.__name__]


@pytest.mark.parametrize("commits", [1, 2])
def test_recording_commit_replacing_rotation_during_failed_repair_survives_replay(
    tmp_path: Path, fake, monkeypatch: pytest.MonkeyPatch, commits: int
) -> None:
    monkeypatch.setattr(realtime, "TASK_END_TIMEOUT", 0.15)
    monkeypatch.setattr(realtime.vad, "new_detector", lambda path=None: None)
    server = fake(draft_at=None, finals=False, never_finish=True)
    repairing = threading.Event()
    replaced = asyncio.Event()
    append = realtime._LiveStream._append
    commit = realtime._LiveStream._commit

    async def rotate_after_append(self, payload):
        await append(self, payload)
        self._schedule_rotation(self.cursor)

    def observe_commit(self, until_ms):
        commit(self, until_ms)
        if len(self.flush_marks) == commits:
            assert all(f.is_client_commit and f.deadline is None for f in self.flush_marks)
            replaced.set()

    async def repair(*args, **kwargs):
        repairing.set()
        await asyncio.wait_for(replaced.wait(), 3)
        raise httpx.ReadTimeout("upload timed out")

    monkeypatch.setattr(realtime._LiveStream, "_append", rotate_after_append)
    monkeypatch.setattr(realtime._LiveStream, "_commit", observe_commit)
    monkeypatch.setattr(realtime, "transcribe_upload", repair)
    with (
        make_app(tmp_path, server, "qwen-audio-3.1-asr-flash") as client,
        client.websocket_connect(V2.format(offset=0), headers=SIDECAR) as socket,
    ):
        socket.receive_json()
        socket.send_json({"type": "input_audio_buffer.append", "audio": audio(400)})
        assert repairing.wait(3)
        server.never_finish = False
        for _ in range(commits):
            socket.send_json({"type": "input_audio_buffer.commit"})
        for _ in range(commits):
            assert socket.receive_json() == {"type": "transcript.flushed", "until_ms": 400}
    first, replay = server.real_tasks()
    assert first["pcm"] == replay["pcm"] == bytes(4 * FRAME)


@pytest.mark.parametrize("model", ["paraformer-realtime-v2", "qwen-audio-3.1-asr-flash"])
def test_stop_before_blocked_rotation_finish_send_preserves_the_tail(
    tmp_path: Path, fake, monkeypatch: pytest.MonkeyPatch, model: str
) -> None:
    monkeypatch.setattr(realtime.vad, "new_detector", lambda path=None: None)
    server = fake(draft_at=None, finals=False, never_finish=True)
    committed = asyncio.Event()
    cancelled = threading.Event()
    commit = realtime._LiveStream._commit
    connect = realtime.connect

    def stop(self, until_ms):
        commit(self, until_ms)
        committed.set()

    async def block_first_rotation(*args, **kwargs):
        upstream = await connect(*args, **kwargs)
        if not server.tasks:
            send = upstream.send

            async def send_after_stop(message, *args, **kwargs):
                if isinstance(message, bytes):
                    # Keep the worker on this socket until the reader has queued Stop.
                    await committed.wait()
                elif json.loads(message)["header"]["action"] == "finish-task":
                    try:
                        await asyncio.Event().wait()
                    finally:
                        cancelled.set()
                await send(message, *args, **kwargs)

            upstream.send = send_after_stop
        return upstream

    monkeypatch.setattr(realtime._LiveStream, "_commit", stop)
    monkeypatch.setattr(realtime, "connect", block_first_rotation)
    with (
        make_app(tmp_path, server, model) as client,
        client.websocket_connect(
            V2.format(offset=0) + "&purpose=dictation&stream=true", headers=SIDECAR
        ) as socket,
    ):
        socket.receive_json()
        socket.send_json({"type": "input_audio_buffer.append", "audio": audio(10_000)})
        tail = b"\x02\x10" * 3200
        socket.send_json(
            {"type": "input_audio_buffer.append", "audio": base64.b64encode(tail).decode()}
        )
        started = time.monotonic()
        socket.send_json({"type": "input_audio_buffer.commit"})
        assert cancelled.wait(1.6)
        gap = socket.receive_json()
        assert (gap["type"], gap["start_ms"], gap["end_ms"]) == ("transcript.gap", 0, 10_000)
        wait_for(lambda: len(server.real_tasks()) == 2 and server.real_tasks()[1]["finished"], 2)
        second = server.real_tasks()[1]
        assert second["pcm"] == tail
        final = {"text": "last words", "begin_time": 0, "end_time": 200, "sentence_end": True}
        server.send(second, server.result(second["id"], final))
        server.end(second)
        piece, flushed = socket.receive_json(), socket.receive_json()
        assert time.monotonic() - started < 2.6
    assert (piece["text"], piece["start_ms"], piece["end_ms"]) == ("last words", 10_000, 10_200)
    assert flushed == {"type": "transcript.flushed", "until_ms": 10_200}


@pytest.mark.parametrize("model", ["paraformer-realtime-v2", "qwen-audio-3.1-asr-flash"])
def test_stop_reserves_time_for_distinct_audio_behind_an_unconfirmed_rotation(
    tmp_path: Path, fake, monkeypatch: pytest.MonkeyPatch, model: str
) -> None:
    monkeypatch.setattr(realtime.vad, "new_detector", lambda path=None: None)
    server = fake(draft_at=None, finals=False, never_finish=True)
    repairs = []

    async def stalled_repair(client, choice, pcm, **kwargs):
        repairs.append(len(pcm))
        await asyncio.Event().wait()

    monkeypatch.setattr(realtime, "transcribe_upload", stalled_repair)
    with (
        make_app(tmp_path, server, model) as client,
        client.websocket_connect(
            V2.format(offset=0) + "&purpose=dictation&stream=true", headers=SIDECAR
        ) as socket,
    ):
        socket.receive_json()
        socket.send_json({"type": "input_audio_buffer.append", "audio": audio(10_000)})
        tail = b"\x02\x10" * 3200
        socket.send_json(
            {"type": "input_audio_buffer.append", "audio": base64.b64encode(tail).decode()}
        )
        wait_for(lambda: server.tasks[0]["finished"])
        started = time.monotonic()
        socket.send_json({"type": "input_audio_buffer.commit"})
        wait_for(lambda: len(server.real_tasks()) == 2 and server.real_tasks()[1]["finished"], 2)
        second = server.real_tasks()[1]
        assert second["pcm"] == tail
        assert time.monotonic() - started < realtime.DICTATION_TOTAL_FINISH_BUDGET - 0.6
        time.sleep(0.15)
        final = {"text": "last words", "begin_time": 0, "end_time": 200, "sentence_end": True}
        server.send(second, server.result(second["id"], final))
        server.end(second)
        gap, piece, flushed = [socket.receive_json() for _ in range(3)]
        assert time.monotonic() - started < 2.6
    assert gap == {
        "type": "transcript.gap", "start_ms": 0, "end_ms": 10_000, "reason": "provider"
    }
    assert (piece["text"], piece["start_ms"], piece["end_ms"]) == ("last words", 10_000, 10_200)
    assert flushed == {"type": "transcript.flushed", "until_ms": 10_200}
    assert repairs == ([] if model == "paraformer-realtime-v2" else [320_000])


@pytest.mark.parametrize("timed", [True, False])
def test_expired_stop_promotes_only_the_observed_draft_and_reports_all_queued_audio(
    tmp_path: Path, fake, monkeypatch: pytest.MonkeyPatch, timed: bool
) -> None:
    monkeypatch.setattr(realtime, "DICTATION_TOTAL_FINISH_BUDGET", 0.45)
    blocked = threading.Event()

    async def stalled_reconnect(*args, **kwargs):
        blocked.set()
        await asyncio.Event().wait()

    server = fake(draft_at=None, finals=False)
    with (
        make_app(tmp_path, server, "qwen-audio-3.1-asr-flash") as client,
        client.websocket_connect(
            V2.format(offset=0) + "&purpose=dictation&stream=true", headers=SIDECAR
        ) as socket,
    ):
        socket.receive_json()
        (task,) = server.tasks
        socket.send_json({"type": "input_audio_buffer.append", "audio": audio(100)})
        wait_for(lambda: task["bytes"] == FRAME)
        update = {"text": "kept words", "begin_time": 0}
        if timed:
            update["end_time"] = 100
        server.send(task, server.result(task["id"], update))
        draft = socket.receive_json()
        monkeypatch.setattr(realtime, "_connect_live_socket", stalled_reconnect)
        server.disconnect(task)
        assert blocked.wait(2)
        socket.send_json({"type": "input_audio_buffer.append", "audio": audio(1000)})
        socket.send_json({"type": "input_audio_buffer.commit"})
        final, gap, flushed = [socket.receive_json() for _ in range(3)]
    assert final["id"] == draft["id"] and final["final"] and final["text"] == "kept words"
    assert (final["start_ms"], final["end_ms"]) == (0, 100)
    assert gap == {
        "type": "transcript.gap", "start_ms": 100, "end_ms": 1100, "reason": "connection"
    }
    assert flushed == {"type": "transcript.flushed", "until_ms": 1100}


@pytest.mark.parametrize("overload", ["timeout", "capacity"])
def test_stalled_downstream_coalesces_drafts_and_closes_without_false_flush(
    tmp_path: Path, fake, monkeypatch: pytest.MonkeyPatch, overload: str
) -> None:
    monkeypatch.setattr(realtime, "DOWNSTREAM_QUEUE_LIMIT", 3)
    monkeypatch.setattr(realtime, "DOWNSTREAM_SEND_TIMEOUT", 3.0)
    monkeypatch.setattr(realtime, "DICTATION_TOTAL_FINISH_BUDGET", 0.4)
    entered = threading.Event()
    cancelled = threading.Event()
    delivered = []
    queued = []
    send_json = WebSocket.send_json
    enqueue = realtime._LiveStream._enqueue

    def observe(self, event):
        enqueue(self, event)
        queued.append((event["type"], self._outbound.qsize()))

    async def block_first_piece(self, event, *args, **kwargs):
        if event["type"] == "transcript.piece":
            entered.set()
            try:
                await asyncio.Event().wait()
            finally:
                cancelled.set()
        await send_json(self, event, *args, **kwargs)
        delivered.append(event["type"])

    monkeypatch.setattr(realtime._LiveStream, "_enqueue", observe)
    monkeypatch.setattr(WebSocket, "send_json", block_first_piece)
    server = fake(draft_at=None, finals=False)
    with (
        make_app(tmp_path, server, "paraformer-realtime-v2") as client,
        client.websocket_connect(
            V2.format(offset=0) + "&purpose=dictation&stream=true", headers=SIDECAR
        ) as socket,
    ):
        socket.receive_json()
        (task,) = server.tasks
        socket.send_json({"type": "input_audio_buffer.append", "audio": audio(400)})
        wait_for(lambda: task["bytes"] == 4 * FRAME)
        for index in range(20):
            sentence = {"sentence_id": 1, "text": f"draft {index}"}
            server.send(task, server.result(task["id"], sentence))
            if index == 0:
                assert entered.wait(2)
        wait_for(lambda: len(queued) == 21)
        assert queued[-1] == ("transcript.piece", 1)
        started = time.monotonic()
        if overload == "capacity":
            for sid in range(1, 4):
                final = {
                    "sentence_id": sid, "sentence_end": True, "text": f"final {sid}",
                    "begin_time": (sid - 1) * 100, "end_time": sid * 100,
                }
                server.send(task, server.result(task["id"], final))
        else:
            socket.send_json({"type": "input_audio_buffer.commit"})
            wait_for(lambda: queued[-1][0] == "transcript.flushed", 1)
        assert cancelled.wait(1)
        with pytest.raises(WebSocketDisconnect) as closed:
            socket.receive_json()
        assert closed.value.code == 1011
        assert time.monotonic() - started < 1.5
    assert delivered == ["service.ready"]


@pytest.mark.parametrize("fail", [False, True])
def test_retiring_a_stalled_reader_cannot_cancel_a_confirmed_but_blocked_final(
    tmp_path: Path, fake, monkeypatch: pytest.MonkeyPatch, fail: bool
) -> None:
    monkeypatch.setattr(realtime, "TASK_END_TIMEOUT", 0.15)
    writing = threading.Event()
    release = threading.Event()
    sent: list[str] = []
    send_json = WebSocket.send_json

    async def backpressure(self, event, *args, **kwargs):
        if event["type"] == "transcript.piece" and event["final"]:
            writing.set()
            assert await asyncio.to_thread(release.wait, 5)
            if fail:
                raise RuntimeError("downstream socket closed")
        await send_json(self, event, *args, **kwargs)
        sent.append(event["type"])

    monkeypatch.setattr(WebSocket, "send_json", backpressure)
    server = fake(draft_at=None, finals=False, never_finish=True)
    with (
        make_app(tmp_path, server, "qwen-audio-3.1-asr-flash") as client,
        client.websocket_connect(V2.format(offset=0), headers=SIDECAR) as socket,
    ):
        socket.receive_json()
        (task,) = server.tasks
        socket.send_json({"type": "input_audio_buffer.append", "audio": audio(300)})
        wait_for(lambda: task["bytes"] == 3 * FRAME)
        sentence = {"sentence_end": True, "end_time": 300, "text": "committed"}
        server.send(task, server.result(task["id"], sentence))
        assert writing.wait(2)
        try:
            socket.send_json({"type": "input_audio_buffer.commit"})
            wait_for(lambda: task["finished"])
            server.wait_closed(task)
        finally:
            release.set()
        if fail:
            with pytest.raises(WebSocketDisconnect):
                socket.receive_json()
            assert "transcript.flushed" not in sent
        else:
            final = socket.receive_json()
            assert final["type"] == "transcript.piece" and final["text"] == "committed"
            assert socket.receive_json() == {"type": "transcript.flushed", "until_ms": 300}


def test_unconfirmed_rotation_replays_the_pcm_on_a_new_stream(
    tmp_path: Path, fake, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(realtime, "TASK_END_TIMEOUT", 0.15)
    monkeypatch.setattr(realtime.vad, "new_detector", lambda path=None: None)
    server = fake(finals=False, draft_at=None, never_finish=True)
    with (
        make_app(tmp_path, server, "paraformer-realtime-v2") as client,
        client.websocket_connect(V2.format(offset=0), headers=SIDECAR) as socket,
    ):
        socket.receive_json()
        socket.send_json({"type": "input_audio_buffer.append", "audio": audio(10_100)})
        wait_for(lambda: server.tasks[0]["finished"])
        server.never_finish = False
        wait_for(lambda: len(server.real_tasks()) == 3)
        first, replay, tail = server.real_tasks()
        assert first["pcm"] == replay["pcm"] and len(replay["pcm"]) == 320_000
        assert first["socket"] is not replay["socket"]
        assert tail["bytes"] == FRAME
        socket.send_json({"type": "input_audio_buffer.commit"})
        assert socket.receive_json() == {"type": "transcript.flushed", "until_ms": 10_100}


@pytest.mark.parametrize(
    ("live_text", "upload", "extra_ms", "expected"),
    [
        ("A", "A B", 0, "B"),
        ("A", "A B", 100, "B"),
        ("A", "A A", 0, "A"),
        ("A", "A", 0, ""),
        ("A", "A", 100, ""),
        ("already here", "already here", 200, ""),
        ("A", "Another", 100, None),
        ("A", "different words", 0, None),
        ("你好", "你好世界", 100, "世界"),
    ],
)
def test_upload_only_emits_the_unpublished_continuation_of_an_untimed_final(
    tmp_path: Path, fake, monkeypatch: pytest.MonkeyPatch, live_text: str, upload: str,
    extra_ms: int, expected: str | None,
) -> None:
    monkeypatch.setattr(realtime, "TASK_END_TIMEOUT", 0.15)
    uploaded = threading.Event()

    def answer(request: httpx.Request) -> httpx.Response:
        uploaded.set()
        return httpx.Response(200, json={"output": {"text": upload}})

    monkeypatch.setattr("gunther.main.AsrHttpTransport", lambda: httpx.MockTransport(answer))
    server = fake(finals=False, draft_at=None, never_finish=True)
    with (
        make_app(tmp_path, server, "qwen-audio-3.1-asr-flash") as client,
        client.websocket_connect(V2.format(offset=0), headers=SIDECAR) as socket,
    ):
        socket.receive_json()
        (task,) = server.tasks
        socket.send_json({"type": "input_audio_buffer.append", "audio": audio(200)})
        wait_for(lambda: task["bytes"] == 2 * FRAME)
        sentence = {"sentence_id": 1, "text": live_text, "sentence_end": True}
        server.send(task, server.result(task["id"], sentence))
        live = socket.receive_json()
        assert live["text"] == live_text and live["final"]
        if extra_ms:
            socket.send_json({"type": "input_audio_buffer.append", "audio": audio(extra_ms)})
        socket.send_json({"type": "input_audio_buffer.commit"})
        event = socket.receive_json()
        if expected is None:
            assert event == {
                "type": "transcript.gap",
                "start_ms": 0,
                "end_ms": 200 + extra_ms,
                "reason": "provider",
            }
            event = socket.receive_json()
        elif expected:
            assert event["final"] and event["text"] == expected and event["id"] != live["id"]
            assert event["end_ms"] == 200 + extra_ms
            event = socket.receive_json()
        assert event == {"type": "transcript.flushed", "until_ms": 200 + extra_ms}
        assert uploaded.is_set()


@pytest.mark.parametrize(
    ("live", "display_ms", "timings", "expected", "gap_until"),
    [
        ("Original.", 200, [("Rephrased.", 0, 200), (" Next.", 200, 300)], ["Next."], None),
        ("A", 100, [("A", 0, 80), (" B.", 80, 200), (" C.", 200, 300)], ["B.", "C."], None),
        (
            "Hello.", 300,
            [("Hello.", 0, 180), (" Nice to meet you.", 180, 400), (" Goodbye.", 400, 600)],
            ["Nice to meet you.", "Goodbye."], None,
        ),
        ("Original.", 100, [("Rephrased.", 0, 200), (" Next.", 200, 300)], ["Next."], 200),
    ],
)
def test_upload_matches_visible_text_before_cutting_by_estimated_live_times(
    tmp_path: Path, fake, monkeypatch: pytest.MonkeyPatch, live: str, display_ms: int,
    timings: list[tuple[str, int, int]], expected: list[str], gap_until: int | None,
) -> None:
    monkeypatch.setattr(realtime, "TASK_END_TIMEOUT", 0.15)
    boundary = timings[-1][2]

    async def repair(*args, **kwargs):
        return transcription.UploadedTranscript(
            "".join(word for word, _, _ in timings),
            [
                {"text": word, "begin_time": start, "end_time": end}
                for word, start, end in timings
            ],
        )

    monkeypatch.setattr(realtime, "transcribe_upload", repair)
    server = fake(finals=False, draft_at=None, never_finish=True)
    with (
        make_app(tmp_path, server, "qwen-audio-3.1-asr-flash") as client,
        client.websocket_connect(V2.format(offset=0), headers=SIDECAR) as socket,
    ):
        socket.receive_json()
        (task,) = server.tasks
        socket.send_json({"type": "input_audio_buffer.append", "audio": audio(display_ms)})
        wait_for(lambda: task["bytes"] == display_ms * BYTES_PER_MS)
        sentence = {"sentence_id": 1, "text": live, "sentence_end": True}
        server.send(task, server.result(task["id"], sentence))
        assert socket.receive_json()["text"] == live
        socket.send_json(
            {"type": "input_audio_buffer.append", "audio": audio(boundary - display_ms)}
        )
        socket.send_json({"type": "input_audio_buffer.commit"})
        if gap_until is not None:
            assert socket.receive_json() == {
                "type": "transcript.gap", "start_ms": 0, "end_ms": gap_until, "reason": "provider"
            }
        tail = socket.receive_json()
        assert tail["text"] == " ".join(expected)
        assert [item["text"] for item in tail["sentences"]] == expected
        assert (tail["start_ms"], tail["end_ms"]) == (timings[-len(expected)][1], boundary)
        assert socket.receive_json() == {"type": "transcript.flushed", "until_ms": boundary}


def test_upload_uses_bounded_canonical_text_for_out_of_order_word_times(
    tmp_path: Path, fake, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(realtime, "TASK_END_TIMEOUT", 0.15)
    timings = [("First.", 0, 100), (" Middle", 400, 500), (" last.", 200, 300)]

    async def repair(*args, **kwargs):
        return transcription.UploadedTranscript(
            "".join(word for word, _, _ in timings),
            [
                {"text": word, "begin_time": start, "end_time": end}
                for word, start, end in timings
            ],
        )

    monkeypatch.setattr(realtime, "transcribe_upload", repair)
    server = fake(finals=False, draft_at=None, never_finish=True)
    with (
        make_app(tmp_path, server, "qwen-audio-3.1-asr-flash") as client,
        client.websocket_connect(V2.format(offset=0), headers=SIDECAR) as socket,
    ):
        socket.receive_json()
        (task,) = server.tasks
        socket.send_json({"type": "input_audio_buffer.append", "audio": audio(500)})
        wait_for(lambda: task["bytes"] == 5 * FRAME)
        first = {"sentence_id": 1, "text": "First.", "sentence_end": True}
        server.send(task, server.result(task["id"], first))
        live = socket.receive_json()
        socket.send_json({"type": "input_audio_buffer.commit"})
        tail = socket.receive_json()
        assert tail["final"] and tail["id"] != live["id"]
        assert tail["text"] == "Middle last."
        assert (tail["start_ms"], tail["end_ms"]) == (0, 500)
        assert tail["sentences"] == [{"text": "Middle last.", "start_ms": 0, "end_ms": 500}]
        assert socket.receive_json() == {"type": "transcript.flushed", "until_ms": 500}


def test_upload_excludes_a_draft_promoted_when_the_next_sentence_opened(
    tmp_path: Path, fake, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(realtime, "TASK_END_TIMEOUT", 0.15)

    async def repair(*args, **kwargs):
        return transcription.UploadedTranscript("A B", [])

    monkeypatch.setattr(realtime, "transcribe_upload", repair)
    server = fake(finals=False, draft_at=None, never_finish=True)
    with (
        make_app(tmp_path, server, "qwen-audio-3.1-asr-flash") as client,
        client.websocket_connect(V2.format(offset=0), headers=SIDECAR) as socket,
    ):
        socket.receive_json()
        (task,) = server.tasks
        socket.send_json({"type": "input_audio_buffer.append", "audio": audio(300)})
        wait_for(lambda: task["bytes"] == 3 * FRAME)
        for sid, text, start in ((1, "A", 0), (2, "B", 100)):
            draft = {"sentence_id": sid, "text": text, "begin_time": start}
            server.send(task, server.result(task["id"], draft))
        first, promoted, second = [socket.receive_json() for _ in range(3)]
        assert first["id"] == promoted["id"] != second["id"]
        socket.send_json({"type": "input_audio_buffer.commit"})
        repaired = socket.receive_json()
        assert repaired["id"] == second["id"] and repaired["final"]
        assert [promoted["text"], repaired["text"]] == ["A", "B"]
        assert socket.receive_json() == {"type": "transcript.flushed", "until_ms": 300}


def test_paraformer_sentences_without_ids_keep_one_id_each_across_results(
    tmp_path: Path, fake
) -> None:
    server = fake(finals=False, draft_at=None)
    with (
        make_app(tmp_path, server, "paraformer-realtime-v2", language="en") as client,
        client.websocket_connect(V2.format(offset=0) + "&context=title", headers=SIDECAR) as socket,
    ):
        assert socket.receive_json()["live"] == "stream"
        (task,) = server.tasks
        assert task["payload"]["parameters"]["language_hints"] == ["en"]
        assert "context" not in task["payload"]["input"]
        socket.send_json({"type": "input_audio_buffer.append", "audio": audio(600)})
        wait_for(lambda: task["bytes"] == 6 * FRAME)
        for start, word in ((0, "one"), (300, "two")):
            base = {"sentence_id": None, "begin_time": start}
            for update in (
                {"sentence_begin": True, "text": ""},
                {"text": word, "stash": {"text": "ignored"}},
                {"sentence_end": True, "text": word, "end_time": start + 300},
            ):
                server.send(task, server.result(task["id"], {**base, **update}))
        events = [socket.receive_json() for _ in range(4)]
        socket.send_json({"type": "input_audio_buffer.commit"})
        assert socket.receive_json() == {"type": "transcript.flushed", "until_ms": 600}
    first, end_first, second, end_second = events
    assert first["id"] == end_first["id"] != second["id"] == end_second["id"]
    assert [e["text"] for e in events] == ["one", "one", "two", "two"]
    assert [e["final"] for e in events] == [False, True, False, True]


@pytest.mark.parametrize("late_result", [False, True])
def test_empty_sentence_begin_separates_a_new_partial_from_an_open_draft(
    tmp_path: Path, fake, late_result: bool
) -> None:
    server = fake(finals=False, draft_at=None)
    with (
        make_app(tmp_path, server, "paraformer-realtime-v2") as client,
        client.websocket_connect(V2.format(offset=0), headers=SIDECAR) as socket,
    ):
        socket.receive_json()
        (task,) = server.tasks
        socket.send_json({"type": "input_audio_buffer.append", "audio": audio(600)})
        wait_for(lambda: task["bytes"] == 6 * FRAME)
        second_start = 50 if late_result else 300
        updates = [
            {"sentence_begin": True, "begin_time": 0, "end_time": 0, "text": "one"},
            {"sentence_begin": True, "begin_time": second_start, "text": ""},
            {"begin_time": second_start, "end_time": 0, "text": "two"},
        ]
        if late_result:
            updates.extend([
                {"begin_time": 0, "text": "One.", "sentence_end": True, "end_time": 50},
                {"begin_time": 0, "text": "late partial"},
            ])
        updates.append(
            {"begin_time": second_start, "text": "two", "sentence_end": True, "end_time": 600}
        )
        for update in updates:
            server.send(task, server.result(task["id"], {"sentence_id": None, **update}))
        socket.send_json({"type": "input_audio_buffer.commit"})
        first, sealed, second, final = (socket.receive_json() for _ in range(4))
        assert socket.receive_json() == {"type": "transcript.flushed", "until_ms": 600}
    assert first["id"] == sealed["id"] != second["id"] == final["id"]
    assert [e["final"] for e in (first, sealed, second, final)] == [False, True, False, True]
    assert (sealed["text"], sealed["end_ms"], second["text"]) == ("one", second_start, "two")
    assert final["text"] == "two"


def test_continuous_speech_rotates_qwen_task_at_ten_seconds_without_flushed(
    tmp_path: Path, fake, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(realtime.vad, "new_detector", lambda path=None: None)
    server = fake(draft_at=None, finals=False)
    with (
        make_app(tmp_path, server, "qwen-audio-3.1-asr-flash") as client,
        client.websocket_connect(V2.format(offset=0), headers=SIDECAR) as socket,
    ):
        socket.receive_json()
        # Send 11 s in 1 s bursts; rotation must trigger at 10 s with no transcript.flushed.
        for second in range(11):
            socket.send_json(
                {
                    "type": "input_audio_buffer.append",
                    "audio": audio(1_000),
                    "offset_ms": second * 1_000,
                }
            )
        wait_for(lambda: len(server.real_tasks()) == 2 and server.real_tasks()[1]["frames"] == 10)
        socket.send_json({"type": "input_audio_buffer.commit"})
        event = socket.receive_json()
    assert event == {"type": "transcript.flushed", "until_ms": 11_000}
    first, second = server.real_tasks()
    assert first["bytes"] == 10_000 * BYTES_PER_MS
    assert second["bytes"] == 1_000 * BYTES_PER_MS


def test_vad_silence_rotation_fires_without_emitting_flushed(
    tmp_path: Path, fake, monkeypatch: pytest.MonkeyPatch
) -> None:
    class ScriptedDetector:
        def __init__(self) -> None:
            self.calls = 0

        def __call__(self, _frame: bytes) -> float:
            self.calls += 1
            # First ~512 ms speech (16 frames), then quiet.
            return 0.9 if self.calls <= 16 else 0.05

        def reset(self) -> None:
            pass

    monkeypatch.setattr(realtime.vad, "new_detector", lambda path=None: ScriptedDetector())
    server = fake(draft_at=None, finals=False)
    with (
        make_app(tmp_path, server, "qwen-audio-3.1-asr-flash") as client,
        client.websocket_connect(V2.format(offset=0), headers=SIDECAR) as socket,
    ):
        socket.receive_json()
        # Send speech first so task 1 starts, then 1400 ms silence triggers internal rotation.
        socket.send_json({"type": "input_audio_buffer.append", "audio": audio(500)})
        wait_for(lambda: bool(server.real_tasks()) and server.real_tasks()[0]["frames"] == 5)
        socket.send_json(
            {"type": "input_audio_buffer.append", "audio": audio(1_400), "offset_ms": 500}
        )
        wait_for(lambda: bool(server.real_tasks()) and server.real_tasks()[0]["finished"])
        socket.send_json(
            {"type": "input_audio_buffer.append", "audio": audio(200), "offset_ms": 1_900}
        )
        wait_for(lambda: len(server.real_tasks()) == 2 and server.real_tasks()[1]["frames"] == 2)
        socket.send_json({"type": "input_audio_buffer.commit"})
        assert socket.receive_json() == {"type": "transcript.flushed", "until_ms": 2_100}


def test_dictation_finish_stalled_promotes_visible_draft_and_flushes_promptly(
    tmp_path: Path, fake, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(realtime, "TASK_END_TIMEOUT", 0.3)

    def fail_upload(request: httpx.Request) -> httpx.Response:
        return httpx.Response(500, json={"message": "upload failed"})

    server = fake(finals=False, never_finish=True)
    monkeypatch.setattr("gunther.main.AsrHttpTransport", lambda: httpx.MockTransport(fail_upload))
    with (
        make_app(tmp_path, server, "qwen-audio-3.1-asr-flash") as client,
        client.websocket_connect(
            V2.format(offset=0) + "&purpose=dictation&stream=true", headers=SIDECAR
        ) as socket,
    ):
        assert socket.receive_json()["live"] == "stream"
        socket.send_json({"type": "input_audio_buffer.append", "audio": audio(400)})
        draft = socket.receive_json()
        assert draft["final"] is False and draft["text"] == "We'll use"
        started = time.monotonic()
        socket.send_json({"type": "input_audio_buffer.commit"})
        promoted = socket.receive_json()
        flushed = _expect_unheard_tail(socket)
        elapsed = time.monotonic() - started
    assert promoted["id"] == draft["id"] and promoted["final"] is True
    assert promoted["text"] == "We'll use"
    assert flushed == {"type": "transcript.flushed", "until_ms": 400}
    assert elapsed < 3.0


def test_dictation_finish_is_immediate_when_exact_coverage_confirmed(
    tmp_path: Path, fake, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(realtime, "TASK_END_TIMEOUT", 5.0)
    server = fake(draft_at=None, finals=False, never_finish=True)
    with (
        make_app(tmp_path, server, "qwen-audio-3.1-asr-flash") as client,
        client.websocket_connect(
            V2.format(offset=0) + "&purpose=dictation&stream=true", headers=SIDECAR
        ) as socket,
    ):
        assert socket.receive_json()["live"] == "stream"
        (task,) = server.tasks
        socket.send_json({"type": "input_audio_buffer.append", "audio": audio(400)})
        wait_for(lambda: task["bytes"] == 4 * FRAME)
        server.send(
            task,
            server.result(
                task["id"],
                {"sentence_id": 1, "sentence_end": True, "text": "done", "end_time": 400},
            ),
        )
        assert socket.receive_json()["final"] is True
        started = time.monotonic()
        socket.send_json({"type": "input_audio_buffer.commit"})
        flushed = socket.receive_json()
        assert time.monotonic() - started < 1.0
    assert flushed == {"type": "transcript.flushed", "until_ms": 400}


def test_dictation_finish_immediate_on_confirmed_silent_tail_only(
    tmp_path: Path, fake, monkeypatch: pytest.MonkeyPatch
) -> None:
    class SilentDetector:
        def __call__(self, _frame: bytes) -> float:
            return 0.05

        def reset(self) -> None:
            pass

    monkeypatch.setattr(realtime, "TASK_END_TIMEOUT", 5.0)
    monkeypatch.setattr(realtime.vad, "new_detector", lambda path=None: SilentDetector())
    server = fake(draft_at=None, finals=False, never_finish=True)
    with (
        make_app(tmp_path, server, "qwen-audio-3.1-asr-flash") as client,
        client.websocket_connect(
            V2.format(offset=0) + "&purpose=dictation&stream=true", headers=SIDECAR
        ) as socket,
    ):
        socket.receive_json()
        (task,) = server.tasks
        # 416 ms is 13 whole 32 ms frames: final confirms 0..288 ms, leaving 128 ms silent tail.
        socket.send_json({"type": "input_audio_buffer.append", "audio": audio(416)})
        wait_for(lambda: task["bytes"] == 416 * BYTES_PER_MS)
        server.send(
            task,
            server.result(
                task["id"],
                {"sentence_id": 1, "sentence_end": True, "text": "hi", "end_time": 288},
            ),
        )
        assert socket.receive_json()["final"] is True
        started = time.monotonic()
        socket.send_json({"type": "input_audio_buffer.commit"})
        assert socket.receive_json() == {"type": "transcript.flushed", "until_ms": 416}
        assert time.monotonic() - started < 1.0


def test_dictation_finish_does_not_skip_voiced_short_tail(
    tmp_path: Path, fake, monkeypatch: pytest.MonkeyPatch
) -> None:
    class VoicedDetector:
        def __call__(self, _frame: bytes) -> float:
            return 0.9

        def reset(self) -> None:
            pass

    monkeypatch.setattr(realtime, "TASK_END_TIMEOUT", 0.3)
    monkeypatch.setattr(realtime.vad, "new_detector", lambda path=None: VoicedDetector())
    server = fake(draft_at=None, finals=False, never_finish=True)
    with (
        make_app(tmp_path, server, "qwen-audio-3.1-asr-flash") as client,
        client.websocket_connect(
            V2.format(offset=0) + "&purpose=dictation&stream=true", headers=SIDECAR
        ) as socket,
    ):
        socket.receive_json()
        (task,) = server.tasks
        socket.send_json({"type": "input_audio_buffer.append", "audio": audio(416)})
        wait_for(lambda: task["bytes"] == 416 * BYTES_PER_MS)
        server.send(
            task,
            server.result(
                task["id"],
                {"sentence_id": 1, "sentence_end": True, "text": "hi", "end_time": 288},
            ),
        )
        assert socket.receive_json()["final"] is True
        socket.send_json({"type": "input_audio_buffer.commit"})
        wait_for(lambda: task["finished"])
        server.send(
            task,
            server.result(
                task["id"],
                {
                    "sentence_id": 2,
                    "sentence_end": True,
                    "text": "there",
                    "begin_time": 288,
                    "end_time": 416,
                },
            ),
        )
        assert socket.receive_json()["text"] == "there"
        server.end(task)
        assert socket.receive_json() == {"type": "transcript.flushed", "until_ms": 416}


def test_qwen_vocabulary_forwarded_and_no_recent_leaked(tmp_path: Path, fake) -> None:
    server = fake()
    with make_app(tmp_path, server, "qwen-audio-3.1-asr-flash") as client:
        saved = client.put(
            "/api/settings/speech/roles",
            headers=SIDECAR,
            json={
                "roles": {
                    "recording": {"model": "qwen/qwen-audio-3.1-asr-flash", "stream": True},
                    "dictation": {"model": "qwen/qwen-audio-3.1-asr-flash", "stream": False},
                },
                "vocabulary": ["Gunther", "DashScope"],
            },
        )
        assert saved.status_code == 200
        with client.websocket_connect(
            V2.format(offset=0) + "&context=Lecture", headers=SIDECAR
        ) as socket:
            socket.receive_json()
            socket.send_json({"type": "input_audio_buffer.append", "audio": audio(600)})
            socket.receive_json()
            socket.receive_json()
            socket.send_json({"type": "input_audio_buffer.commit"})
            wait_for(lambda: server.real_tasks()[0]["finished"])
            socket.send_json(
                {"type": "input_audio_buffer.append", "audio": audio(100), "offset_ms": 700}
            )
            wait_for(lambda: len(server.real_tasks()) == 2)
    second_ctx = [
        turn["content"][0]["text"] for turn in server.real_tasks()[1]["payload"]["input"]["context"]
    ]
    assert second_ctx == ["Gunther, DashScope", "Lecture"]
    assert all("We'll use it." not in text for text in second_ctx)


def test_empty_upload_recovery_promotes_draft_and_clears_slot_before_resume(
    tmp_path: Path, fake, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(realtime, "TASK_END_TIMEOUT", 0.25)

    def empty_upload(request: httpx.Request) -> httpx.Response:
        return httpx.Response(400, json={"code": "ASR_RESPONSE_HAVE_NO_WORDS"})

    server = fake(finals=False, never_finish=True)
    monkeypatch.setattr("gunther.main.AsrHttpTransport", lambda: httpx.MockTransport(empty_upload))
    with (
        make_app(tmp_path, server, "qwen-audio-3.1-asr-flash") as client,
        client.websocket_connect(V2.format(offset=0), headers=SIDECAR) as socket,
    ):
        socket.receive_json()
        socket.send_json({"type": "input_audio_buffer.append", "audio": audio(400)})
        draft_a = socket.receive_json()
        socket.send_json({"type": "input_audio_buffer.commit"})
        promoted_a = socket.receive_json()
        flushed_a = _expect_unheard_tail(socket)
        assert promoted_a["id"] == draft_a["id"] and promoted_a["final"] is True
        assert promoted_a["text"] == draft_a["text"]
        assert flushed_a == {"type": "transcript.flushed", "until_ms": 400}

        # Resume and receive direct final B: must allocate a fresh piece ID != draft_a["id"].
        server.draft_at = None
        socket.send_json(
            {"type": "input_audio_buffer.append", "audio": audio(300), "offset_ms": 400}
        )
        wait_for(lambda: len(server.real_tasks()) == 2 and server.real_tasks()[1]["frames"] == 3)
        task2 = server.real_tasks()[1]
        server.send(
            task2,
            server.result(
                task2["id"],
                {
                    "sentence_id": 1,
                    "sentence_end": True,
                    "text": "final B",
                    "begin_time": 0,
                    "end_time": 300,
                },
            ),
        )
        final_b = socket.receive_json()
        assert final_b["final"] is True and final_b["text"] == "final B"
        assert final_b["id"] != draft_a["id"]


def test_shifted_start_replay_partial_stays_bound_to_original_draft_id(
    tmp_path: Path, fake
) -> None:
    server = fake(draft_at=None, finals=False)
    with (
        make_app(tmp_path, server, "qwen-audio-3.1-asr-flash") as client,
        client.websocket_connect(V2.format(offset=0), headers=SIDECAR) as socket,
    ):
        socket.receive_json()
        (task1,) = server.tasks
        socket.send_json({"type": "input_audio_buffer.append", "audio": audio(1_000)})
        wait_for(lambda: task1["bytes"] == 10 * FRAME)
        server.send(
            task1,
            server.result(
                task1["id"],
                {"sentence_id": 1, "text": "hello world", "begin_time": 650, "end_time": 900},
            ),
        )
        draft1 = socket.receive_json()
        assert draft1["final"] is False and draft1["start_ms"] == 650
        server.disconnect(task1)
        wait_for(lambda: len(server.tasks) == 2 and server.tasks[1]["bytes"] == 10 * FRAME)
        task2 = server.tasks[1]
        # Replay shifts start_ms slightly from 650 ms -> 670 ms.
        server.send(
            task2,
            server.result(
                task2["id"],
                {
                    "sentence_id": 1,
                    "text": "hello world today",
                    "begin_time": 670,
                    "end_time": 900,
                },
            ),
        )
        replay_draft = socket.receive_json()
        assert replay_draft["id"] == draft1["id"]
        assert replay_draft["final"] is False
        assert replay_draft["text"] == "hello world today"


def test_discarded_vad_score_prevents_silent_tail_fast_finish_shortcut(
    tmp_path: Path, fake, monkeypatch: pytest.MonkeyPatch
) -> None:
    stream_ref: list[realtime._LiveStream] = []
    orig_init = realtime._LiveStream.__init__

    def capture_init(self, *args, **kwargs):
        orig_init(self, *args, **kwargs)
        stream_ref.append(self)

    class SilentDetector:
        def __call__(self, _frame: bytes) -> float:
            return 0.05

        def reset(self) -> None:
            pass

    monkeypatch.setattr(realtime._LiveStream, "__init__", capture_init)
    monkeypatch.setattr(realtime, "TASK_END_TIMEOUT", 0.3)
    monkeypatch.setattr(realtime.vad, "new_detector", lambda path=None: SilentDetector())
    server = fake(draft_at=None, finals=False, never_finish=True)
    with (
        make_app(tmp_path, server, "qwen-audio-3.1-asr-flash") as client,
        client.websocket_connect(
            V2.format(offset=0) + "&purpose=dictation&stream=true", headers=SIDECAR
        ) as socket,
    ):
        socket.receive_json()
        (task,) = server.tasks
        socket.send_json({"type": "input_audio_buffer.append", "audio": audio(416)})
        wait_for(lambda: task["bytes"] == 416 * BYTES_PER_MS)
        server.send(
            task,
            server.result(
                task["id"],
                {"sentence_id": 1, "sentence_end": True, "text": "hi", "end_time": 288},
            ),
        )
        assert socket.receive_json()["final"] is True
        # Reset VAD state (simulating an invalidated/discarded epoch).
        stream_ref[0]._reset_vad_state()
        socket.send_json({"type": "input_audio_buffer.commit"})
        # Must NOT take the silent-tail fast finish shortcut; must send finish-task.
        wait_for(lambda: task["finished"])
        server.end(task)
        assert socket.receive_json() == {"type": "transcript.flushed", "until_ms": 416}


def test_word_end_time_past_submitted_until_falls_back_to_canonical_span(
    tmp_path: Path, fake
) -> None:
    server = fake(draft_at=None, finals=False)
    with (
        make_app(tmp_path, server, "qwen-audio-3.1-asr-flash") as client,
        client.websocket_connect(V2.format(offset=0), headers=SIDECAR) as socket,
    ):
        socket.receive_json()
        (task,) = server.tasks
        socket.send_json({"type": "input_audio_buffer.append", "audio": audio(400)})
        wait_for(lambda: task["bytes"] == 4 * FRAME)
        server.send(
            task,
            server.result(
                task["id"],
                {
                    "sentence_id": 1,
                    "sentence_end": True,
                    "text": "short clip",
                    "begin_time": 0,
                    "end_time": 400,
                    "words": [
                        {"text": "short", "begin_time": 0, "end_time": 200},
                        {"text": " clip", "begin_time": 200, "end_time": 900},
                    ],
                },
            ),
        )
        final = socket.receive_json()
    assert final["text"] == "short clip"
    assert final["start_ms"] == 0 and final["end_ms"] == 400
    assert final["sentences"] == [{"start_ms": 0, "end_ms": 400, "text": "short clip"}]


def test_dictation_unified_2_2s_deadline_caps_finish_and_settle_upload(
    tmp_path: Path, fake, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def slow_upload(request: httpx.Request) -> httpx.Response:
        await asyncio.sleep(5.0)
        return httpx.Response(200, json={"output": {"text": "too late"}})

    server = fake(finals=False, never_finish=True)
    monkeypatch.setattr("gunther.main.AsrHttpTransport", lambda: httpx.MockTransport(slow_upload))
    with (
        make_app(tmp_path, server, "qwen-audio-3.1-asr-flash") as client,
        client.websocket_connect(
            V2.format(offset=0) + "&purpose=dictation&stream=true", headers=SIDECAR
        ) as socket,
    ):
        socket.receive_json()
        socket.send_json({"type": "input_audio_buffer.append", "audio": audio(400)})
        draft = socket.receive_json()
        started = time.monotonic()
        socket.send_json({"type": "input_audio_buffer.commit"})
        promoted = socket.receive_json()
        flushed = _expect_unheard_tail(socket)
        elapsed = time.monotonic() - started
    assert promoted["id"] == draft["id"] and promoted["final"] is True
    assert promoted["text"] == draft["text"]
    assert flushed == {"type": "transcript.flushed", "until_ms": 400}
    assert elapsed < 2.8


def test_the_live_address_is_on_the_same_host_as_the_saved_one() -> None:
    assert (
        stream_url("https://maas.qianwenaiapi.com/compatible-mode/v1")
        == "wss://maas.qianwenaiapi.com/api-ws/v1/inference"
    )
    assert stream_url("http://127.0.0.1:9") == "ws://127.0.0.1:9/api-ws/v1/inference"
    assert BYTES_PER_MS == 32


def test_the_live_socket_goes_direct_even_with_a_socks_proxy_in_the_system(monkeypatch):
    """A VPN app's SOCKS proxy made websockets ask for python-socks and fail the request."""

    monkeypatch.setenv("ALL_PROXY", "socks5://127.0.0.1:9")
    monkeypatch.setenv("HTTPS_PROXY", "socks5://127.0.0.1:9")
    reason = asyncio.run(
        realtime.try_qwen_live("http://127.0.0.1:9", "sk-test", "qwen-audio-3.1-asr-flash")
    )
    assert reason is not None and reason.startswith("could not connect")


def test_an_unsupported_socks_proxy_only_fails_at_the_http_asr_request(
    tmp_path: Path, fake, monkeypatch: pytest.MonkeyPatch
) -> None:
    for variable in ("all_proxy", "http_proxy", "https_proxy", "no_proxy"):
        monkeypatch.delenv(variable, raising=False)
        monkeypatch.delenv(variable.upper(), raising=False)
    monkeypatch.setenv("ALL_PROXY", "socks5://127.0.0.1:9")
    monkeypatch.setitem(sys.modules, "socksio", None)
    server = fake()
    with make_app(tmp_path, server, "qwen-audio-3.1-asr-flash") as client:
        assert client.get("/api/health", headers=SIDECAR).is_success
        with client.websocket_connect(V2.format(offset=0), headers=SIDECAR) as socket:
            assert socket.receive_json()["live"] == "stream"
            socket.send_json({"type": "input_audio_buffer.append", "audio": audio(400)})
            assert socket.receive_json()["final"] is False
            assert socket.receive_json()["final"] is True
            socket.send_json({"type": "input_audio_buffer.commit"})
            assert socket.receive_json() == {"type": "transcript.flushed", "until_ms": 400}

        dictation = V2.format(offset=0) + "&purpose=dictation"
        with client.websocket_connect(dictation, headers=SIDECAR) as socket:
            assert socket.receive_json()["stream"] is False
            socket.send_json({"type": "input_audio_buffer.append", "audio": audio(100)})
            socket.send_json({"type": "input_audio_buffer.commit"})
            error = socket.receive_json()
            assert error["type"] == "service.error" and error["code"] == "segment_failed"
            assert error["message"] == transcription.ASR_CONNECTION_PROBLEM
            assert "127.0.0.1" not in error["message"]

        roles = {"dictation": {"model": "sensevoice/sensevoice-small", "stream": True}}
        saved = client.put("/api/settings/speech/roles", headers=SIDECAR, json={"roles": roles})
        assert saved.is_success
        with client.websocket_connect(dictation, headers=SIDECAR) as socket:
            error = socket.receive_json()
            assert error["type"] == "service.error" and error["code"] == "provider_unavailable"
            assert error["message"] == transcription.ASR_CONNECTION_PROBLEM
            assert "127.0.0.1" not in error["message"]

        assert client.get("/api/health", headers=SIDECAR).is_success


def test_untimed_original_draft_settles_on_covering_final_and_subsequent_speech(
    tmp_path: Path, fake
) -> None:
    server = fake(draft_at=None, finals=False)
    with (
        make_app(tmp_path, server, "qwen-audio-3.1-asr-flash") as client,
        client.websocket_connect(V2.format(offset=0), headers=SIDECAR) as socket,
    ):
        socket.receive_json()
        (task1,) = server.tasks
        socket.send_json({"type": "input_audio_buffer.append", "audio": audio(600)})
        wait_for(lambda: task1["bytes"] == 6 * FRAME)
        # Original draft omits end_time; bound comes from task1's 600ms submitted audio.
        server.send(
            task1,
            server.result(task1["id"], {"sentence_id": 1, "text": "one two", "begin_time": 0}),
        )
        draft = socket.receive_json()
        server.disconnect(task1)
        wait_for(lambda: len(server.tasks) == 2 and server.tasks[1]["bytes"] == 6 * FRAME)
        task2 = server.tasks[1]
        socket.send_json({"type": "input_audio_buffer.append", "audio": audio(400)})
        wait_for(lambda: task2["bytes"] == 10 * FRAME)
        # Timed replay final covering 0..600ms settles the untimed original draft cleanly.
        server.send(
            task2,
            server.result(
                task2["id"],
                {
                    "sentence_id": 1,
                    "sentence_end": True,
                    "text": "one two.",
                    "begin_time": 0,
                    "end_time": 600,
                },
            ),
        )
        first = socket.receive_json()
        # Subsequent speech at 600..1000ms must NOT be discarded!
        server.send(
            task2,
            server.result(
                task2["id"],
                {
                    "sentence_id": 2,
                    "sentence_end": True,
                    "text": "three.",
                    "begin_time": 600,
                    "end_time": 1_000,
                },
            ),
        )
        second = socket.receive_json()
    assert first["id"] == draft["id"] and first["text"] == "one two."
    assert second["id"] != draft["id"] and second["text"] == "three."


def test_zero_width_partial_survives_timeout(
    tmp_path: Path, fake, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(realtime, "TASK_END_TIMEOUT", 0.15)
    server = fake(draft_at=None, finals=False, never_finish=True)
    with (
        make_app(tmp_path, server, "paraformer-realtime-v2") as client,
        client.websocket_connect(V2.format(offset=0), headers=SIDECAR) as socket,
    ):
        socket.receive_json()
        (task1,) = server.tasks
        socket.send_json({"type": "input_audio_buffer.append", "audio": audio(400)})
        wait_for(lambda: task1["bytes"] == 4 * FRAME)
        sentence = {"text": "visible", "begin_time": 0, "end_time": 0}
        server.send(task1, server.result(task1["id"], sentence))
        draft = socket.receive_json()
        socket.send_json({"type": "input_audio_buffer.commit"})
        promoted = socket.receive_json()
        assert promoted["id"] == draft["id"] and promoted["final"]
        assert (promoted["text"], promoted["end_ms"]) == ("visible", 400)
        assert socket.receive_json() == {"type": "transcript.flushed", "until_ms": 400}


def test_stalled_partial_replay_keeps_the_original_observation_boundary(
    tmp_path: Path, fake, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(realtime, "DICTATION_TOTAL_FINISH_BUDGET", 0.4)
    server = fake(draft_at=None, finals=False)
    with (
        make_app(tmp_path, server, "paraformer-realtime-v2") as client,
        client.websocket_connect(
            V2.format(offset=0) + "&purpose=dictation&stream=true", headers=SIDECAR
        ) as socket,
    ):
        socket.receive_json()
        (first,) = server.tasks
        socket.send_json({"type": "input_audio_buffer.append", "audio": audio(1100)})
        wait_for(lambda: first["bytes"] == 11 * FRAME)
        sentence = {"begin_time": 300, "end_time": 900, "text": "preserved"}
        server.send(first, server.result(first["id"], sentence))
        draft = socket.receive_json()

        connect = realtime.connect
        blocked = threading.Event()

        async def slow_replay(*args, **kwargs):
            upstream = await connect(*args, **kwargs)
            send = upstream.send
            replayed = 0

            async def send_prefix(message, *args, **kwargs):
                nonlocal replayed
                if isinstance(message, bytes):
                    if replayed == 3 * FRAME:
                        blocked.set()
                        await asyncio.Event().wait()
                    replayed += len(message)
                await send(message, *args, **kwargs)

            upstream.send = send_prefix
            return upstream

        monkeypatch.setattr(realtime, "connect", slow_replay)
        server.disconnect(first)
        assert blocked.wait(2)
        socket.send_json({"type": "input_audio_buffer.commit"})
        promoted = socket.receive_json()
        assert promoted["id"] == draft["id"] and promoted["text"] == "preserved"
        assert (promoted["start_ms"], promoted["end_ms"]) == (300, 900)
        gap = socket.receive_json()
        assert (gap["type"], gap["start_ms"], gap["end_ms"]) == ("transcript.gap", 900, 1100)
        assert socket.receive_json() == {"type": "transcript.flushed", "until_ms": 1100}


def _restart_after_short_draft(server: FakeQwen, socket: WebSocket):
    socket.receive_json()
    (task1,) = server.tasks
    socket.send_json({"type": "input_audio_buffer.append", "audio": audio(1100)})
    wait_for(lambda: task1["bytes"] == 11 * FRAME)
    sentence = {"begin_time": 0, "end_time": 100, "text": "first"}
    server.send(task1, server.result(task1["id"], sentence))
    draft = socket.receive_json()
    server.disconnect(task1)
    wait_for(lambda: len(server.tasks) == 2 and server.tasks[1]["bytes"] == 11 * FRAME)
    retry = server.tasks[1]
    return draft, retry


def _send_replay_suffix(
    server: FakeQwen, retry: dict[str, Any], later_begin: int = 100, sid: int | None = 2
) -> None:
    later = {
        "sentence_id": sid, "text": "second", "begin_time": later_begin, "end_time": 1100,
        "sentence_end": True,
    }
    server.send(retry, server.result(retry["id"], later))


@pytest.mark.parametrize("side", ["prefix", "suffix", "crossing_90", "crossing_99"])
def test_paired_repair_replaces_only_the_interval_it_recognizes_on_replay(
    tmp_path: Path, fake, monkeypatch: pytest.MonkeyPatch, side: str
) -> None:
    monkeypatch.setattr(realtime, "TASK_END_TIMEOUT", 0.15)
    starts = {"suffix": 100, "crossing_90": 90, "crossing_99": 99}
    timings = [("corrected", 0, 100)] if side == "prefix" else [("updated", starts[side], 1100)]

    async def repair(*args, **kwargs):
        return transcription.UploadedTranscript(
            "".join(word for word, _, _ in timings),
            [
                {"text": word, "begin_time": start, "end_time": end}
                for word, start, end in timings
            ],
        )

    monkeypatch.setattr(realtime, "transcribe_upload", repair)
    server = fake(finals=False, draft_at=None, never_finish=True)
    with (
        make_app(tmp_path, server, "qwen-audio-3.1-asr-flash") as client,
        client.websocket_connect(V2.format(offset=0), headers=SIDECAR) as socket,
    ):
        draft, retry = _restart_after_short_draft(server, socket)
        _send_replay_suffix(server, retry)
        socket.send_json({"type": "input_audio_buffer.commit"})
        first, second = socket.receive_json(), socket.receive_json()
        assert first["id"] == draft["id"] != second["id"]
        assert first["final"] and second["final"]
        assert (first["start_ms"], first["end_ms"]) == (0, 100)
        assert (second["start_ms"], second["end_ms"]) == (100, 1100)
        assert second["sentences"][0]["start_ms"] == 100
        assert (first["text"], second["text"]) == (
            ("corrected", "second") if side == "prefix" else ("first", "updated")
        )
        assert socket.receive_json() == {"type": "transcript.flushed", "until_ms": 1100}


@pytest.mark.parametrize("canonical_matches", [True, False])
def test_upload_preserves_a_buffered_middle_and_requires_canonical_word_agreement(
    tmp_path: Path, fake, monkeypatch: pytest.MonkeyPatch, canonical_matches: bool
) -> None:
    monkeypatch.setattr(realtime, "TASK_END_TIMEOUT", 0.15)

    async def repair(*args, **kwargs):
        return transcription.UploadedTranscript(
            "repaired. ending." if canonical_matches else "repaired? ending.",
            [
                {"text": "repaired", "punctuation": ".", "begin_time": 0, "end_time": 100},
                {"text": " ending", "punctuation": ".", "begin_time": 600, "end_time": 1100},
            ],
        )

    monkeypatch.setattr(realtime, "transcribe_upload", repair)
    server = fake(finals=False, draft_at=None, never_finish=True)
    with (
        make_app(tmp_path, server, "qwen-audio-3.1-asr-flash") as client,
        client.websocket_connect(V2.format(offset=0), headers=SIDECAR) as socket,
    ):
        draft, retry = _restart_after_short_draft(server, socket)
        middle = {
            "sentence_id": 2, "begin_time": 100, "end_time": 600,
            "sentence_end": True, "text": "middle",
        }
        server.send(retry, server.result(retry["id"], middle))
        socket.send_json({"type": "input_audio_buffer.commit"})
        first, second = socket.receive_json(), socket.receive_json()
        assert first["id"] == draft["id"] != second["id"]
        assert first["final"] and second["final"]
        assert (first["start_ms"], first["end_ms"]) == (0, 100)
        assert first["text"] == ("repaired." if canonical_matches else "first")
        assert (second["text"], second["start_ms"], second["end_ms"]) == ("middle", 100, 600)
        tail = socket.receive_json()
        assert (tail["start_ms"], tail["end_ms"]) == (600, 1100)
        if canonical_matches:
            assert tail["final"] and tail["text"] == "ending."
            assert tail["id"] not in {first["id"], second["id"]}
        else:
            assert tail["type"] == "transcript.gap"
        assert socket.receive_json() == {"type": "transcript.flushed", "until_ms": 1100}


@pytest.mark.parametrize("heard", ["A", ""])
def test_empty_or_already_published_upload_keeps_draft_and_buffered_final_on_stop(
    tmp_path: Path, fake, monkeypatch: pytest.MonkeyPatch, heard: str
) -> None:
    monkeypatch.setattr(realtime, "TASK_END_TIMEOUT", 0.15)

    async def repair(*args, **kwargs):
        return transcription.UploadedTranscript(heard, [])

    monkeypatch.setattr(realtime, "transcribe_upload", repair)
    server = fake(finals=False, draft_at=None, never_finish=True)
    with (
        make_app(tmp_path, server, "qwen-audio-3.1-asr-flash") as client,
        client.websocket_connect(V2.format(offset=0), headers=SIDECAR) as socket,
    ):
        socket.receive_json()
        (first,) = server.tasks
        socket.send_json({"type": "input_audio_buffer.append", "audio": audio(100)})
        wait_for(lambda: first["bytes"] == FRAME)
        published = {"sentence_id": 1, "text": "A", "sentence_end": True}
        server.send(first, server.result(first["id"], published))
        live = socket.receive_json()
        assert live["text"] == "A" and live["final"]
        socket.send_json({"type": "input_audio_buffer.append", "audio": audio(200)})
        wait_for(lambda: first["bytes"] == 3 * FRAME)
        partial = {"sentence_id": 2, "text": "B", "begin_time": 100, "end_time": 200}
        server.send(first, server.result(first["id"], partial))
        draft = socket.receive_json()
        server.disconnect(first)
        wait_for(lambda: len(server.tasks) == 2 and server.tasks[1]["bytes"] == 3 * FRAME)
        retry = server.tasks[1]
        later = {
            "sentence_id": 3, "begin_time": 200, "end_time": 300, "text": "C", "sentence_end": True
        }
        server.send(retry, server.result(retry["id"], later))
        socket.send_json({"type": "input_audio_buffer.commit"})
        before, after = socket.receive_json(), socket.receive_json()
        assert before["id"] == draft["id"] != after["id"]
        assert before["final"] and after["final"]
        assert (before["text"], before["start_ms"], before["end_ms"]) == ("B", 100, 200)
        assert (after["text"], after["start_ms"], after["end_ms"]) == ("C", 200, 300)
        assert socket.receive_json() == {"type": "transcript.flushed", "until_ms": 300}



@pytest.mark.parametrize("sid", [2, None])
@pytest.mark.parametrize("revision", ["provisional_first", "timed_first", "suffix_only"])
def test_replay_sentence_revisions_cannot_replace_an_unrelated_prefix(
    tmp_path: Path, fake, revision: str, sid: int | None
) -> None:
    server = fake(draft_at=None, finals=False)
    with (
        make_app(tmp_path, server, "paraformer-realtime-v2") as client,
        client.websocket_connect(V2.format(offset=0), headers=SIDECAR) as socket,
    ):
        draft, retry = _restart_after_short_draft(server, socket)
        provisional = {"sentence_id": sid, "sentence_end": True, "text": "tentative"}
        if revision == "suffix_only":
            provisional["begin_time"] = 100
        if revision == "timed_first":
            _send_replay_suffix(server, retry, sid=sid)
        server.send(retry, server.result(retry["id"], provisional))
        if revision == "provisional_first":
            _send_replay_suffix(server, retry, sid=sid)
        socket.send_json({"type": "input_audio_buffer.commit"})
        first = socket.receive_json()
        assert first["id"] == draft["id"] and first["text"] == "first"
        assert first["final"] and first["end_ms"] == 100
        later = socket.receive_json()
        if revision == "suffix_only":
            assert (later["type"], later["start_ms"], later["end_ms"]) == (
                "transcript.gap", 100, 1100
            )
        else:
            assert later["id"] != draft["id"] and later["text"] == "second"
            assert (later["start_ms"], later["end_ms"]) == (100, 1100)
        assert socket.receive_json() == {"type": "transcript.flushed", "until_ms": 1100}


def test_second_reconnect_expiry_keeps_disjoint_replay_speech(
    tmp_path: Path, fake, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(realtime, "DICTATION_TOTAL_FINISH_BUDGET", 0.4)
    server = fake(draft_at=None, finals=False)
    with (
        make_app(tmp_path, server, "paraformer-realtime-v2") as client,
        client.websocket_connect(
            V2.format(offset=0) + "&purpose=dictation&stream=true", headers=SIDECAR
        ) as socket,
    ):
        draft, retry = _restart_after_short_draft(server, socket)
        _send_replay_suffix(server, retry)
        connecting = threading.Event()

        async def stalled_connect(*args, **kwargs):
            connecting.set()
            await asyncio.Event().wait()

        monkeypatch.setattr(realtime, "_connect_live_socket", stalled_connect)
        server.disconnect(retry)
        assert connecting.wait(3)
        socket.send_json({"type": "input_audio_buffer.commit"})
        first, second = socket.receive_json(), socket.receive_json()
        assert first["id"] == draft["id"] != second["id"]
        assert first["final"] and second["final"]
        assert (first["text"], first["start_ms"], first["end_ms"]) == ("first", 0, 100)
        assert (second["text"], second["start_ms"], second["end_ms"]) == ("second", 100, 1100)
        assert socket.receive_json() == {"type": "transcript.flushed", "until_ms": 1100}


@pytest.mark.parametrize("order", ["suffix_first", "prefix_first", "no_suffix", "timeout"])
def test_repeated_recording_interval_replaces_carried_final_across_task_numbers(
    tmp_path: Path, fake, monkeypatch: pytest.MonkeyPatch, order: str
) -> None:
    monkeypatch.setattr(realtime, "TASK_END_TIMEOUT", 0.2)
    server = fake(draft_at=None, finals=False, never_finish=order == "timeout")
    with (
        make_app(tmp_path, server, "paraformer-realtime-v2") as client,
        client.websocket_connect(V2.format(offset=0), headers=SIDECAR) as socket,
    ):
        draft, retry = _restart_after_short_draft(server, socket)
        _send_replay_suffix(server, retry)
        server.disconnect(retry)
        wait_for(lambda: len(server.tasks) == 3 and server.tasks[2]["bytes"] == 11 * FRAME)
        task = server.tasks[2]
        revised = (
            {"sentence_id": 9, "begin_time": 100, "end_time": 1100, "text": "revised second"},
            {"sentence_id": 2, "begin_time": 0, "end_time": 100, "text": "revised first"},
        )
        if order == "prefix_first":
            revised = revised[::-1]
        elif order in ("no_suffix", "timeout"):
            revised = revised[1:]
        for sentence in revised:
            server.send(task, server.result(task["id"], {**sentence, "sentence_end": True}))
        socket.send_json({"type": "input_audio_buffer.commit"})
        first, second = socket.receive_json(), socket.receive_json()
        assert first["id"] == draft["id"] != second["id"]
        assert first["final"] and second["final"]
        expected = "second" if order in ("no_suffix", "timeout") else "revised second"
        assert (first["text"], second["text"]) == ("revised first", expected)
        assert socket.receive_json() == {"type": "transcript.flushed", "until_ms": 1100}


def test_revised_prefix_cannot_acknowledge_the_previous_attempts_unsent_suffix(
    tmp_path: Path, fake, monkeypatch: pytest.MonkeyPatch
) -> None:
    server = fake(draft_at=None, finals=False)
    with (
        make_app(tmp_path, server, "paraformer-realtime-v2") as client,
        client.websocket_connect(V2.format(offset=0), headers=SIDECAR) as socket,
    ):
        draft, retry = _restart_after_short_draft(server, socket)
        _send_replay_suffix(server, retry)
        connect = realtime.connect
        release = threading.Event()

        async def hold_retry_after_one_frame(*args, **kwargs):
            upstream = await connect(*args, **kwargs)
            send = upstream.send

            async def first_frame(message, *args, **kwargs):
                await send(message, *args, **kwargs)
                if isinstance(message, bytes) and not release.is_set():
                    assert await asyncio.to_thread(release.wait, 5)

            upstream.send = first_frame
            return upstream

        monkeypatch.setattr(realtime, "connect", hold_retry_after_one_frame)
        server.disconnect(retry)
        wait_for(lambda: len(server.tasks) == 3 and server.tasks[2]["bytes"] == FRAME)
        latest = server.tasks[2]
        prefix = {
            "sentence_id": 2, "begin_time": 0, "end_time": 100, "text": "replacement",
            "sentence_end": True,
        }
        observed = []
        receive = realtime._LiveStream._on_result

        def observe(self, task, sentence):
            receive(self, task, sentence)
            observed.append((task.confirmed_until_byte, task.submitted_until))

        monkeypatch.setattr(realtime._LiveStream, "_on_result", observe)
        try:
            server.send(latest, server.result(latest["id"], prefix))
            wait_for(lambda: bool(observed))
            assert observed == [(FRAME, FRAME)]
            first = socket.receive_json()
            assert first["id"] == draft["id"] and first["text"] == "replacement"
        finally:
            release.set()
        wait_for(lambda: latest["bytes"] == 11 * FRAME)
        socket.send_json({"type": "input_audio_buffer.commit"})
        second = socket.receive_json()
        assert second["text"] == "second" and second["id"] != first["id"]
        assert socket.receive_json() == {"type": "transcript.flushed", "until_ms": 1100}


@pytest.mark.parametrize("never_finish", [False, True])
@pytest.mark.parametrize("later_begin", [100, 200])
def test_terminal_replay_keeps_disjoint_finals_and_reports_only_uncovered_audio(
    tmp_path: Path, fake, monkeypatch: pytest.MonkeyPatch, never_finish: bool, later_begin: int
) -> None:
    monkeypatch.setattr(realtime, "TASK_END_TIMEOUT", 0.2)
    server = fake(draft_at=None, finals=False, never_finish=never_finish)
    with (
        make_app(tmp_path, server, "paraformer-realtime-v2") as client,
        client.websocket_connect(V2.format(offset=0), headers=SIDECAR) as socket,
    ):
        draft, retry = _restart_after_short_draft(server, socket)
        _send_replay_suffix(server, retry, later_begin)
        socket.send_json({"type": "input_audio_buffer.commit"})
        first, second = socket.receive_json(), socket.receive_json()
        assert first["id"] == draft["id"] != second["id"]
        assert first["final"] and second["final"]
        assert (first["text"], first["start_ms"], first["end_ms"]) == ("first", 0, 100)
        assert (second["text"], second["start_ms"], second["end_ms"]) == (
            "second", later_begin, 1100
        )
        if later_begin > 100:
            gap = socket.receive_json()
            assert (gap["type"], gap["start_ms"], gap["end_ms"]) == (
                "transcript.gap", 100, later_begin
            )
        assert socket.receive_json() == {"type": "transcript.flushed", "until_ms": 1100}


def test_disjoint_later_replay_final_waits_for_earlier_preserved_interval(
    tmp_path: Path, fake
) -> None:
    server = fake(draft_at=None, finals=False)
    with (
        make_app(tmp_path, server, "qwen-audio-3.1-asr-flash") as client,
        client.websocket_connect(V2.format(offset=0), headers=SIDECAR) as socket,
    ):
        socket.receive_json()
        (task1,) = server.tasks
        socket.send_json({"type": "input_audio_buffer.append", "audio": audio(900)})
        wait_for(lambda: task1["bytes"] == 9 * FRAME)
        server.send(
            task1,
            server.result(
                task1["id"],
                {"sentence_id": 1, "text": "alpha beta", "begin_time": 0, "end_time": 600},
            ),
        )
        draft = socket.receive_json()
        server.disconnect(task1)
        wait_for(lambda: len(server.tasks) == 2 and server.tasks[1]["bytes"] == 9 * FRAME)
        task2 = server.tasks[1]
        # Disjoint later sentence (700..900ms) arrives first — must NOT replace 0..600ms.
        server.send(
            task2,
            server.result(
                task2["id"],
                {
                    "sentence_id": 2,
                    "sentence_end": True,
                    "text": "gamma",
                    "begin_time": 700,
                    "end_time": 900,
                },
            ),
        )
        # Earlier preserved interval (0..600ms) arrives second.
        server.send(
            task2,
            server.result(
                task2["id"],
                {
                    "sentence_id": 1,
                    "sentence_end": True,
                    "text": "alpha beta.",
                    "begin_time": 0,
                    "end_time": 600,
                },
            ),
        )
        first = socket.receive_json()
        second = socket.receive_json()
    assert first["id"] == draft["id"] and first["text"] == "alpha beta."
    assert (first["start_ms"], first["end_ms"]) == (0, 600)
    assert second["id"] != draft["id"] and second["text"] == "gamma"
    assert (second["start_ms"], second["end_ms"]) == (700, 900)


def test_second_reconnect_discards_stale_split_prefix_before_full_final(
    tmp_path: Path, fake
) -> None:
    server = fake(draft_at=None, finals=False)
    with (
        make_app(tmp_path, server, "qwen-audio-3.1-asr-flash") as client,
        client.websocket_connect(V2.format(offset=0), headers=SIDECAR) as socket,
    ):
        socket.receive_json()
        (task1,) = server.tasks
        socket.send_json({"type": "input_audio_buffer.append", "audio": audio(600)})
        wait_for(lambda: task1["bytes"] == 6 * FRAME)
        server.send(
            task1,
            server.result(
                task1["id"],
                {"sentence_id": 1, "text": "alpha beta", "begin_time": 0, "end_time": 600},
            ),
        )
        draft = socket.receive_json()
        server.disconnect(task1)
        wait_for(lambda: len(server.tasks) == 2 and server.tasks[1]["bytes"] == 6 * FRAME)
        task2 = server.tasks[1]
        # Partial split prefix buffered on task2, then task2 drops before covering 600ms.
        server.send(
            task2,
            server.result(
                task2["id"],
                {
                    "sentence_id": 1,
                    "sentence_end": True,
                    "text": "alpha",
                    "begin_time": 0,
                    "end_time": 200,
                },
            ),
        )
        server.disconnect(task2)
        wait_for(lambda: len(server.tasks) == 3 and server.tasks[2]["bytes"] == 6 * FRAME)
        task3 = server.tasks[2]
        server.send(
            task3,
            server.result(
                task3["id"],
                {
                    "sentence_id": 1,
                    "sentence_end": True,
                    "text": "alpha beta.",
                    "begin_time": 0,
                    "end_time": 600,
                },
            ),
        )
        final = socket.receive_json()
        socket.send_json({"type": "input_audio_buffer.commit"})
        flushed = socket.receive_json()
    assert final["id"] == draft["id"] and final["text"] == "alpha beta."
    assert flushed == {"type": "transcript.flushed", "until_ms": 600}


def test_word_timing_advances_confirmation_and_out_of_range_word_is_rejected(
    tmp_path: Path, fake
) -> None:
    server = fake(draft_at=None, finals=False)
    with (
        make_app(tmp_path, server, "qwen-audio-3.1-asr-flash") as client,
        client.websocket_connect(V2.format(offset=0), headers=SIDECAR) as socket,
    ):
        socket.receive_json()
        (task1,) = server.tasks
        socket.send_json({"type": "input_audio_buffer.append", "audio": audio(600)})
        wait_for(lambda: task1["bytes"] == 6 * FRAME)
        server.send(
            task1,
            server.result(
                task1["id"],
                {"sentence_id": 1, "text": "alpha beta", "begin_time": 0, "end_time": 600},
            ),
        )
        draft = socket.receive_json()
        server.disconnect(task1)
        wait_for(lambda: len(server.tasks) == 2 and server.tasks[1]["bytes"] == 6 * FRAME)
        task2 = server.tasks[1]
        # Out-of-range word end (5000ms > 600ms submitted) must NOT fake coverage.
        server.send(
            task2,
            server.result(
                task2["id"],
                {
                    "sentence_id": 1,
                    "sentence_end": True,
                    "text": "wrong",
                    "begin_time": 0,
                    "words": [{"text": "wrong", "begin_time": 0, "end_time": 5_000}],
                },
            ),
        )
        # Valid word-timed final (no sentence end_time) covering 0..600ms settles cleanly.
        server.send(
            task2,
            server.result(
                task2["id"],
                {
                    "sentence_id": 1,
                    "sentence_end": True,
                    "text": "alpha beta",
                    "begin_time": 0,
                    "words": [
                        {"text": "alpha", "begin_time": 0, "end_time": 300},
                        {"text": "beta", "begin_time": 300, "end_time": 600},
                    ],
                },
            ),
        )
        final = socket.receive_json()
    assert final["id"] == draft["id"] and final["text"] == "alpha beta"
    assert (final["start_ms"], final["end_ms"]) == (0, 600)


def test_disjoint_partial_and_suffix_final_do_not_close_preserved_draft(
    tmp_path: Path, fake
) -> None:
    server = fake(draft_at=None, finals=False)
    with (
        make_app(tmp_path, server, "qwen-audio-3.1-asr-flash") as client,
        client.websocket_connect(V2.format(offset=0), headers=SIDECAR) as socket,
    ):
        socket.receive_json()
        (task1,) = server.tasks
        socket.send_json({"type": "input_audio_buffer.append", "audio": audio(900)})
        wait_for(lambda: task1["bytes"] == 9 * FRAME)
        server.send(
            task1,
            server.result(
                task1["id"],
                {"sentence_id": 1, "text": "alpha beta", "begin_time": 0, "end_time": 600},
            ),
        )
        draft = socket.receive_json()
        server.disconnect(task1)
        wait_for(lambda: len(server.tasks) == 2 and server.tasks[1]["bytes"] == 9 * FRAME)
        task2 = server.tasks[1]
        # Disjoint later partial (700..900ms) must NOT clear 0..600ms draft.
        server.send(
            task2,
            server.result(
                task2["id"],
                {"sentence_id": 2, "text": "gamma", "begin_time": 700, "end_time": 900},
            ),
        )
        # Suffix-only final (200..600ms) must NOT alone close 0..600ms draft.
        server.send(
            task2,
            server.result(
                task2["id"],
                {
                    "sentence_id": 1,
                    "sentence_end": True,
                    "text": "beta",
                    "begin_time": 200,
                    "end_time": 600,
                },
            ),
        )
        # Adding the missing prefix (0..200ms) completes coverage in chronological order.
        server.send(
            task2,
            server.result(
                task2["id"],
                {
                    "sentence_id": 3,
                    "sentence_end": True,
                    "text": "alpha",
                    "begin_time": 0,
                    "end_time": 200,
                },
            ),
        )
        first = socket.receive_json()
        second = socket.receive_json()
    assert first["id"] == draft["id"] and first["text"] == "alpha"
    assert (first["start_ms"], first["end_ms"]) == (0, 200)
    assert second["id"] != draft["id"] and second["text"] == "beta"
    assert (second["start_ms"], second["end_ms"]) == (200, 600)


def test_empty_covering_final_flushes_buffered_disjoint_final(tmp_path: Path, fake) -> None:
    server = fake(draft_at=None, finals=False)
    with (
        make_app(tmp_path, server, "qwen-audio-3.1-asr-flash") as client,
        client.websocket_connect(V2.format(offset=0), headers=SIDECAR) as socket,
    ):
        socket.receive_json()
        (task1,) = server.tasks
        socket.send_json({"type": "input_audio_buffer.append", "audio": audio(900)})
        wait_for(lambda: task1["bytes"] == 9 * FRAME)
        server.send(
            task1,
            server.result(
                task1["id"],
                {"sentence_id": 1, "text": "alpha beta", "begin_time": 0, "end_time": 600},
            ),
        )
        draft = socket.receive_json()
        server.disconnect(task1)
        wait_for(lambda: len(server.tasks) == 2 and server.tasks[1]["bytes"] == 9 * FRAME)
        task2 = server.tasks[1]
        server.send(
            task2,
            server.result(
                task2["id"],
                {
                    "sentence_id": 2,
                    "sentence_end": True,
                    "text": "gamma",
                    "begin_time": 700,
                    "end_time": 900,
                },
            ),
        )
        server.send(
            task2,
            server.result(
                task2["id"],
                {
                    "sentence_id": 1,
                    "sentence_end": True,
                    "text": "",
                    "begin_time": 0,
                    "end_time": 600,
                },
            ),
        )
        promoted = socket.receive_json()
        later = socket.receive_json()
    assert promoted["id"] == draft["id"] and promoted["text"] == "alpha beta"
    assert later["id"] != draft["id"] and later["text"] == "gamma"
    assert (later["start_ms"], later["end_ms"]) == (700, 900)


def test_untimed_multi_sentence_replay_retains_both_on_terminal_settlement(
    tmp_path: Path, fake
) -> None:
    server = fake(draft_at=None, finals=False)
    with (
        make_app(tmp_path, server, "qwen-audio-3.1-asr-flash") as client,
        client.websocket_connect(V2.format(offset=0), headers=SIDECAR) as socket,
    ):
        socket.receive_json()
        (task1,) = server.tasks
        socket.send_json({"type": "input_audio_buffer.append", "audio": audio(600)})
        wait_for(lambda: task1["bytes"] == 6 * FRAME)
        server.send(
            task1,
            server.result(task1["id"], {"sentence_id": 1, "text": "stale draft", "begin_time": 0}),
        )
        draft = socket.receive_json()
        server.disconnect(task1)
        wait_for(lambda: len(server.tasks) == 2 and server.tasks[1]["bytes"] == 6 * FRAME)
        task2 = server.tasks[1]
        server.send(
            task2,
            server.result(task2["id"], {"sentence_id": 1, "sentence_end": True, "text": "First."}),
        )
        server.send(
            task2,
            server.result(task2["id"], {"sentence_id": 2, "sentence_end": True, "text": "Second."}),
        )
        socket.send_json({"type": "input_audio_buffer.commit"})
        settled = socket.receive_json()
    assert settled["id"] == draft["id"]
    assert "First." in settled["text"] and "Second." in settled["text"]


def test_reversed_words_rejected_for_coverage(tmp_path: Path, fake) -> None:
    server = fake(draft_at=None, finals=False)
    with (
        make_app(tmp_path, server, "qwen-audio-3.1-asr-flash") as client,
        client.websocket_connect(V2.format(offset=0), headers=SIDECAR) as socket,
    ):
        socket.receive_json()
        (task1,) = server.tasks
        socket.send_json({"type": "input_audio_buffer.append", "audio": audio(800)})
        wait_for(lambda: task1["bytes"] == 8 * FRAME)
        server.send(
            task1,
            server.result(
                task1["id"],
                {"sentence_id": 1, "text": "alpha beta", "begin_time": 0, "end_time": 600},
            ),
        )
        draft = socket.receive_json()
        server.disconnect(task1)
        wait_for(lambda: len(server.tasks) == 2 and server.tasks[1]["bytes"] == 8 * FRAME)
        task2 = server.tasks[1]
        # Reversed word (begin=750, end=600) must NOT fake coverage.
        server.send(
            task2,
            server.result(
                task2["id"],
                {
                    "sentence_id": 1,
                    "sentence_end": True,
                    "text": "wrong",
                    "begin_time": 0,
                    "words": [{"text": "wrong", "begin_time": 750, "end_time": 600}],
                },
            ),
        )
        server.send(
            task2,
            server.result(
                task2["id"],
                {
                    "sentence_id": 1,
                    "sentence_end": True,
                    "text": "alpha beta.",
                    "begin_time": 0,
                    "end_time": 600,
                },
            ),
        )
        final = socket.receive_json()
    assert final["id"] == draft["id"] and final["text"] == "alpha beta."


def test_cross_attempt_dedup_suppresses_already_published_suffix(tmp_path: Path, fake) -> None:
    server = fake(draft_at=None, finals=False)
    with (
        make_app(tmp_path, server, "qwen-audio-3.1-asr-flash") as client,
        client.websocket_connect(V2.format(offset=0), headers=SIDECAR) as socket,
    ):
        socket.receive_json()
        (task1,) = server.tasks
        socket.send_json({"type": "input_audio_buffer.append", "audio": audio(900)})
        wait_for(lambda: task1["bytes"] == 9 * FRAME)
        server.send(
            task1,
            server.result(
                task1["id"],
                {"sentence_id": 1, "text": "alpha beta", "begin_time": 0, "end_time": 600},
            ),
        )
        draft = socket.receive_json()
        server.disconnect(task1)
        wait_for(lambda: len(server.tasks) == 2 and server.tasks[1]["bytes"] == 9 * FRAME)
        task2 = server.tasks[1]
        # Buffer 700..900ms "gamma", then flush both via empty covering final on 0..600ms.
        server.send(
            task2,
            server.result(
                task2["id"],
                {
                    "sentence_id": 2,
                    "sentence_end": True,
                    "text": "gamma",
                    "begin_time": 700,
                    "end_time": 900,
                },
            ),
        )
        server.send(
            task2,
            server.result(
                task2["id"],
                {
                    "sentence_id": 1,
                    "sentence_end": True,
                    "text": "",
                    "begin_time": 0,
                    "end_time": 600,
                },
            ),
        )
        promoted = socket.receive_json()
        gamma = socket.receive_json()
        assert promoted["id"] == draft["id"] and gamma["text"] == "gamma"
        # Second reconnect replays 600..900ms: duplicate "gamma" suppressed, gap "delta" emitted.
        server.disconnect(task2)
        wait_for(lambda: len(server.tasks) == 3)
        task3 = server.tasks[2]
        origin = 600
        server.send(
            task3,
            server.result(
                task3["id"],
                {
                    "sentence_id": 2,
                    "sentence_end": True,
                    "text": "gamma",
                    "begin_time": 700 - origin,
                    "end_time": 900 - origin,
                },
            ),
        )
        server.send(
            task3,
            server.result(
                task3["id"],
                {
                    "sentence_id": 1,
                    "sentence_end": True,
                    "text": "delta",
                    "begin_time": 600 - origin,
                    "end_time": 700 - origin,
                },
            ),
        )
        delta = socket.receive_json()
    assert delta["text"] == "delta" and (delta["start_ms"], delta["end_ms"]) == (600, 700)
