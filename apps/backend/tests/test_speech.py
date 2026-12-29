import base64
import json
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from gunther import realtime, speech_registry
from gunther.config import Settings
from gunther.main import create_app

SIDECAR_TOKEN = "sidecar-token-for-tests"
SIDECAR = {"X-Gunther-Token": SIDECAR_TOKEN}
KEY = "sk-test-key-1234"
QWEN_JOB = {"model": "qwen/qwen-audio-3.1-asr-flash", "stream": False}


def settings_for(tmp_path: Path, **overrides: object) -> Settings:
    return Settings(
        database_url=f"sqlite+pysqlite:///{tmp_path / 'gunther.sqlite'}",
        assets_dir=tmp_path / "assets",
        recordings_dir=tmp_path / "recordings",
        deepseek_api_key=None,
        auth_token=SIDECAR_TOKEN,
        service_settings_file=tmp_path / "service-settings.json",
        **overrides,
    )


def overview(client: TestClient) -> dict:
    response = client.get("/api/settings/speech", headers=SIDECAR)
    assert response.status_code == 200
    return response.json()


def roles(client: TestClient) -> dict[str, dict]:
    return {role["id"]: role for role in overview(client)["roles"]}


def test_older_settings_become_providers_with_recording_live_and_ask_whole(tmp_path: Path) -> None:
    settings = settings_for(
        tmp_path,
        stt_provider="compatible",
        stt_base_url="https://asr.example/v1",
        stt_model="whisper-large",
        stt_language="en",
    )
    with TestClient(create_app(settings)) as client:
        found = overview(client)
        assert found["fromEnvironment"] is True
        assert {provider["kind"] for provider in found["providers"]} == {"sensevoice", "compatible"}
        by_id = roles(client)
        assert by_id["recording"]["model"] == "compatible/whisper-large"
        assert by_id["recording"]["stream"] is True
        assert by_id["dictation"]["model"] == "compatible/whisper-large"
        assert by_id["dictation"]["stream"] is False
        assert by_id["dictation"]["language"] == "en"


def test_each_job_picks_its_own_model_and_live_setting(tmp_path: Path) -> None:
    with TestClient(create_app(settings_for(tmp_path))) as client:
        added = client.post(
            "/api/settings/speech/providers",
            headers=SIDECAR,
            json={"kind": "qwen", "apiKey": KEY, "models": ["qwen-audio-3.1-asr-flash"]},
        )
        assert added.status_code == 201
        qwen = next(item for item in added.json()["providers"] if item["kind"] == "qwen")
        assert [model["id"] for model in qwen["models"]] == ["qwen-audio-3.1-asr-flash"]
        assert KEY not in added.text and qwen["keyHint"] == "1234"

        saved = client.put(
            "/api/settings/speech/roles",
            headers=SIDECAR,
            json={"roles": {"dictation": {**QWEN_JOB, "language": "zh"}}},
        )
        assert saved.status_code == 200
        by_id = roles(client)
        assert by_id["dictation"]["model"] == "qwen/qwen-audio-3.1-asr-flash"
        assert by_id["dictation"]["language"] == "zh"
        # The recording job did not move.
        assert by_id["recording"]["model"] != "qwen/qwen-audio-3.1-asr-flash"

        refused = client.put(
            "/api/settings/speech/roles",
            headers=SIDECAR,
            json={"roles": {"recording": {"model": "nobody/model", "stream": True}}},
        )
        assert refused.status_code == 422
        assert (
            client.put(
                "/api/settings/speech/roles",
                headers=SIDECAR,
                json={
                    "roles": {"recording": {"model": None, "stream": True, "language": "english!"}}
                },
            ).status_code
            == 422
        )

    saved_file = json.loads((tmp_path / "service-settings.json").read_text())
    assert saved_file["speechRoles"]["dictation"]["language"] == "zh"
    with TestClient(create_app(settings_for(tmp_path))) as client:
        assert roles(client)["dictation"]["model"] == "qwen/qwen-audio-3.1-asr-flash"


def test_removing_a_provider_moves_its_jobs_to_another_model(tmp_path: Path) -> None:
    with TestClient(create_app(settings_for(tmp_path))) as client:
        client.post(
            "/api/settings/speech/providers",
            headers=SIDECAR,
            json={"kind": "openai", "apiKey": KEY},
        )
        client.put(
            "/api/settings/speech/roles",
            headers=SIDECAR,
            json={"roles": {"dictation": {"model": "openai/whisper-1", "stream": False}}},
        )
        removed = client.delete("/api/settings/speech/providers/openai", headers=SIDECAR)
        assert removed.status_code == 200
        assert roles(client)["dictation"]["model"] == "sensevoice/sensevoice-small"


