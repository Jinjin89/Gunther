"""Live transcription through any OpenAI-style /audio/transcriptions server."""

import asyncio
import base64
import json
import threading
import wave
from contextlib import ExitStack
from dataclasses import replace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from io import BytesIO
from pathlib import Path
from urllib.parse import urlsplit

import httpx
import pytest
from fastapi.testclient import TestClient

from gunther import transcription
from gunther.config import Settings
from gunther.main import create_app
from gunther.qwen_stream import BYTES_PER_MS, LIVE_RATE, run_task_message
from gunther.speech_registry import PRESETS, Choice
from gunther.transcription import ListenError, sensevoice_health

SIDECAR_TOKEN = "sidecar-token-with-at-least-256-bits-000000000000000000000000"
HEADERS = {"X-Gunther-Token": SIDECAR_TOKEN, "Origin": "http://localhost:5173"}
LIVE = "/api/recordings/live?sample_rate=16000"


def settings_for(tmp_path: Path, **settings) -> Settings:
    tmp_path.mkdir(parents=True, exist_ok=True)
    return Settings(
        database_url=f"sqlite+pysqlite:///{tmp_path / 'gunther.sqlite'}",
        assets_dir=tmp_path / "assets",
        recordings_dir=tmp_path / "recordings",
        service_settings_file=tmp_path / "service-settings.json",
        processing_worker_enabled=False,
        auth_token=SIDECAR_TOKEN,
        **settings,
    )


def append_and_commit(socket) -> None:
    silence = base64.b64encode(bytes(32 * 200)).decode()
    socket.send_json({"type": "input_audio_buffer.append", "audio": silence})
    socket.send_json({"type": "input_audio_buffer.commit"})


class Pool(httpx.MockTransport):
    closes = 0

    async def aclose(self) -> None:
        self.closes += 1


def test_audio_is_sent_to_the_configured_server_in_segments(tmp_path: Path, monkeypatch) -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={"text": "hello there"})

    monkeypatch.setattr("gunther.main.AsrHttpTransport", lambda: httpx.MockTransport(handler))
    settings = settings_for(
        tmp_path,
        stt_provider="compatible",
        stt_base_url="https://asr.example/v1/",
        stt_api_key="key-123",
        stt_model="whisper-large",
        stt_language="en",
    )
    with TestClient(create_app(settings)) as client:
        assert (
            client.get("/api/health", headers={"X-Gunther-Token": SIDECAR_TOKEN}).json()[
                "transcriptionProvider"
            ]
            == "compatible"
        )
        with client.websocket_connect(LIVE, headers=HEADERS) as socket:
            ready = socket.receive_json()
            assert ready["type"] == "service.ready" and ready["provider"] == "compatible"
            assert ready["model"] == "whisper-large"
            append_and_commit(socket)
            event = socket.receive_json()
    assert event["type"] == "transcript.piece" and event["text"] == "hello there"
    request = seen[0]
    assert str(request.url) == "https://asr.example/v1/audio/transcriptions"
    assert request.headers["authorization"] == "Bearer key-123"
    body = request.read()
    assert b"whisper-large" in body and b'name="language"' in body


