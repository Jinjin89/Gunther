import asyncio
import base64
import json
from collections.abc import Iterator
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path
from threading import Event

import httpx
import pytest
from fastapi.testclient import TestClient

from gunther import model_registry, realtime, speech_api, speech_registry
from gunther.config import Settings
from gunther.main import _shared_speech_keys, create_app
from gunther.service_settings import CheckResult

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


def test_invalid_transcription_address_or_nested_model_is_refused(tmp_path: Path) -> None:
    with TestClient(create_app(settings_for(tmp_path))) as client:
        for fields in (
            {"baseUrl": "https://["},
            {"baseUrl": "https://host:99999"},
            {"models": [{"id": [KEY]}]},
        ):
            response = client.post(
                "/api/settings/speech/providers", headers=SIDECAR, json={"kind": "qwen", **fields},
            )
            assert response.status_code == 422
            assert KEY not in response.text
        assert overview(client)["fromEnvironment"] is True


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


@contextmanager
def paused_rename(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, provider_id: str,
) -> Iterator[Future[httpx.Response]]:
    """Pause just this request after it has read the registry, before it takes the lock."""

    store = client.app.state.service_settings
    commit = store.mutate_speech_providers
    arrived, resume = Event(), Event()

    def pause(*args, **kwargs):
        arrived.set()
        assert resume.wait(30), "The intervening settings change did not finish"
        commit(*args, **kwargs)

    with ThreadPoolExecutor(max_workers=1) as worker:
        try:
            with monkeypatch.context() as hook:
                hook.setattr(store, "mutate_speech_providers", pause)
                rename = worker.submit(
                    client.put, f"/api/settings/speech/providers/{provider_id}",
                    headers=SIDECAR, json={"name": "Renamed"},
                )
                assert arrived.wait(30), "The rename did not reach the settings store"
            yield rename
        finally:
            resume.set()


def test_provider_rename_keeps_a_role_save_that_won_the_store_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    with TestClient(create_app(settings_for(tmp_path))) as client:
        path = "/api/settings/speech"
        client.post(
            f"{path}/providers", headers=SIDECAR, json={"kind": "deepseek", "apiKey": KEY}
        ).raise_for_status()
        cloud = "deepseek/deepseek-asr"
        client.put(
            f"{path}/roles", headers=SIDECAR,
            json={"roles": {"recording": {"model": cloud, "stream": True}}},
        ).raise_for_status()
        store = client.app.state.service_settings
        local = {
            "model": "sensevoice/sensevoice-small",
            "stream": False,
            "language": "fr",
            "check_again": True,
            "disabled": False,
        }

        with paused_rename(client, monkeypatch, "deepseek") as rename:
            client.put(
                f"{path}/roles", headers=SIDECAR, json={"roles": {"recording": local}}
            ).raise_for_status()
        renamed = rename.result().raise_for_status().json()
        assert next(p for p in renamed["providers"] if p["id"] == "deepseek")["name"] == "Renamed"
        assert roles(client)["recording"]["model"] == local["model"]
        assert store.speech()[1]["recording"] == local

    saved = json.loads((tmp_path / "service-settings.json").read_text())
    assert saved["speechRoles"]["recording"] == local