def test_a_provider_without_its_key_is_not_used(tmp_path: Path) -> None:
    with TestClient(create_app(settings_for(tmp_path))) as client:
        client.post("/api/settings/speech/providers", headers=SIDECAR, json={"kind": "openai"})
        client.put(
            "/api/settings/speech/roles",
            headers=SIDECAR,
            json={"roles": {"dictation": {"model": "openai/whisper-1", "stream": False}}},
        )
        assert roles(client)["dictation"]["problem"] == "OpenAI needs an API key."
        with client.websocket_connect(
            "/api/recordings/live?purpose=dictation", headers=SIDECAR
        ) as socket:
            event = socket.receive_json()
        assert event["code"] == "not_configured" and "OpenAI needs an API key" in event["message"]


def test_a_qwen_key_saved_for_models_offers_qwen_transcription(tmp_path: Path) -> None:
    intl = "https://dashscope-intl.aliyuncs.com/compatible-mode/v1"
    with TestClient(create_app(settings_for(tmp_path))) as client:
        client.post(
            "/api/settings/providers",
            headers=SIDECAR,
            json={"kind": "qwen", "apiKey": KEY, "baseUrl": intl, "models": ["qwen3-max"]},
        )
        qwen = next(item for item in overview(client)["providers"] if item["kind"] == "qwen")
        # The key belongs to one region, so transcription follows its address.
        assert qwen["baseUrl"] == intl
        assert qwen["keyShared"] is True and qwen["keySet"] is False
        assert qwen["status"]["state"] == "configured"
        # Offered, not chosen: audio goes to the cloud only once a job picks it.
        assert roles(client)["dictation"]["model"] == "sensevoice/sensevoice-small"

        client.put(
            "/api/settings/speech/roles", headers=SIDECAR, json={"roles": {"dictation": QWEN_JOB}}
        )
        assert roles(client)["dictation"]["problem"] is None
        choice, _ = speech_registry.resolve(client.app.state.speech_registry, "dictation")
        assert choice is not None and choice.api_key == KEY and choice.base_url == intl


def test_a_qwen_transcription_provider_without_a_key_uses_the_models_key(tmp_path: Path) -> None:
    with TestClient(create_app(settings_for(tmp_path))) as client:
        client.post(
            "/api/settings/speech/providers",
            headers=SIDECAR,
            json={"kind": "qwen", "models": ["qwen-audio-3.1-asr-flash"]},
        )
        client.put(
            "/api/settings/speech/roles", headers=SIDECAR, json={"roles": {"dictation": QWEN_JOB}}
        )
        assert roles(client)["dictation"]["problem"] == "Qwen needs an API key."

        client.post(
            "/api/settings/providers",
            headers=SIDECAR,
            json={"kind": "qwen", "apiKey": KEY, "models": ["qwen3-max"]},
        )
        assert roles(client)["dictation"]["problem"] is None
        choice, _ = speech_registry.resolve(client.app.state.speech_registry, "dictation")
        assert choice is not None and choice.api_key == KEY