def test_overlapping_takes_isolate_reset_cookies_and_authorization(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: list[tuple[str, str | None, str | None, float]] = []
    sessions = iter(("one", "two"))

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        cookie = request.headers.get("cookie")
        key = request.headers.get("authorization")
        seen.append((path, cookie, key, request.extensions["timeout"]["read"]))
        if path == "/health":
            return httpx.Response(
                200,
                json={"ok": True, "diarize": True},
                headers={"Set-Cookie": "health=probe; Path=/"},
            )
        if path == "/reset":
            return httpx.Response(200, headers={"Set-Cookie": f"take={next(sessions)}; Path=/"})
        return httpx.Response(200, json={"text": "piece"})

    pool = Pool(handler)
    monkeypatch.setattr("gunther.main.AsrHttpTransport", lambda: pool)
    base = "http://asr.example"
    settings = settings_for(tmp_path, stt_provider="sensevoice", sensevoice_url=base)
    with TestClient(create_app(settings)) as client:
        provider = {
            "kind": "compatible",
            "baseUrl": f"{base}/v1",
            "apiKey": "dictation-key",
            "models": ["whisper-1"],
        }
        assert client.post(
            "/api/settings/speech/providers", headers=HEADERS, json=provider
        ).is_success
        roles = {
            "recording": {"model": "sensevoice/sensevoice-small", "stream": True},
            "dictation": {"model": "compatible/whisper-1", "stream": False},
        }
        saved = client.put("/api/settings/speech/roles", headers=HEADERS, json={"roles": roles})
        assert saved.is_success
        with ExitStack() as sockets:

            def open_recording():
                socket = sockets.enter_context(client.websocket_connect(LIVE, headers=HEADERS))
                ready = socket.receive_json()
                assert ready["type"] == "service.ready" and ready["diarize"] is True
                return socket

            first, second = open_recording(), open_recording()
            dictation = sockets.enter_context(
                client.websocket_connect(f"{LIVE}&purpose=dictation", headers=HEADERS)
            )
            assert dictation.receive_json()["provider"] == "compatible"
            first.send_json({"type": "input_audio_buffer.commit"})
            assert first.receive_json() == {"type": "transcript.flushed", "until_ms": 0}
            # Realtime bounds the optional reset separately from the audio uploads.
            assert seen == [("/health", None, None, 1.2), ("/reset", None, None, 0.8)] * 2
            for take in (second, dictation, first):
                append_and_commit(take)
                assert take.receive_json()["text"] == "piece"
                assert take.receive_json() == {"type": "transcript.flushed", "until_ms": 200}
        assert pool.closes == 0
    assert pool.closes == 1
    assert seen[-3:] == [
        ("/v1/audio/transcriptions", "take=two", None, 30.0),
        ("/v1/audio/transcriptions", None, "Bearer dictation-key", 30.0),
        ("/v1/audio/transcriptions", "take=one", None, 30.0),
    ]


def test_each_app_closes_only_its_own_pool(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    first = Pool(lambda _: httpx.Response(200))
    second = Pool(lambda _: httpx.Response(200))
    pools = iter((first, second))
    monkeypatch.setattr("gunther.main.AsrHttpTransport", lambda: next(pools))
    first_app = create_app(settings_for(tmp_path / "first"))
    second_app = create_app(settings_for(tmp_path / "second"))
    with TestClient(first_app):
        assert first_app.state.asr_http_transport is first
        with TestClient(second_app):
            assert second_app.state.asr_http_transport is second
            assert first.closes == second.closes == 0
        assert first.closes == 0 and second.closes == 1
    assert first.closes == second.closes == 1


def test_health_preserves_both_timeouts_and_does_not_close_a_borrowed_transport() -> None:
    read_timeouts = []

    def handler(request: httpx.Request) -> httpx.Response:
        read_timeouts.append(request.extensions["timeout"]["read"])
        if len(read_timeouts) == 1:
            raise httpx.ReadTimeout("slow health", request=request)
        return httpx.Response(200, json={"ok": True})

    pool = Pool(handler)

    async def check() -> None:
        assert await sensevoice_health("http://asr.example/v1", transport=pool) is None
        assert await sensevoice_health("http://asr.example", timeout=4.0, transport=pool) == {
            "ok": True
        }

    asyncio.run(check())
    assert read_timeouts == [1.2, 4.0] and pool.closes == 0


def test_an_upload_timeout_reports_the_segment_failure_and_keeps_the_stream_ordered(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    uploads = []

    def handler(request: httpx.Request) -> httpx.Response:
        uploads.append(request)
        assert request.extensions["timeout"]["read"] == 30.0
        if len(uploads) == 1:
            raise httpx.ReadTimeout("slow upload", request=request)
        return httpx.Response(200, json={"text": "next piece"})

    monkeypatch.setattr("gunther.main.AsrHttpTransport", lambda: Pool(handler))
    settings = settings_for(
        tmp_path, stt_provider="compatible", stt_base_url="https://asr.example/v1"
    )
    with (
        TestClient(create_app(settings)) as client,
        client.websocket_connect(LIVE, headers=HEADERS) as socket,
    ):
        assert socket.receive_json()["type"] == "service.ready"
        append_and_commit(socket)
        error = socket.receive_json()
        assert error["type"] == "service.error" and error["code"] == "segment_failed"
        assert socket.receive_json() == {"type": "transcript.flushed", "until_ms": 200}
        append_and_commit(socket)
        piece = socket.receive_json()
        assert piece["text"] == "next piece" and piece["start_ms"] == 200
        assert socket.receive_json() == {"type": "transcript.flushed", "until_ms": 400}
    assert len(uploads) == 2


@pytest.mark.parametrize("through_proxy", [False, True], ids=["direct", "env-proxy"])
def test_http_pool_reuses_the_connection_across_health_reset_and_takes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, through_proxy: bool
) -> None:
    connections = set()
    requests: list[tuple[str, bool]] = []

    class Provider(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def answer(self) -> None:
            connections.add(self.connection)
            target = urlsplit(self.path)
            requests.append((target.path, bool(target.netloc)))
            self.rfile.read(int(self.headers.get("Content-Length", 0)))
            body = json.dumps({"ok": True, "text": "piece"}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        do_GET = do_POST = answer

    with ThreadingHTTPServer(("127.0.0.1", 0), Provider) as server:
        server_url = f"http://127.0.0.1:{server.server_port}"
        # Point configured proxy traffic at the fake too, so a routing regression stays local.
        monkeypatch.setenv("HTTP_PROXY", server_url)
        monkeypatch.delenv("http_proxy", raising=False)
        monkeypatch.setenv("NO_PROXY", "127.0.0.1")
        monkeypatch.delenv("no_proxy", raising=False)
        base = "http://asr.example" if through_proxy else server_url
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            settings = settings_for(tmp_path, stt_provider="sensevoice", sensevoice_url=base)
            with TestClient(create_app(settings)) as client:
                for _ in range(2):
                    with client.websocket_connect(LIVE, headers=HEADERS) as socket:
                        assert socket.receive_json()["type"] == "service.ready"
                        append_and_commit(socket)
                        assert socket.receive_json()["text"] == "piece"
                        assert socket.receive_json()["until_ms"] == 200
        finally:
            server.shutdown()
            thread.join()
    assert (
        requests
        == [(path, through_proxy) for path in ("/health", "/reset", "/v1/audio/transcriptions")] * 2
    )
    assert len(connections) == 1


def test_live_socket_parameters_follow_the_recogniser_protocol() -> None:
    context = [{"role": "user", "content": []}]

    def payload(model, language=""):
        return json.loads(run_task_message("task", model, context, language=language))["payload"]

    para = payload("paraformer-realtime-v2")
    assert para["input"] == {}
    assert para["parameters"] == {
        "format": "pcm", "sample_rate": 16_000, "language_hints": ["zh", "en"]
    }
    assert payload("paraformer-realtime", "fr")["parameters"]["language_hints"] == ["fr"]
    for name in ("fun-asr-realtime", "fun-asr-realtime-2026-05-15"):
        fun = payload(name)
        assert fun["input"] == {}
        assert "language_hints" not in fun["parameters"]
        assert payload(name, "de")["parameters"]["language_hints"] == ["de"]
    for version in ("3.1", "4"):
        qwen = payload(f"qwen-audio-{version}-asr-streaming", "en")
        assert qwen["input"] == {"context": context}
        assert qwen["parameters"]["max_sentence_silence"] == 500
        assert "language_hints" not in qwen["parameters"]
        assert ("multi_threshold_mode_enabled" in qwen["parameters"]) == (version == "3.1")
    assert payload("other-streaming")["input"] == {}


def _choice(kind: str, **changes) -> Choice:
    preset = PRESETS[kind]
    model = preset.models[0]
    return replace(
        Choice(kind, preset.name, preset.base_url, "api-key", model, model, False, "en"),
        **changes,
    )


def _read_upload(request: httpx.Request) -> bytes:
    body = request.read()
    with wave.open(BytesIO(body[body.index(b"RIFF"):])) as wav:
        assert (wav.getframerate(), wav.getnchannels(), wav.getsampwidth()) == (LIVE_RATE, 1, 2)
        return wav.readframes(wav.getnframes())


def test_deepseek_sends_only_a_wav_for_transcription_and_connection_checks() -> None:
    samples: list[bytes] = []

    def answer(request: httpx.Request) -> httpx.Response:
        assert request.method == "POST"
        assert str(request.url) == "https://api.deepseek.com/v1/tools/asr"
        assert request.headers["Authorization"] == "Bearer api-key"
        assert request.headers["Content-Type"].startswith("multipart/form-data;")
        assert request.content.count(b"Content-Disposition: form-data;") == 1
        assert b'name="file"' in request.content
        samples.append(_read_upload(request))
        return httpx.Response(200, json={"text": ""})

    async def run() -> None:
        choice = _choice("deepseek", base_url="https://api.deepseek.com/v1/")
        async with httpx.AsyncClient(transport=httpx.MockTransport(answer)) as client:
            probe = await transcription.try_deepseek_asr(client, choice.base_url, choice.api_key)
            assert probe is None
            heard = await transcription.transcribe_upload(
                client, choice, bytes(115_000 * BYTES_PER_MS), prompt="term", context=["word"]
            )
            assert heard.text == ""

    asyncio.run(run())
    assert samples == [bytes(500 * BYTES_PER_MS), bytes(115_000 * BYTES_PER_MS)]


@pytest.mark.parametrize(
    ("status", "reason"),
    [(401, "API key"), (403, "API key"), (402, "balance"), (429, "429"), (503, "503"),
     (200, "unexpected")],
)
def test_deepseek_probe_reports_safe_actionable_failures(status: int, reason: str) -> None:
    def reject(request):
        return httpx.Response(status, json={"text": None, "error": "secret-from-proxy"})

    async def run() -> str | None:
        async with httpx.AsyncClient(transport=httpx.MockTransport(reject)) as client:
            return await transcription.try_deepseek_asr(client, "https://api.deepseek.com", "key")

    problem = asyncio.run(run())
    assert problem and reason in problem and "secret-from-proxy" not in problem


def test_glm_sends_structured_hotwords_and_only_user_context_in_the_prompt() -> None:
    requests = []
    terms = ["异步", "LLVM", "comma, term"]

    def answer(request: httpx.Request) -> httpx.Response:
        assert str(request.url) == "https://open.bigmodel.cn/api/paas/v4/audio/transcriptions"
        assert b'name="language"' not in request.content
        assert b'name="model"' in request.content and b"glm-asr-2512" in request.content
        assert b"PRIOR_MACHINE_TEXT" not in request.content
        fields = {}
        boundary = request.headers["Content-Type"].split("boundary=")[1].encode()
        for item in request.content.split(b"--" + boundary):
            header, _, value = item.partition(b"\r\n\r\n")
            if b'name="' in header and b"filename=" not in header:
                name = header.split(b'name="')[1].split(b'"')[0].decode()
                fields[name] = value.removesuffix(b"\r\n").decode("utf-8")
        requests.append(fields)
        return httpx.Response(200, json={"text": " hello "})

    async def run() -> None:
        async with httpx.AsyncClient(transport=httpx.MockTransport(answer)) as client:
            heard = await transcription.transcribe_segment(
                client, _choice("glm"), bytes(1_000), vocabulary=terms,
                title="Lecture", recent="PRIOR_MACHINE_TEXT",
            )
            assert heard == "hello"
            await transcription.transcribe_segment(
                client, _choice("glm"), bytes(1_000), vocabulary=terms
            )
            await transcription.transcribe_upload(
                client, _choice("glm"), bytes(1_000), prompt="PRIOR_MACHINE_TEXT", context=[],
                vocabulary=[str(i) for i in range(105)], title="X" * 1000,
            )

    asyncio.run(run())
    assert json.loads(requests[0]["hotwords"]) == terms
    assert "异步" in requests[0]["hotwords"] and requests[0]["prompt"] == "Lecture"
    assert json.loads(requests[1]["hotwords"]) == terms and "prompt" not in requests[1]
    assert len(json.loads(requests[2]["hotwords"])) == 100
    assert requests[2]["prompt"] == "X" * transcription.RELISTEN_PROMPT_CHARS


def test_glm_relisten_passes_the_original_vocabulary_and_title(monkeypatch) -> None:
    posted = []
    real = httpx.AsyncClient

    def answer(request: httpx.Request) -> httpx.Response:
        posted.append(request.content)
        return httpx.Response(200, json={"text": "ok"})

    monkeypatch.setattr(
        httpx, "AsyncClient", lambda **kw: real(transport=httpx.MockTransport(answer), **kw)
    )
    asyncio.run(transcription.relisten_audio(
        _choice("glm"), bytes(32_000), audio_start_ms=0, start_ms=0, end_ms=1000,
        terms=["中文", "FastAPI"], title="Recording name", before="BEFORE", after="AFTER",
    ))
    [body] = posted
    assert b'name="hotwords"' in body and '["中文", "FastAPI"]'.encode() in body
    assert b"Recording name" in body and b"BEFORE" not in body and b"AFTER" not in body


@pytest.mark.parametrize(
    "sentences",
    [
        [{"text": "one"}, None],
        [False, {"text": "two"}],
        [{"text": "one"}, {"text": None}],
        [],
        {"text": 5},
        None,
        "bad",
    ],
)
@pytest.mark.parametrize("key", ["sentence", "sentences"])
def test_qwen_does_not_return_partial_text_from_an_invalid_sentence_array(
    key: str, sentences: object
) -> None:
    for reply in ({key: sentences}, {"output": {key: sentences}}):
        with pytest.raises(ListenError, match="unexpected response"):
            transcription._parse_qwen_text(reply)
    assert transcription._parse_qwen_text({"text": "", key: sentences}) == ""
    assert transcription._parse_qwen_text({"text": "All.", key: sentences}) == "All."


@pytest.mark.parametrize("how", ["environment", "bad_port", "entry"])
def test_relisten_sanitizes_client_setup_errors(monkeypatch: pytest.MonkeyPatch, how: str) -> None:
    proxy = "badproxy://demo:secret@proxy.internal:8080"
    if how != "entry":
        if how == "bad_port":
            proxy = "http://demo:secret@dummy.invalid:badport"
        monkeypatch.delenv("all_proxy", raising=False)
        monkeypatch.setenv("ALL_PROXY", proxy)
    else:
        class BrokenEntry:
            async def __aenter__(self):
                raise ImportError(proxy)

            async def __aexit__(self, *args):
                pass

        monkeypatch.setattr(httpx, "AsyncClient", lambda **kwargs: BrokenEntry())
    with pytest.raises(ListenError, match="proxy") as failure:
        asyncio.run(transcription.relisten_audio(
            _choice("glm"), bytes(32_000), audio_start_ms=0, start_ms=0, end_ms=1000, terms=[]
        ))
    for private in ("secret", "proxy.internal", "dummy.invalid", "badport"):
        assert private not in str(failure.value)
    assert failure.value.__cause__ is None


def test_shared_speech_transport_hides_invalid_proxy_port(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("all_proxy", raising=False)
    monkeypatch.setenv("ALL_PROXY", "http://dummy.invalid:badport")

    async def check() -> None:
        async with (
            transcription.AsrHttpTransport() as pool,
            transcription.asr_http_client(1, pool) as client,
        ):
            await client.get("https://speech.example/health")

    with pytest.raises(ListenError) as failure:
        asyncio.run(check())
    assert str(failure.value) == transcription.ASR_CONNECTION_PROBLEM
    assert failure.value.__suppress_context__


def test_invalid_url_during_probe_or_upload_is_safe(monkeypatch: pytest.MonkeyPatch) -> None:
    def invalid(request: httpx.Request) -> httpx.Response:
        raise httpx.InvalidURL("http://dummy.invalid:badport")

    real_client = httpx.AsyncClient
    monkeypatch.setattr(
        httpx, "AsyncClient",
        lambda **kwargs: real_client(transport=httpx.MockTransport(invalid), **kwargs),
    )

    async def check() -> None:
        async with httpx.AsyncClient() as client:
            problem = await transcription.try_deepseek_asr(client, "https://asr.example", "key")
            assert problem and "badport" not in problem and "dummy.invalid" not in problem
        with pytest.raises(ListenError) as failure:
            await transcription.relisten_audio(
                _choice("glm"), bytes(32_000), audio_start_ms=0, start_ms=0, end_ms=1000, terms=[]
            )
        assert "badport" not in str(failure.value) and "dummy.invalid" not in str(failure.value)
        assert failure.value.__suppress_context__

    asyncio.run(check())


def test_upload_checks_time_and_wav_bytes_before_io() -> None:
    deepseek = _choice("deepseek")
    larger_clip = replace(deepseek, capabilities=replace(deepseek.caps, max_clip_ms=300_000))
    assert larger_clip.caps is larger_clip.capabilities

    async def run() -> None:
        async with httpx.AsyncClient(transport=httpx.MockTransport(pytest.fail)) as client:
            for choice, length, reason in [
                (deepseek, 115_000 * BYTES_PER_MS + 2, "115 seconds"),
                (larger_clip, 8 * 1024 * 1024, "bytes"),
                (_choice("qwen"), 1_000, "live streaming"),
            ]:
                with pytest.raises(ListenError, match=reason):
                    await transcription.transcribe_upload(
                        client, choice, bytes(length), prompt="", context=[]
                    )

    asyncio.run(run())


@pytest.mark.parametrize("key", ["sentence", "sentences"])
def test_qwen_audio_four_top_level_text_and_timestamps(key: str) -> None:
    words = [{"text": "Hello.", "begin_time": 0, "end_time": 500}]
    sentence = {"text": "Hello.", "words": words}
    payload = {key: sentence if key == "sentence" else [sentence, {"text": "Again."}]}
    assert transcription._parse_qwen_text(payload) == (
        "Hello." if key == "sentence" else "Hello. Again."
    )
    payload["text"] = "Canonical."
    for response in (payload, {"output": payload}):
        assert transcription._parse_qwen_text(response) == "Canonical."
        assert transcription._qwen_words(response) == words
    payload[key] = [sentence, None]
    assert transcription._parse_qwen_text(payload) == "Canonical."
    assert transcription._qwen_words(payload) == []
    assert transcription._parse_qwen_text({"text": ""}) == ""


@pytest.mark.parametrize(("kind", "limit"), [("deepseek", 115_000), ("glm", 28_000)])
def test_long_relisten_sends_each_sample_once_and_joins_in_order(
    kind: str, limit: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    sent = []
    client_type = httpx.AsyncClient

    def answer(request: httpx.Request) -> httpx.Response:
        sent.append(_read_upload(request))
        return httpx.Response(200, json={"text": f"Clip {len(sent)}."})

    monkeypatch.setattr(transcription.vad, "new_detector", lambda: None)
    monkeypatch.setattr(
        transcription.httpx,
        "AsyncClient",
        lambda **kw: client_type(transport=httpx.MockTransport(answer), **kw),
    )
    first = b"\x01\x00" * (limit * BYTES_PER_MS // 2)
    tail = b"\x02\x00" * (BYTES_PER_MS // 2)
    pad = bytes(300 * BYTES_PER_MS)
    heard = asyncio.run(
        transcription.relisten_audio(
            _choice(kind), pad + first + tail + pad, audio_start_ms=0,
            start_ms=300, end_ms=300 + limit + 1, terms=[],
        )
    )
    assert sent == [first, tail]
    assert heard == {"text": "Clip 1. Clip 2.", "sentences": []}


def test_live_only_relisten_is_rejected_before_http() -> None:
    with pytest.raises(ListenError, match="live streaming"):
        asyncio.run(
            transcription.relisten_audio(
                _choice("qwen", model="fun-asr-realtime"), bytes(32_000),
                audio_start_ms=0, start_ms=0, end_ms=1_000, terms=[],
            )
        )


def test_build_asr_hints_packs_whole_terms_and_bounds_lengths() -> None:
    from gunther.qwen_stream import CONTEXT_TURN_CHARS
    from gunther.transcription import RELISTEN_PROMPT_CHARS, build_asr_hints

    assert build_asr_hints() == ("", [])
    prompt, turns = build_asr_hints(["  Git ", "Qwen", "e\u0301", "é"], title="Lecture 1")
    assert prompt == "Git, Qwen, é\nLecture 1"
    assert turns == ["Git, Qwen, é", "Lecture 1"]

    long_terms = [f"t{i:02d}_" + ("a" * 70) for i in range(40)]
    big_prompt, big_turns = build_asr_hints(long_terms, title="My Session")
    assert len(big_prompt) <= RELISTEN_PROMPT_CHARS
    assert len(big_turns) <= 5
    assert big_turns[-1] == "My Session"
    for turn in big_turns:
        assert len(turn) <= CONTEXT_TURN_CHARS
    for piece in big_prompt.split(", "):
        if "\n" not in piece:
            assert piece in long_terms


def test_transcribe_upload_rejects_malformed_json_and_allows_empty_string() -> None:
    from gunther.transcription import ListenError, transcribe_upload

    answers = iter([{"text": None}, {}, {"text": ""}])

    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=next(answers))

    choice = Choice(
        kind="compatible",
        provider="Other",
        base_url="https://asr.example/v1",
        api_key="k",
        model="whisper-1",
        label="whisper-1",
        stream=False,
        language="",
    )

    async def run() -> str:
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            with pytest.raises(ListenError, match="unexpected response"):
                await transcribe_upload(
                    client, choice, b"\x00\x00" * 160, prompt="", context=[]
                )
            with pytest.raises(ListenError, match="unexpected response"):
                await transcribe_upload(
                    client, choice, b"\x00\x00" * 160, prompt="", context=[]
                )
            empty = await transcribe_upload(
                client, choice, b"\x00\x00" * 160, prompt="", context=[]
            )
            return empty.text

    assert asyncio.run(run()) == ""


def test_vocabulary_reaches_qwen_and_openai_not_sensevoice_and_ignores_recent() -> None:
    from gunther.transcription import transcribe_segment

    captured: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(request)
        if "multimodal-generation" in str(request.url):
            return httpx.Response(200, json={"output": {"text": "ok"}})
        return httpx.Response(200, json={"text": "ok"})

    qwen = Choice(
        "qwen", "Qwen", "https://dashscope.example", "k", "qwen-audio-3.1-asr-flash", "q", True, "",
    )
    openai_c = Choice(
        "openai", "OpenAI", "https://api.openai.com/v1", "k", "whisper-1", "w", False, "",
    )
    sensevoice = Choice(
        "sensevoice", "SenseVoice", "http://127.0.0.1:8765", None, "sensevoice-small", "s", True,
        "",
    )

    async def run() -> None:
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            for choice in (qwen, openai_c, sensevoice):
                await transcribe_segment(
                    client,
                    choice,
                    b"\x00\x00" * 160,
                    title="Compiler Lecture",
                    vocabulary=["git", "LLVM"],
                    recent="STALE_RAW_PRIOR_TRANSCRIPT",
                )

    asyncio.run(run())
    qwen_body = captured[0].read().decode("utf-8")
    openai_body = captured[1].read().decode("utf-8", errors="replace")
    sensevoice_body = captured[2].read().decode("utf-8", errors="replace")

    assert "git, LLVM" in qwen_body and "Compiler Lecture" in qwen_body
    assert "git, LLVM" in openai_body and "Compiler Lecture" in openai_body
    assert "LLVM" not in sensevoice_body and "Compiler Lecture" not in sensevoice_body
    for body in (qwen_body, openai_body, sensevoice_body):
        assert "STALE_RAW_PRIOR_TRANSCRIPT" not in body


def test_relisten_audio_ignores_before_after_and_keeps_canonical_text_when_incomplete(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen_bodies: list[dict] = []
    replies = iter([
        # Missing begin_time on middle word must not drop "missing".
        {
            "output": {
                "text": "Hello missing world.",
                "sentence": {
                    "words": [
                        {"text": "Hello", "begin_time": 0, "end_time": 200},
                        {"text": " missing", "begin_time": None, "end_time": None},
                        {"text": " world", "begin_time": 400, "end_time": 600, "punctuation": "."},
                    ]
                },
            }
        },
        # Complete word timings trim padding-only sentences normally.
        {
            "output": {
                "text": "Pad. Kept here. After.",
                "sentence": {
                    "words": [
                        {"text": "Pad", "begin_time": 0, "end_time": 200, "punctuation": "."},
                        {"text": "Kept", "begin_time": 300, "end_time": 500},
                        {"text": " here", "begin_time": 500, "end_time": 800, "punctuation": "."},
                        {"text": "After", "begin_time": 1400, "end_time": 1600, "punctuation": "."},
                    ]
                },
            }
        },
    ])

    def handler(request: httpx.Request) -> httpx.Response:
        seen_bodies.append(json.loads(request.read()))
        return httpx.Response(200, json=next(replies))

    real_client = httpx.AsyncClient
    monkeypatch.setattr(
        transcription.httpx,
        "AsyncClient",
        lambda **kwargs: real_client(transport=httpx.MockTransport(handler), **kwargs),
    )
    qwen = Choice(
        "qwen", "Qwen", "https://dashscope.example", "k", "qwen-audio-3.1-asr-flash", "q", True, "",
    )

    async def run() -> tuple[dict, dict]:
        first = await transcription.relisten_audio(
            qwen,
            b"\x00\x00" * 160,
            audio_start_ms=10_000,
            start_ms=10_300,
            end_ms=11_200,
            terms=["Gunther", "LLVM"],
            before="RAW_BEFORE_TRANSCRIPT",
            after="RAW_AFTER_TRANSCRIPT",
        )
        second = await transcription.relisten_audio(
            qwen,
            b"\x00\x00" * 160,
            audio_start_ms=10_000,
            start_ms=10_300,
            end_ms=11_200,
            terms=["Gunther"],
            before="RAW_BEFORE_TRANSCRIPT",
            after="RAW_AFTER_TRANSCRIPT",
        )
        return first, second

    first, second = asyncio.run(run())
    assert first == {"text": "Hello missing world.", "sentences": []}
    assert second == {
        "text": "Kept here.",
        "sentences": [{"start_ms": 10_300, "end_ms": 10_800, "text": "Kept here."}],
    }
    for body in seen_bodies:
        dumped = json.dumps(body)
        assert "Gunther" in dumped
        assert "RAW_BEFORE_TRANSCRIPT" not in dumped
        assert "RAW_AFTER_TRANSCRIPT" not in dumped


def test_relisten_audio_retries_unpadded_slice_when_padded_word_timings_incomplete(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import io
    import struct
    import wave

    sent_pcm: list[bytes] = []
    replies = iter([
        # Padded reply drops a word time -> triggers one retry on exact unpadded slice.
        {
            "output": {
                "text": "Pad. Kept missing. After.",
                "sentence": {
                    "words": [
                        {"text": "Pad", "begin_time": 0, "end_time": 200, "punctuation": "."},
                        {"text": "Kept", "begin_time": None, "end_time": None},
                        {"text": "After", "begin_time": 1400, "end_time": 1600, "punctuation": "."},
                    ]
                },
            }
        },
        {"output": {"text": "Kept missing."}},
    ])

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.read())
        data_uri = body["input"]["messages"][-1]["content"][0]["input_audio"]["data"]
        wav_bytes = base64.b64decode(data_uri.split(",", 1)[1])
        with wave.open(io.BytesIO(wav_bytes)) as wav:
            sent_pcm.append(wav.readframes(wav.getnframes()))
        return httpx.Response(200, json=next(replies))

    real_client = httpx.AsyncClient
    monkeypatch.setattr(
        transcription.httpx,
        "AsyncClient",
        lambda **kwargs: real_client(transport=httpx.MockTransport(handler), **kwargs),
    )
    pad_start = struct.pack("<h", 1) * (16 * 300)
    middle = struct.pack("<h", 2) * (16 * 1_000)
    pad_end = struct.pack("<h", 3) * (16 * 300)
    qwen = Choice(
        "qwen", "Qwen", "https://dashscope.example", "k", "qwen-audio-3.1-asr-flash", "q", True, "",
    )
    result = asyncio.run(
        transcription.relisten_audio(
            qwen,
            pad_start + middle + pad_end,
            audio_start_ms=10_000,
            start_ms=10_300,
            end_ms=11_300,
            terms=["Gunther"],
        )
    )
    assert result == {"text": "Kept missing.", "sentences": []}
    assert len(sent_pcm) == 2
    assert sent_pcm[1] == middle


def test_relisten_audio_text_only_makes_one_unpadded_request(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import io
    import struct
    import wave

    sent_pcm: list[bytes] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = request.read()
        # Extract uploaded WAV bytes from multipart payload.
        start = body.index(b"RIFF")
        wav_bytes = body[start:].split(b"\r\n--", 1)[0]
        with wave.open(io.BytesIO(wav_bytes)) as wav:
            sent_pcm.append(wav.readframes(wav.getnframes()))
        return httpx.Response(200, json={"text": "Clean unpadded."})

    real_client = httpx.AsyncClient
    monkeypatch.setattr(
        transcription.httpx,
        "AsyncClient",
        lambda **kwargs: real_client(transport=httpx.MockTransport(handler), **kwargs),
    )
    pad_start = struct.pack("<h", 1) * (16 * 300)
    middle = struct.pack("<h", 2) * (16 * 1_000)
    pad_end = struct.pack("<h", 3) * (16 * 300)
    compatible = Choice(
        "compatible", "Other", "https://asr.example/v1", "k", "whisper-1", "w", False, "",
    )
    sensevoice = Choice(
        "sensevoice", "SenseVoice", "http://127.0.0.1:8765", None, "sensevoice-small", "s", True,
        "",
    )
    for choice in (compatible, sensevoice):
        sent_pcm.clear()
        result = asyncio.run(
            transcription.relisten_audio(
                choice,
                pad_start + middle + pad_end,
                audio_start_ms=10_000,
                start_ms=10_300,
                end_ms=11_300,
                terms=["Gunther"],
            )
        )
        assert result == {"text": "Clean unpadded.", "sentences": []}
        assert len(sent_pcm) == 1
        assert sent_pcm[0] == middle


def test_transcribe_upload_validates_qwen_response_shape() -> None:
    from gunther.transcription import ListenError, transcribe_upload

    qwen = Choice(
        "qwen", "Qwen", "https://dashscope.example", "k", "qwen-audio-3.1-asr-flash", "q", True, "",
    )
    valid_empties = [
        {"output": {"text": ""}},
        {"output": {"text": "", "sentences": [None]}},
        {"output": {"sentence": {"text": ""}}},
        {"output": {"choices": [{"message": {"content": ""}}]}},
    ]
    malformed = [
        {"output": {"text": None}},
        {"output": {"sentences": [{"text": "partial"}, None]}},
        {"output": {}},
        {"output": None},
        {},
    ]

    for payload in valid_empties:
        def ok_handler(_req: httpx.Request, body: dict = payload) -> httpx.Response:
            return httpx.Response(200, json=body)

        async def call_ok(h=ok_handler) -> str:
            async with httpx.AsyncClient(transport=httpx.MockTransport(h)) as client:
                return (
                    await transcribe_upload(
                        client, qwen, b"\x00\x00" * 160, prompt="", context=[]
                    )
                ).text

        assert asyncio.run(call_ok()) == ""

    for payload in malformed:
        def bad_handler(_req: httpx.Request, body: dict = payload) -> httpx.Response:
            return httpx.Response(200, json=body)

        async def call_bad(h=bad_handler) -> None:
            async with httpx.AsyncClient(transport=httpx.MockTransport(h)) as client:
                with pytest.raises(ListenError, match="unexpected response"):
                    await transcribe_upload(
                        client, qwen, b"\x00\x00" * 160, prompt="", context=[]
                    )

        asyncio.run(call_bad())


def test_relisten_audio_spacing_mismatch_triggers_unpadded_retry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import io
    import struct
    import wave

    sent_pcm: list[bytes] = []
    replies = iter([
        # Canonical text has a space ("ice cream"), but word parts join to "icecream".
        {
            "output": {
                "text": "ice cream",
                "sentence": {
                    "words": [
                        {"text": "ice", "begin_time": 300, "end_time": 500},
                        {"text": "cream", "begin_time": 500, "end_time": 700},
                    ]
                },
            }
        },
        {"output": {"text": "ice cream"}},
    ])

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.read())
        data_uri = body["input"]["messages"][-1]["content"][0]["input_audio"]["data"]
        wav_bytes = base64.b64decode(data_uri.split(",", 1)[1])
        with wave.open(io.BytesIO(wav_bytes)) as wav:
            sent_pcm.append(wav.readframes(wav.getnframes()))
        return httpx.Response(200, json=next(replies))

    real_client = httpx.AsyncClient
    monkeypatch.setattr(
        transcription.httpx,
        "AsyncClient",
        lambda **kwargs: real_client(transport=httpx.MockTransport(handler), **kwargs),
    )
    pad_start = struct.pack("<h", 1) * (16 * 300)
    middle = struct.pack("<h", 2) * (16 * 1_000)
    pad_end = struct.pack("<h", 3) * (16 * 300)
    qwen = Choice(
        "qwen", "Qwen", "https://dashscope.example", "k", "qwen-audio-3.1-asr-flash", "q", True, "",
    )
    result = asyncio.run(
        transcription.relisten_audio(
            qwen,
            pad_start + middle + pad_end,
            audio_start_ms=10_000,
            start_ms=10_300,
            end_ms=11_300,
            terms=["Gunther"],
        )
    )
    assert result == {"text": "ice cream", "sentences": []}
    assert len(sent_pcm) == 2
    assert sent_pcm[1] == middle