def test_rename_after_another_provider_is_deleted_keeps_the_deletion(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    with TestClient(create_app(settings_for(tmp_path))) as client:
        path = "/api/settings/speech/providers"
        client.post(
            path, headers=SIDECAR, json={"kind": "deepseek", "apiKey": KEY}
        ).raise_for_status()
        with paused_rename(client, monkeypatch, "deepseek") as rename:
            client.delete(f"{path}/sensevoice", headers=SIDECAR).raise_for_status()

        result = rename.result().raise_for_status().json()
        assert [(p["id"], p["name"]) for p in result["providers"]] == [("deepseek", "Renamed")]
        assert all(job["model"] is None for job in result["roles"])

    saved = json.loads((tmp_path / "service-settings.json").read_text())
    assert [p["id"] for p in saved["speechProviders"]] == ["deepseek"]


def test_rename_preserves_a_concurrent_provider_addition_and_its_recording_job(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    with TestClient(create_app(settings_for(tmp_path))) as client:
        path = "/api/settings/speech"
        with paused_rename(client, monkeypatch, "sensevoice") as rename:
            added = client.post(
                f"{path}/providers", headers=SIDECAR, json={"kind": "glm", "apiKey": KEY}
            ).raise_for_status().json()
            glm = next(p for p in added["providers"] if p["kind"] == "glm")
            ref = glm["models"][0]["ref"]
            client.put(
                f"{path}/roles", headers=SIDECAR,
                json={"roles": {"recording": {"model": ref, "stream": False}}},
            ).raise_for_status()

        result = rename.result().raise_for_status().json()
        providers = {p["id"]: p for p in result["providers"]}
        assert providers["sensevoice"]["name"] == "Renamed"
        assert providers[glm["id"]]["models"] == glm["models"]
        assert roles(client)["recording"]["model"] == ref
        assert roles(client)["dictation"]["model"] == "sensevoice/sensevoice-small"

    saved = json.loads((tmp_path / "service-settings.json").read_text())
    assert glm["id"] in {p["id"] for p in saved["speechProviders"]}
    assert saved["speechRoles"]["recording"]["model"] == ref


def test_rename_of_a_concurrently_removed_last_provider_returns_404(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    with TestClient(create_app(settings_for(tmp_path))) as client:
        with paused_rename(client, monkeypatch, "sensevoice") as rename:
            client.delete(
                "/api/settings/speech/providers/sensevoice", headers=SIDECAR
            ).raise_for_status()
        assert rename.result().status_code == 404
        assert overview(client)["providers"] == []
        assert all(job["model"] is None for job in roles(client).values())


@pytest.mark.parametrize("reverse", [False, True])
def test_orphaned_recording_job_never_resolves_to_an_unnamed_connection(
    tmp_path: Path, reverse: bool,
) -> None:
    ref = "qwen/paraformer-realtime-v2"
    kind, model = ref.split("/", 1)
    addresses = ["https://one.example", "https://two.example"]
    providers = [
        {"kind": kind, "baseUrl": url, "apiKey": KEY, "models": [model]}
        for url in addresses
    ]
    job = {"model": ref, "stream": True, "language": "zh", "check_again": True}
    (tmp_path / "service-settings.json").write_text(json.dumps({
        "speechProviders": providers[::-1] if reverse else providers,
        "speechRoles": {"recording": job},
    }))
    with TestClient(create_app(settings_for(tmp_path), background_tasks=False)) as client:
        registry = client.app.state.speech_registry
        assert speech_registry.resolve(registry, "recording")[0] is None
        assert registry.roles["recording"] == {**job, "model": None, "disabled": False}
        refs = {p["baseUrl"]: p["models"][0]["ref"] for p in overview(client)["providers"]}
        assert set(refs) == set(addresses)
        assert len(set(refs.values())) == 2 and ref not in refs.values()
        for address in addresses:
            client.put(
                "/api/settings/speech/roles", headers=SIDECAR,
                json={"roles": {"recording": {**job, "model": refs[address]}}},
            ).raise_for_status()
            chosen, problem = speech_registry.resolve(client.app.state.speech_registry, "recording")
            assert problem is None and chosen is not None and chosen.base_url == address


def test_recreated_provider_with_a_shared_key_requires_a_new_recording_selection(
    tmp_path: Path,
) -> None:
    endpoint = speech_registry.PRESETS["qwen"].base_url
    ref = "qwen/paraformer-realtime-v2"
    choice = {
        "model": ref, "stream": True, "language": "zh", "check_again": True, "disabled": False,
    }
    path = tmp_path / "service-settings.json"
    path.write_text(json.dumps({
        "providers": [{
            "kind": "qwen", "id": "shared", "baseUrl": endpoint, "apiKey": KEY,
        }],
        "speechProviders": [
            {"kind": "qwen", "id": "qwen", "baseUrl": "https://[", "models": [ref.split("/")[1]]},
            {"kind": "compatible", "id": "working", "models": ["transcriber"]},
        ],
        "speechRoles": {
            "recording": choice,
            "dictation": {"model": None, "disabled": True},
        },
    }))

    def assert_unassigned(client: TestClient) -> None:
        jobs = roles(client)
        recording = jobs["recording"]
        assert recording["model"] is None and recording["disabled"] is False
        assert recording["stream"] and recording["language"] == "zh" and recording["checkAgain"]
        assert jobs["dictation"]["disabled"] is True
        assert speech_registry.resolve(client.app.state.speech_registry, "recording")[0] is None

    with TestClient(create_app(settings_for(tmp_path), background_tasks=False)) as client:
        assert [item["id"] for item in overview(client)["providers"]] == ["working"]
        assert_unassigned(client)
        response = client.post(
            "/api/settings/speech/providers", headers=SIDECAR, json={"kind": "qwen"},
        )
        response.raise_for_status()
        added = next(p for p in response.json()["providers"] if p["id"] == "qwen")
        assert added["keyShared"] and added["baseUrl"] == endpoint
        assert ref in {model["ref"] for model in added["models"]}
        assert_unassigned(client)
        assert json.loads(path.read_text())["speechRoles"]["recording"] == {**choice, "model": None}

    with TestClient(create_app(settings_for(tmp_path), background_tasks=False)) as client:
        assert_unassigned(client)
        client.put(
            "/api/settings/speech/roles", headers=SIDECAR, json={"roles": {"recording": choice}},
        ).raise_for_status()
        selected, problem = speech_registry.resolve(client.app.state.speech_registry, "recording")
        assert problem is None and selected is not None and selected.base_url == endpoint


def test_saved_recording_job_can_still_use_environment_providers(tmp_path: Path) -> None:
    settings = settings_for(
        tmp_path, stt_provider="compatible", stt_base_url="https://asr.example/v1",
        stt_model="environment-model",
    )
    job = {"model": "compatible/environment-model", "stream": False, "language": "fr"}
    (tmp_path / "service-settings.json").write_text(json.dumps({"speechRoles": {"recording": job}}))
    with TestClient(create_app(settings, background_tasks=False)) as client:
        assert overview(client)["fromEnvironment"]
        restored = roles(client)["recording"]
        assert restored["model"] == job["model"]
        assert restored["language"] == "fr" and not restored["stream"]


def test_removing_a_provider_unassigns_its_jobs_and_keeps_the_others(tmp_path: Path) -> None:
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
        jobs = roles(client)
        assert jobs["dictation"]["model"] is None
        assert jobs["recording"]["model"] == "sensevoice/sensevoice-small"


def test_local_model_removal_needs_an_explicit_choice_even_with_a_shared_cloud_key(
    tmp_path: Path,
) -> None:
    settings = settings_for(tmp_path)
    with TestClient(create_app(settings)) as client:
        client.post(
            "/api/settings/providers",
            headers=SIDECAR,
            json={"kind": "deepseek", "apiKey": KEY, "models": ["deepseek-flash"]},
        ).raise_for_status()
        shared = next(p for p in overview(client)["providers"] if p["kind"] == "deepseek")
        assert shared["keyShared"]
        assert {item["model"] for item in roles(client).values()} == {
            "sensevoice/sensevoice-small"
        }
        client.put(
            "/api/settings/speech/providers/sensevoice", headers=SIDECAR, json={"models": []}
        ).raise_for_status()
        assert all(item["model"] is None for item in roles(client).values())
        client.put(
            "/api/settings/speech/providers/deepseek", headers=SIDECAR, json={"name": "Cloud"}
        ).raise_for_status()
        client.post(
            "/api/settings/speech/providers", headers=SIDECAR, json={"kind": "glm", "apiKey": KEY}
        ).raise_for_status()
        assert all(item["model"] is None for item in roles(client).values())

    with TestClient(create_app(settings)) as client:
        assert all(item["model"] is None for item in roles(client).values())
        for role in ("recording", "dictation"):
            choice, reason = speech_registry.resolve(client.app.state.speech_registry, role)
            assert choice is None and reason == "Choose a model."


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
        assert {model["id"] for model in qwen["models"]} >= set(
            speech_registry.PRESETS["qwen"].models
        )
        assert qwen["keyShared"] is True and qwen["keySet"] is False
        assert qwen["sharedFrom"] == {
            "area": "models", "providerId": "qwen", "providerName": "Qwen",
        }
        assert KEY not in json.dumps(qwen)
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

    live_ids = []

    async def live(base_url, api_key, model):
        live_ids.append(model)

    monkeypatch.setattr(speech_api, "try_qwen_model", tried)
    monkeypatch.setattr(speech_api, "try_qwen_live", live)
    with TestClient(create_app(settings_for(tmp_path))) as client:
        added = client.post(
            "/api/settings/speech/providers", headers=SIDECAR, json={"kind": "qwen"}
        ).json()
        qwen = next(item for item in added["providers"] if item["kind"] == "qwen")
        assert [model["id"] for model in qwen["models"]] == [
            "paraformer-realtime-v2",
            "qwen-audio-3.1-asr-flash",
            "fun-asr-realtime",
        ]
        live_only, paired, fun = qwen["models"]
        assert not live_only["supportsUpload"] and not live_only["acceptsHints"]
        assert paired["supportsRecheck"] and not paired["acceptsLanguage"]
        assert not fun["acceptsHints"] and fun["acceptsLanguage"] and not fun["supportsRecheck"]
        tested = client.post(
            f"/api/settings/speech/providers/{qwen['id']}/test",
            headers=SIDECAR,
            json={"apiKey": KEY},
        ).json()
    assert tested["ok"] is True
    # Qwen's list leaves out its recognisers, so each chosen model is asked directly.
    assert asked == [("qwen-audio-3.1-asr-flash", KEY)]
    assert live_ids == [
        "paraformer-realtime-v2",
        "qwen-audio-3.1-asr-flash-streaming",
        "fun-asr-realtime",
    ]
    assert "available" not in tested and tested["warning"] is None


def test_testing_qwen_names_a_model_it_cannot_use(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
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


@pytest.mark.parametrize(
    ("kind", "model", "wire", "protocol", "hints", "language", "max_ms"),
    [
        ("sensevoice", "sensevoice-small", "sensevoice", None, False, False, 150_000),
        ("deepseek", "deepseek-asr", "deepseek_asr", None, False, False, 115_000),
        ("glm", "glm-asr-2512", "openai_multipart", None, True, False, 28_000),
        ("compatible", "whisper-1", "openai_multipart", None, True, True, 150_000),
        ("openai", "whisper-1", "openai_multipart", None, True, True, 150_000),
        ("qwen", "paraformer-realtime-v2", "dashscope", "paraformer", False, True, 150_000),
        ("qwen", "fun-asr-realtime", "dashscope", "fun_asr", False, True, 150_000),
        ("qwen", "qwen-audio-3.1-asr-flash", "dashscope", "qwen_audio", True, False, 150_000),
        ("qwen", "qwen-audio-4-asr", "dashscope", "qwen_audio", True, False, 150_000),
    ],
)
def test_model_capabilities(kind, model, wire, protocol, hints, language, max_ms) -> None:
    caps = speech_registry.resolve_capabilities(kind, model)
    assert (caps.wire_format, caps.live_protocol) == (wire, protocol)
    assert (caps.accepts_hints, caps.accepts_language) == (hints, language)
    assert caps.max_clip_ms == max_ms
    assert caps.max_upload_bytes == (8 if kind == "deepseek" else 25) * 1024 * 1024
    assert caps.supports_live == (protocol is not None)
    assert caps.supports_upload == (protocol not in ("paraformer", "fun_asr"))
    assert caps.supports_recheck == (caps.supports_upload and hints)
    assert caps.upload_id == (model if caps.supports_upload else None)
    if caps.supports_live:
        live = f"{model}-streaming" if caps.supports_upload else model
        assert caps.live_id == speech_registry.qwen_live_id(model) == live
        assert speech_registry.is_duplex_stream(kind, live)
        assert speech_registry.is_duplex_stream(kind, model) == (not caps.supports_upload)
        assert speech_registry.resolve_capabilities(kind, live) == caps
        assert speech_registry.qwen_upload_id(live) == model


def test_shared_speech_keys_are_bound_to_kind_and_origin(tmp_path: Path) -> None:
    kinds = {"qwen", "deepseek", "glm", "openai"}
    providers = [
        {
            "kind": kind,
            "baseUrl": model_registry.PRESETS[kind].base_url,
            "apiKey": f"key-{kind}",
        }
        for kind in sorted(kinds | {"compatible"})
    ]
    shared = _shared_speech_keys(model_registry.Registry(providers, {}, False), None)
    assert set(shared) == kinds
    registry = speech_registry.effective(None, None, settings_for(tmp_path), shared)
    assert registry.roles["recording"]["model"] == "sensevoice/sensevoice-small"
    assert registry.roles["dictation"]["model"] == "sensevoice/sensevoice-small"
    by_kind = {provider["kind"]: provider for provider in registry.providers}
    for kind in kinds:
        provider = by_kind[kind]
        assert provider["apiKey"] is None
        assert speech_registry.key_for(provider, shared) == (f"key-{kind}", True)
        assert speech_registry.key_for(
            {**provider, "baseUrl": provider["baseUrl"] + "/v1"}, shared
        ) == (f"key-{kind}", True)
        for origin in ("https://elsewhere.example", "http://other.example:123", "https://u@h"):
            assert speech_registry.key_for(
                {**provider, "baseUrl": origin}, shared
            ) == (None, False)
    changed = {**by_kind["deepseek"], "baseUrl": "https://api.deepseek.com:444"}
    assert speech_registry.key_for(changed, shared) == (None, False)
    assert speech_registry.key_for({**changed, "apiKey": KEY}, shared) == (KEY, False)
    shared["deepseek"] = speech_registry.SharedKey(KEY, "https://other.example")
    offered = speech_registry.providers_from_environment(settings_for(tmp_path), shared)
    assert "deepseek" not in {provider["kind"] for provider in offered}


def test_qwen_read_aloud_fallback_keeps_region_and_defers_to_models() -> None:
    regional = "https://dashscope-intl.aliyuncs.com"
    tts = {"providers": [{"kind": "qwen", "baseUrl": regional, "apiKey": KEY}]}
    models = model_registry.Registry([], {}, False)
    [candidate] = _shared_speech_keys(models, tts)["qwen"]
    assert (candidate.api_key, candidate.base_url) == (KEY, regional)
    assert candidate.area == "read_aloud"
    models.providers.append({"kind": "qwen", "apiKey": "models-key", "baseUrl": regional})
    shared = _shared_speech_keys(models, tts)
    assert [entry.api_key for entry in shared["qwen"]] == ["models-key", KEY]
    assert speech_registry.key_for({"kind": "qwen", "baseUrl": regional}, shared) == (
        "models-key", True
    )


def test_a_failed_live_only_probe_describes_the_socket_and_never_suggests_upload(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def listed(url, key, name, *, key_optional=False):
        return CheckResult(True, "Connected."), []

    async def live(base_url, api_key, model):
        assert model == "fun-asr-realtime"
        return "server response with a secret"

    monkeypatch.setattr(speech_api, "list_models", listed)
    monkeypatch.setattr(speech_api, "try_qwen_model", pytest.fail)
    monkeypatch.setattr(speech_api, "try_qwen_live", live)
    provider = speech_registry.clean_provider({"kind": "qwen", "models": ["fun-asr-realtime"]})
    outcome = asyncio.run(speech_api._test(provider, KEY))
    assert not outcome["ok"] and "live" in outcome["message"]
    assert outcome["warning"] is None
    assert "short pieces" not in outcome["message"] and "secret" not in outcome["message"]


def test_deepseek_tests_the_upload_route_directly_and_glm_probes_unlisted_models(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    requests: list[httpx.Request] = []
    real = httpx.AsyncClient

    def answer(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(200, json={"text": ""})

    async def listed(url, key, name, *, key_optional=False):
        assert name == "GLM"
        return CheckResult(True, "Connected."), ["chat-model"]

    monkeypatch.setattr(speech_api, "list_models", listed)
    monkeypatch.setattr(
        speech_api.httpx,
        "AsyncClient",
        lambda **kw: real(transport=httpx.MockTransport(answer), **kw),
    )
    for kind in ("deepseek", "glm"):
        provider = speech_registry.clean_provider(
            {"kind": kind, "models": list(speech_registry.PRESETS[kind].models)}
        )
        outcome = asyncio.run(speech_api._test(provider, KEY))
        assert outcome["ok"] is True and outcome["warning"] is None
    assert [req.url.path for req in requests] == [
        "/v1/tools/asr", "/api/paas/v4/audio/transcriptions"
    ]
    assert b"glm-asr-2512" in requests[1].content
    assert not asyncio.run(speech_api._test({"kind": "deepseek", "baseUrl": ""}, None))["ok"]


def test_shared_key_is_withheld_when_testing_an_edited_address() -> None:
    saved = speech_registry.clean_provider({"kind": "deepseek", "models": ["deepseek-asr"]})
    shared = {"deepseek": speech_registry.SharedKey(KEY, "https://api.deepseek.com/v1")}
    assert speech_registry.key_for(saved, shared) == (KEY, True)
    for address in (
        "http://api.deepseek.com",
        "https://api.deepseek.com.example",
        "https://api.deepseek.com:443@elsewhere.example",
        "https://api.deepseek.com:invalid",
    ):
        assert speech_registry.key_for({**saved, "baseUrl": address}, shared) == (None, False)
    assert speech_registry.key_for(
        {**saved, "baseUrl": "https://API.DEEPSEEK.COM:443/other"}, shared
    ) == (KEY, True)
    assert speech_registry.key_for(
        {**saved, "kind": "compatible"}, shared
    ) == (None, False)


@pytest.mark.parametrize("official_first", [True, False])
def test_shared_speech_keys_choose_the_first_matching_origin_including_port(
    official_first: bool,
) -> None:
    official = speech_registry.PRESETS["deepseek"].base_url
    sites = [(official, "official"), (f"{official}:444", "custom")]
    if not official_first:
        sites.reverse()
    providers = [
        {"kind": "deepseek", "apiKey": key, "baseUrl": url} for url, key in sites
    ]
    providers.append({"kind": "deepseek", "apiKey": "later", "baseUrl": official})
    shared = _shared_speech_keys(model_registry.Registry(providers, {}, False), None)
    assert isinstance(shared["deepseek"], tuple)
    for address, key in sites:
        provider = {"kind": "deepseek", "baseUrl": address + "/v1"}
        assert speech_registry.key_for(provider, shared) == (key, True)
    assert speech_registry.key_for(
        {"kind": "deepseek", "baseUrl": f"{official}:445"}, shared
    ) == (None, False)


def test_qwen_uses_the_matching_region_across_models_and_tts(tmp_path: Path) -> None:
    home, second = "https://one.example", "https://two.example"
    tts = {"providers": [{"kind": "qwen", "baseUrl": second, "apiKey": "read-aloud"}]}
    models = model_registry.Registry(
        [{"kind": "qwen", "baseUrl": home, "apiKey": "models-key"}], {}, False
    )
    shared = _shared_speech_keys(models, tts)
    for address, expected, key in [
        (second, second, "read-aloud"), (home, home, "models-key"),
        ("https://other.example", home, "models-key"),
    ]:
        registry = speech_registry.effective(
            None, None, settings_for(tmp_path, qwen_stt_base_url=address), shared
        )
        qwen = next(p for p in registry.providers if p["kind"] == "qwen")
        assert qwen["baseUrl"] == expected and qwen["apiKey"] is None
        assert speech_registry.key_for(qwen, registry.shared) == (key, True)


def test_incompatible_realtime_audio_is_rejected_on_save_resolve_and_test(tmp_path: Path) -> None:
    model = "paraformer-realtime-8k-v2"
    caps = speech_registry.resolve_capabilities("qwen", model)
    assert caps.required_sample_rate == 8_000
    with pytest.raises(speech_registry.SpeechError, match="requires 8 kHz"):
        speech_registry.clean_model({"id": model}, "qwen")
    raw = {"kind": "qwen", "models": [model], "apiKey": KEY, "id": "qwen"}
    with pytest.raises(speech_registry.SpeechError, match="paraformer-realtime-v2"):
        speech_registry.clean_provider(raw)
    restored = speech_registry.clean_provider(raw, set())
    saved = speech_registry.Registry(
        [restored], {"recording": {"model": f"qwen/{model}"}}, False
    )
    choice, problem = speech_registry.resolve(saved, "recording")
    assert choice is None and problem == caps.audio_problem
    tested = asyncio.run(speech_api._test(restored, KEY))
    assert not tested["ok"] and tested["message"] == caps.audio_problem
    assert tested["models"] == [
        {"id": model, "ok": False, "message": caps.audio_problem, "warning": None}
    ]

    legacy = settings_for(tmp_path, stt_provider="qwen", qwen_stt_model=model, qwen_stt_api_key=KEY)
    loaded = speech_registry.effective(None, None, legacy)
    assert speech_registry.resolve(loaded, "recording") == (None, caps.audio_problem)


def test_deepseek_keeps_a_single_fixed_model_and_allows_renaming(tmp_path: Path) -> None:
    with TestClient(create_app(settings_for(tmp_path))) as client:
        path = "/api/settings/speech/providers"
        added = client.post(path, headers=SIDECAR, json={"kind": "deepseek"})
        assert added.status_code == 201
        suppliers = {p["id"]: p for p in added.json()["providers"]}
        assert suppliers["deepseek"]["allowsCustomModels"] is False
        assert suppliers["sensevoice"]["allowsCustomModels"] is True
        named = {"id": "deepseek-asr", "label": "Lectures"}
        edited = client.put(f"{path}/deepseek", headers=SIDECAR, json={"models": [named]})
        provider = next(p for p in edited.json()["providers"] if p["kind"] == "deepseek")
        assert [(m["id"], m["label"]) for m in provider["models"]] == [("deepseek-asr", "Lectures")]
        for models in (["custom"], [named, "extra"], [named, named]):
            refused = client.put(f"{path}/deepseek", headers=SIDECAR, json={"models": models})
            assert refused.status_code == 422
        providers = overview(client)["providers"]
        kept = next(p for p in providers if p["kind"] == "deepseek")
        assert kept["models"] == provider["models"]
        for models in (None, []):
            clean = speech_registry.clean_provider({"kind": "deepseek", "models": models})
            assert [m["id"] for m in clean["models"]] == ["deepseek-asr"]


@pytest.mark.parametrize("kind", ["qwen", "glm", "deepseek", "openai"])
@pytest.mark.parametrize("proxy", [
    "badproxy://user:secret@proxy.internal:8080",
    "http://user:secret@dummy.invalid:badport",
])
def test_bad_proxy_address_is_hidden_in_tests_and_persisted_checks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kind: str, proxy: str,
) -> None:
    with TestClient(create_app(settings_for(tmp_path))) as client:
        client.post(
            "/api/settings/speech/providers", headers=SIDECAR, json={"kind": kind, "apiKey": KEY}
        ).raise_for_status()
        monkeypatch.delenv("all_proxy", raising=False)
        monkeypatch.setenv("ALL_PROXY", proxy)
        response = client.post(
            f"/api/settings/speech/providers/{kind}/test", headers=SIDECAR, json={}
        )
        assert response.status_code == 200
        result = response.json()
        assert not result["ok"] and result["warning"] is None
        assert "proxy" in result["message"]
        provider = next(p for p in overview(client)["providers"] if p["id"] == kind)
        assert provider["status"]["check"]["ok"] is False
        private = ("proxy.internal", "secret", "badproxy", "user:", "dummy.invalid", "badport")
        for part in private:
            assert part not in response.text and part not in str(provider["status"])


@pytest.mark.parametrize(
    ("kind", "models", "upload_error", "live_error", "works"),
    [
        ("qwen", ["paraformer-realtime-v2"], None, "live failed", False),
        ("qwen", ["qwen-audio-4-asr"], "upload failed", "live failed", False),
        ("qwen", ["qwen-audio-4-asr"], "upload failed", None, True),
        ("qwen", ["qwen-audio-4-asr"], None, "live failed", True),
        ("glm", ["glm-asr-2512"], "upload failed", None, False),
        ("glm", ["glm-asr-2512", "listed-model"], "upload failed", None, True),
    ],
)
def test_model_transport_results_are_saved_with_the_provider(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kind: str, models: list[str],
    upload_error: str | None, live_error: str | None, works: bool,
) -> None:
    requests = []

    async def listed(*args, **kwargs):
        return CheckResult(True, "Directory connected."), ["listed-model"]

    async def upload(client, url, key, model):
        requests.append(("upload", model))
        return upload_error

    async def live(url, key, model):
        requests.append(("live", model))
        return live_error

    monkeypatch.setattr(speech_api, "list_models", listed)
    monkeypatch.setattr(speech_api, "try_qwen_model", upload)
    monkeypatch.setattr(speech_api, "try_multipart_asr", upload)
    monkeypatch.setattr(speech_api, "try_qwen_live", live)
    with TestClient(create_app(settings_for(tmp_path))) as client:
        client.post(
            "/api/settings/speech/providers", headers=SIDECAR,
            json={"kind": kind, "apiKey": KEY, "models": models},
        ).raise_for_status()
        outcome = client.post(
            f"/api/settings/speech/providers/{kind}/test", headers=SIDECAR, json={}
        ).raise_for_status().json()
        provider = next(p for p in overview(client)["providers"] if p["kind"] == kind)
    assert outcome["ok"] is works
    assert bool(outcome["warning"]) is works
    assert provider["status"]["check"]["ok"] is works
    assert provider["status"]["check"]["warning"] == outcome["warning"]
    assert [entry["id"] for entry in outcome["models"]] == models
    assert provider["status"]["check"]["models"] == outcome["models"]
    assert any(row["ok"] for row in outcome["models"]) is outcome["ok"]
    assert provider["status"]["state"] == ("configured" if works else "error")
    if not works:
        assert "failed" in outcome["message"]
    assert requests == [
        (transport, name)
        for model in models if model != "listed-model"
        for caps in [speech_registry.resolve_capabilities(kind, model)]
        for transport, name in [("upload", caps.upload_id), ("live", caps.live_id)]
        if name
    ]


@pytest.mark.parametrize(("status", "accepted"), [(401, False), (403, False), (404, True)])
@pytest.mark.parametrize("kind", ["qwen", "glm"])
def test_model_directory_auth_failure_stops_testing_but_404_still_probes_asr(
    monkeypatch: pytest.MonkeyPatch, status: int, accepted: bool, kind: str
) -> None:
    requests = []
    real_client = httpx.AsyncClient

    def respond(request: httpx.Request) -> httpx.Response:
        requests.append(request.method)
        if request.method == "GET":
            return httpx.Response(status)
        return httpx.Response(200, json={"text": ""})

    async def live(*args):
        requests.append("live")

    monkeypatch.setattr(
        httpx, "AsyncClient",
        lambda **kw: real_client(transport=httpx.MockTransport(respond), **kw),
    )
    monkeypatch.setattr(speech_api, "try_qwen_live", live)
    provider = speech_registry.clean_provider(
        {"kind": kind, "models": list(speech_registry.PRESETS[kind].models[:1])}
    )
    result = asyncio.run(speech_api._test(provider, KEY))
    assert result["ok"] is accepted and result["warning"] is None
    assert requests == (["GET", "live" if kind == "qwen" else "POST"] if accepted else ["GET"])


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

        # The deletion commits after the job editor reads its registry snapshot.
        client.delete("/api/settings/speech/providers/openai", headers=SIDECAR).raise_for_status()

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


def test_explicit_off_survives_reload_and_a_selection_clears_it(tmp_path: Path) -> None:
    path = "/api/settings/speech"
    with TestClient(create_app(settings_for(tmp_path))) as client:
        jobs = roles(client)
        assert jobs["dictation"]["label"] == "Dictation & voice input"
        ref = jobs["recording"]["model"]
        for disabled in (0, 1, "true", None):
            invalid = client.put(
                f"{path}/roles", headers=SIDECAR,
                json={"roles": {"recording": {"model": None, "disabled": disabled}}},
            )
            assert invalid.status_code == 422
        client.put(
            f"{path}/roles", headers=SIDECAR,
            json={"roles": {
                "recording": {"model": None, "disabled": True},
                "dictation": {"model": None},
            }},
        ).raise_for_status()

    with TestClient(create_app(settings_for(tmp_path))) as client:
        jobs = roles(client)
        assert jobs["recording"]["disabled"] and jobs["recording"]["problem"] is None
        assert jobs["dictation"]["disabled"] is False
        assert jobs["dictation"]["problem"] == "Choose a model."
        assert speech_registry.resolve(client.app.state.speech_registry, "recording") == (
            None, "Recording is turned off. Choose a model in Settings → Models & Voice.",
        )
        client.put(
            f"{path}/roles", headers=SIDECAR,
            json={"roles": {"recording": {"model": ref, "disabled": True}}},
        ).raise_for_status()
        assert roles(client)["recording"]["disabled"] is False
        client.delete(f"{path}/providers/sensevoice", headers=SIDECAR).raise_for_status()
        recording = roles(client)["recording"]
        assert recording["model"] is None and recording["disabled"] is False
        assert recording["problem"] == "Choose a model."


def test_model_capabilities_and_mixed_connection_results_persist(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    bad = "paraformer-realtime-8k-v2"
    live_only = "paraformer-realtime-v2"
    paired = "qwen-audio-3.1-asr-flash"
    probed = []

    async def directory(*args, **kwargs):
        return CheckResult(True, "Connected."), []

    async def upload(client, url, key, model):
        probed.append(model)
        return None

    async def live(url, key, model):
        probed.append(model)
        return "private socket details"

    monkeypatch.setattr(speech_api, "list_models", directory)
    monkeypatch.setattr(speech_api, "try_qwen_model", upload)
    monkeypatch.setattr(speech_api, "try_qwen_live", live)
    with TestClient(create_app(settings_for(tmp_path))) as client:
        path = "/api/settings/speech/providers"
        saved = client.post(
            path, headers=SIDECAR, json={
                "kind": "qwen", "apiKey": KEY, "models": [live_only, paired],
            },
        ).raise_for_status().json()
        provider = next(p for p in saved["providers"] if p["kind"] == "qwen")
        first, second = provider["models"]
        assert first["supportsLive"] and not first["supportsUpload"]
        assert first["defaultLanguages"] == ["zh", "en"]
        assert first["hintMode"] == "none" and second["hintMode"] == "context"
        caps = speech_registry.resolve_capabilities("qwen", paired)
        assert second["maxClipMs"] == caps.max_clip_ms
        assert second["maxUploadBytes"] == caps.max_upload_bytes
        assert second["audioProblem"] is None
        assert all("(live only)" not in item["label"] for item in provider["models"])

        mixed = client.post(
            f"{path}/qwen/test", headers=SIDECAR, json={"models": [bad, live_only, paired]},
        ).raise_for_status().json()
        assert [row["id"] for row in mixed["models"]] == [bad, live_only, paired]
        assert [row["ok"] for row in mixed["models"]] == [False, False, True]
        assert "8 kHz" in mixed["models"][0]["message"]
        assert mixed["models"][2]["warning"] and mixed["ok"] and mixed["warning"]
        assert "private socket details" not in str(mixed) and KEY not in str(mixed)
        assert probed == [live_only, paired, speech_registry.qwen_live_id(paired)]

        checked = client.post(
            f"{path}/qwen/test", headers=SIDECAR, json={}
        ).raise_for_status().json()

    with TestClient(create_app(settings_for(tmp_path))) as client:
        provider = next(p for p in overview(client)["providers"] if p["kind"] == "qwen")
        assert provider["status"]["check"]["warning"] == checked["warning"]
        assert provider["status"]["check"]["models"] == checked["models"]

@pytest.mark.parametrize("directory", [["selected"], ["other"], []])
def test_keyless_directory_checks_membership_and_discloses_missing_evidence(
    monkeypatch: pytest.MonkeyPatch, directory: list[str],
) -> None:
    async def listed(url, key, name, *, key_optional=False):
        assert key_optional and key is None
        return CheckResult(True, "Connected."), directory

    monkeypatch.setattr(speech_api, "list_models", listed)
    provider = speech_registry.clean_provider({"kind": "compatible", "models": ["selected"]})
    result = asyncio.run(speech_api._test(provider, None))
    [check] = result["models"]
    assert check["id"] == "selected"
    if directory:
        assert check["ok"] is ("selected" in directory)
        assert result["ok"] == check["ok"]
        assert check["warning"] is None
    else:
        assert check["warning"] and "could not be verified" in check["warning"]
        assert result["warning"] == check["warning"]


def test_api_key_support_is_separate_from_custom_model_support(tmp_path: Path) -> None:
    with TestClient(create_app(settings_for(tmp_path))) as client:
        providers = overview(client)["providers"]
        local = next(item for item in providers if item["kind"] == "sensevoice")
        assert local["acceptsApiKey"] is False
        assert local["allowsCustomModels"] is True
        saved = client.post(
            "/api/settings/speech/providers", headers=SIDECAR, json={"kind": "compatible"},
        ).raise_for_status().json()
        assert next(p for p in saved["providers"] if p["kind"] == "compatible")["acceptsApiKey"]


def test_speech_draft_check_preserves_the_saved_warning_and_promotes_on_exact_save(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def listed(url, key, name, *, key_optional=False):
        return CheckResult(True, "Connected."), ["saved-id", "draft-id"]

    monkeypatch.setattr(speech_api, "list_models", listed)
    with TestClient(create_app(settings_for(tmp_path))) as client:
        path = "/api/settings/speech/providers"
        client.post(
            path, headers=SIDECAR, json={"kind": "compatible", "models": ["saved-id"]},
        ).raise_for_status()
        url = f"{path}/compatible"

        def check(result):
            provider = next(p for p in result["providers"] if p["id"] == "compatible")
            return provider["status"]["check"]

        def test(**changes):
            response = client.post(f"{url}/test", headers=SIDECAR, json=changes)
            return response.raise_for_status().json()

        original = check(test()["overview"])
        assert original["ok"]
        tested = test(models=["draft-id"])
        assert check(tested["overview"]) == original
        assert check(test(models=["missing-id"])["overview"]) == original
        assert check(overview(client)) == original
        saved = client.put(
            url, headers=SIDECAR, json={"models": ["draft-id"]},
        ).raise_for_status().json()
        assert check(saved)["models"] == tested["models"]
        assert check(saved)["models"][0]["id"] == "draft-id"