def test_ask_dictation_sends_the_whole_take_at_the_end(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    posted: list[httpx.Request] = []
    real_client = httpx.AsyncClient

    def handler(request: httpx.Request) -> httpx.Response:
        posted.append(request)
        return httpx.Response(200, json={"text": " hello there "})

    monkeypatch.setattr(
        realtime.httpx,
        "AsyncClient",
        lambda **kwargs: real_client(transport=httpx.MockTransport(handler), **kwargs),
    )
    settings = settings_for(
        tmp_path,
        stt_provider="compatible",
        stt_base_url="https://asr.example/v1",
        sensevoice_segment_seconds=1,
    )
    # Four seconds at 24 kHz: a live job would have sent segments by now.
    audio = base64.b64encode(bytes(24_000 * 2 * 4)).decode()
    with TestClient(create_app(settings)) as client:
        with client.websocket_connect(
            "/api/recordings/live?purpose=dictation", headers=SIDECAR
        ) as socket:
            assert socket.receive_json()["stream"] is False
            socket.send_json({"type": "input_audio_buffer.append", "audio": audio})
            assert posted == []
            socket.send_json({"type": "input_audio_buffer.commit"})
            event = socket.receive_json()
        assert event["type"] == "transcript.piece" and event["text"] == "hello there"
        assert len(posted) == 1
        assert str(posted[0].url) == "https://asr.example/v1/audio/transcriptions"


def test_testing_a_qwen_connection_checks_the_key_and_the_chosen_model(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from gunther import speech_api
    from gunther.service_settings import CheckResult

    async def listed(url, key, name, *, key_optional=False):
        # The supplier's list is of chat models, with a recogniser or two among them.
        return CheckResult(True, "Connected, and the key works."), [
            "qwen-plus",
            "qwen-audio-3.1-asr-flash",
            "qwen-audio-3.1-asr-flash-2027-01-01",
            "qwen-audio-3.1-asr-flash-filetrans",
            "qwen-audio-3.1-asr-flash-realtime",
            "qwen3-tts-flash",
        ]

    asked = []

    async def tried(client, base_url, api_key, model):
        asked.append((model, api_key))
        return None

    monkeypatch.setattr(speech_api, "list_models", listed)

    async def live(base_url, api_key, model):
        return None

    monkeypatch.setattr(speech_api, "try_qwen_model", tried)
    monkeypatch.setattr(speech_api, "try_qwen_live", live)
    with TestClient(create_app(settings_for(tmp_path))) as client:
        added = client.post(
            "/api/settings/speech/providers", headers=SIDECAR, json={"kind": "qwen"}
        ).json()
        qwen = next(item for item in added["providers"] if item["kind"] == "qwen")
        # A new Qwen provider starts with the Qwen-Audio recogniser.
        assert [model["id"] for model in qwen["models"]] == ["qwen-audio-3.1-asr-flash"]
        tested = client.post(
            f"/api/settings/speech/providers/{qwen['id']}/test",
            headers=SIDECAR,
            json={"apiKey": KEY},
        ).json()
    assert tested["ok"] is True
    # Qwen's list leaves out its recognisers, so each chosen model is asked directly.
    assert asked == [("qwen-audio-3.1-asr-flash", KEY)]
    assert "available" not in tested and tested["warning"] is None


def test_testing_qwen_names_a_model_it_cannot_use(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from gunther import speech_api

    def answer(request: httpx.Request) -> httpx.Response:
        model = json.loads(request.content)["model"]
        if model == "qwen-audio-3.1-asr-flash":
            return httpx.Response(400, json={"message": "ASR_RESPONSE_HAVE_NO_WORDS"})
        if model == "qwen3-asr-flash":
            return httpx.Response(400, json={"message": "Input should be a valid string"})
        return httpx.Response(404, json={"message": "Model not exist."})

    real_client = httpx.AsyncClient
    monkeypatch.setattr(
        speech_api.httpx,
        "AsyncClient",
        lambda **kwargs: real_client(transport=httpx.MockTransport(answer), **kwargs),
    )
    from gunther.service_settings import CheckResult

    async def listed(url, key, name, *, key_optional=False):
        return CheckResult(True, "Connected, and the key works."), ["qwen-plus"]

    async def live(base_url, api_key, model):
        return None

    monkeypatch.setattr(speech_api, "list_models", listed)
    monkeypatch.setattr(speech_api, "try_qwen_live", live)
    models = [
        "qwen-audio-3.1-asr-flash",
        "qwen3-asr-flash",
        "qwen-audio-9-asr",
    ]
    with TestClient(create_app(settings_for(tmp_path))) as client:
        client.post(
            "/api/settings/speech/providers", headers=SIDECAR, json={"kind": "qwen", "apiKey": KEY}
        )
        warning = client.post(
            "/api/settings/speech/providers/qwen/test", headers=SIDECAR, json={"models": models}
        ).json()["warning"]
    assert "qwen-audio-3.1-asr-flash:" not in warning
    assert "WebSocket" not in warning
    assert "qwen3-asr-flash takes an older kind of request" in warning
    assert "qwen-audio-9-asr: Qwen has no model with this id." in warning


@pytest.mark.parametrize("chosen", [["provided-asr-model"], ["unavailable-asr-model"], []])
def test_connection_uses_unsaved_models_and_does_not_replace_saved_settings(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, chosen: list[str]
) -> None:
    from gunther import speech_api
    from gunther.service_settings import CheckResult

    observed = []

    async def listed(url, key, name, *, key_optional=False):
        observed.append((url, key))
        return CheckResult(True, "Connected."), ["provided-asr-model"]

    async def tried(client, base_url, api_key, model):
        return (
            None if model == "provided-asr-model" else f"{model}: Qwen has no model with this id."
        )

    async def live(base_url, api_key, model):
        return None

    monkeypatch.setattr(speech_api, "list_models", listed)
    monkeypatch.setattr(speech_api, "try_qwen_model", tried)
    monkeypatch.setattr(speech_api, "try_qwen_live", live)
    with TestClient(create_app(settings_for(tmp_path))) as client:
        client.post(
            "/api/settings/speech/providers",
            headers=SIDECAR,
            json={"kind": "qwen", "apiKey": KEY, "models": ["saved-asr-model"]},
        )
        response = client.post(
            "/api/settings/speech/providers/qwen/test", headers=SIDECAR, json={"models": chosen}
        )
        assert response.status_code == 200
        result = response.json()
        assert result["warning"] == (
            "unavailable-asr-model: Qwen has no model with this id."
            if chosen == ["unavailable-asr-model"]
            else None
        )
        current = next(p for p in result["overview"]["providers"] if p["id"] == "qwen")
        assert [m["id"] for m in current["models"]] == ["saved-asr-model"]
        assert current["status"]["check"] is None
        assert observed[0][1] == KEY
        # Saving the tested configuration can use its check, changing models invalidates it.
        saved = client.put(
            "/api/settings/speech/providers/qwen", headers=SIDECAR, json={"models": chosen}
        ).json()
        current = next(p for p in saved["providers"] if p["id"] == "qwen")
        assert current["status"]["check"]["warning"] == result["warning"]
        changed = client.put(
            "/api/settings/speech/providers/qwen",
            headers=SIDECAR,
            json={"models": ["different-asr-model"]},
        ).json()
        assert next(p for p in changed["providers"] if p["id"] == "qwen")["status"]["check"] is None


def test_connection_honors_explicit_key_removal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from gunther import speech_api
    from gunther.service_settings import CheckResult

    keys = []

    async def listed(url, key, name, *, key_optional=False):
        keys.append(key)
        return CheckResult(False, "Add an API key first."), []

    monkeypatch.setattr(speech_api, "list_models", listed)
    with TestClient(create_app(settings_for(tmp_path))) as client:
        client.post(
            "/api/settings/speech/providers", headers=SIDECAR, json={"kind": "qwen", "apiKey": KEY}
        )
        result = client.post(
            "/api/settings/speech/providers/qwen/test", headers=SIDECAR, json={"apiKey": ""}
        ).json()
    assert not result["ok"] and keys == [None]


def test_clean_vocabulary_normalizes_dedupes_and_enforces_limits() -> None:
    assert speech_registry.clean_vocabulary(None) == []
    assert speech_registry.clean_vocabulary("  Gunther, Qwen，e\u0301; é；\n\n  ") == [
        "Gunther",
        "Qwen",
        "é",
    ]
    assert speech_registry.clean_vocabulary(["  A ", "B", "A", ""]) == ["A", "B"]

    sixty = [f"term-{i}" for i in range(speech_registry.MAX_VOCABULARY_TERMS)]
    assert len(speech_registry.clean_vocabulary([*sixty, "term-0"])) == 60

    with pytest.raises(speech_registry.SpeechError):
        speech_registry.clean_vocabulary([*sixty, "overflow"])
    with pytest.raises(speech_registry.SpeechError):
        speech_registry.clean_vocabulary(["x" * (speech_registry.MAX_TERM_CHARS + 1)])
    with pytest.raises(speech_registry.SpeechError):
        speech_registry.clean_vocabulary({"bad": "type"})
    with pytest.raises(speech_registry.SpeechError):
        speech_registry.clean_vocabulary(["ok", 123])


def test_vocabulary_persists_preserves_clears_and_check_again_defaults_off(tmp_path: Path) -> None:
    with TestClient(create_app(settings_for(tmp_path))) as client:
        initial = overview(client)
        assert initial["vocabulary"] == []
        assert roles(client)["recording"]["checkAgain"] is False
        assert speech_registry.check_again(client.app.state.speech_registry) is False
        assert len(client.app.state.service_settings.speech()) == 2

        saved = client.put(
            "/api/settings/speech/roles",
            headers=SIDECAR,
            json={"vocabulary": ["  Gunther ", "Qwen", "Gunther"]},
        )
        assert saved.status_code == 200
        assert saved.json()["vocabulary"] == ["Gunther", "Qwen"]

        # Saving roles without vocabulary preserves it; check_again=True is honored.
        updated = client.put(
            "/api/settings/speech/roles",
            headers=SIDECAR,
            json={
                "roles": {
                    "recording": {
                        "model": "sensevoice/sensevoice-small",
                        "stream": True,
                        "check_again": True,
                    }
                }
            },
        )
        assert updated.status_code == 200
        assert updated.json()["vocabulary"] == ["Gunther", "Qwen"]
        assert roles(client)["recording"]["checkAgain"] is True
        assert speech_registry.check_again(client.app.state.speech_registry) is True

        # Reject invalid vocabulary cleanly with 422.
        too_long = client.put(
            "/api/settings/speech/roles",
            headers=SIDECAR,
            json={"vocabulary": ["x" * (speech_registry.MAX_TERM_CHARS + 1)]},
        )
        assert too_long.status_code == 422

    # Persists across app restart via main.py wiring saved_vocabulary.
    with TestClient(create_app(settings_for(tmp_path))) as client:
        assert overview(client)["vocabulary"] == ["Gunther", "Qwen"]
        assert client.app.state.speech_registry.vocabulary == ("Gunther", "Qwen")
        assert roles(client)["recording"]["checkAgain"] is True

        # Explicit empty list clears vocabulary without clearing check_again.
        cleared = client.put(
            "/api/settings/speech/roles",
            headers=SIDECAR,
            json={"vocabulary": []},
        )
        assert cleared.status_code == 200
        assert cleared.json()["vocabulary"] == []
        assert roles(client)["recording"]["checkAgain"] is True

    saved_file = json.loads((tmp_path / "service-settings.json").read_text())
    assert saved_file["speechVocabulary"] == []


def test_vocabulary_only_save_does_not_persist_env_providers(tmp_path: Path) -> None:
    env_v1 = settings_for(
        tmp_path,
        stt_provider="compatible",
        stt_base_url="https://asr.example/v1",
        stt_api_key="env-key-v1",
        stt_model="whisper-1",
    )
    with TestClient(create_app(env_v1)) as client:
        assert overview(client)["fromEnvironment"] is True
        saved = client.put(
            "/api/settings/speech/roles",
            headers=SIDECAR,
            json={"vocabulary": ["Gunther", "Qwen"]},
        )
        assert saved.status_code == 200
        assert saved.json()["fromEnvironment"] is True
        assert saved.json()["vocabulary"] == ["Gunther", "Qwen"]

    saved_file = json.loads((tmp_path / "service-settings.json").read_text())
    assert saved_file["speechProviders"] is None
    assert saved_file["speechRoles"] is None
    assert saved_file["speechVocabulary"] == ["Gunther", "Qwen"]

    # Rotating the env API key still takes effect on restart.
    env_v2 = settings_for(
        tmp_path,
        stt_provider="compatible",
        stt_base_url="https://asr.example/v1",
        stt_api_key="env-key-v2",
        stt_model="whisper-1",
    )
    with TestClient(create_app(env_v2)) as client:
        choice, _ = speech_registry.resolve(client.app.state.speech_registry, "recording")
        assert choice is not None and choice.api_key == "env-key-v2"
        assert client.app.state.speech_registry.vocabulary == ("Gunther", "Qwen")
        assert overview(client)["fromEnvironment"] is True


def test_combined_roles_and_vocabulary_save_cannot_resurrect_deleted_provider(
    tmp_path: Path,
) -> None:
    with TestClient(create_app(settings_for(tmp_path))) as client:
        client.post(
            "/api/settings/speech/providers",
            headers=SIDECAR,
            json={"kind": "openai", "apiKey": KEY},
        )
        store = client.app.state.service_settings
        stale_registry = client.app.state.speech_registry
        assert any(p["id"] == "openai" for p in stale_registry.providers)

        # Simulate a concurrent provider deletion completing before save_speech_roles locks.
        remaining = [p for p in stale_registry.providers if p["id"] != "openai"]
        store.save_speech(providers=remaining)

        # Combined save referencing the deleted provider fails with SpeechError instead of
        # resurrecting it.
        with pytest.raises(speech_registry.SpeechError, match="not set up"):
            store.save_speech_roles(
                {"dictation": {"model": "openai/whisper-1", "stream": False, "language": ""}},
                fallback_providers=[dict(p) for p in stale_registry.providers],
                fallback_roles=stale_registry.roles,
                vocabulary=["Gunther"],
            )
        assert all(p["id"] != "openai" for p in store.speech()[0])

        # Combined save targeting a surviving provider keeps the live provider list (no openai).
        store.save_speech_roles(
            {
                "dictation": {
                    "model": "sensevoice/sensevoice-small",
                    "stream": True,
                    "language": "",
                }
            },
            fallback_providers=[dict(p) for p in stale_registry.providers],
            fallback_roles=stale_registry.roles,
            vocabulary=["Gunther", "Qwen"],
        )
        assert all(p["id"] != "openai" for p in store.speech()[0])
        assert store.speech_vocabulary() == ["Gunther", "Qwen"]
