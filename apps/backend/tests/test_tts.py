import dataclasses
import io
import json
import time
import wave
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from gunther import model_registry, speech_registry, tts_narration, tts_providers, tts_service
from gunther.config import Settings
from gunther.database import session_scope
from gunther.main import create_app
from gunther.models import SessionMessage
from gunther.tts_providers import (
    TtsError,
    join_wav,
    split_for_listening,
    split_for_speech,
    wav_seconds,
)
from tests.fake_models import FakeProvider, gateway

SIDECAR_TOKEN = "sidecar-token-for-tests"
SIDECAR = {"X-Gunther-Token": SIDECAR_TOKEN}
KEY = "sk-qwen-test-1234"

TABLE_ANSWER = """Two drugs were compared [1].

| Drug | Dose | Effect |
|------|------|--------|
| A | 5 mg | 40% |
| B | 10 mg | 65% |

**B** works better [2]."""


def wav(seconds: float = 0.1) -> bytes:
    out = io.BytesIO()
    with wave.open(out, "wb") as writer:
        writer.setnchannels(1)
        writer.setsampwidth(2)
        writer.setframerate(8000)
        writer.writeframes(b"\x00\x00" * int(8000 * seconds))
    return out.getvalue()


@pytest.fixture
def spoken(monkeypatch) -> list[tuple[dict, str]]:
    """Qwen's voice replaced by silence; records what it was asked to say."""

    calls: list[tuple[dict, str]] = []

    async def synthesize(config, text):
        calls.append((dict(config.options), text))
        return wav()

    monkeypatch.setitem(
        tts_providers.PROVIDERS,
        "qwen",
        dataclasses.replace(tts_providers.PROVIDERS["qwen"], synthesize=synthesize),
    )
    return calls


def app_for(tmp_path: Path, fake: FakeProvider | None = None) -> TestClient:
    settings = Settings(
        database_url=f"sqlite+pysqlite:///{tmp_path / 'gunther.sqlite'}",
        assets_dir=tmp_path / "assets",
        recordings_dir=tmp_path / "recordings",
        speech_dir=tmp_path / "speech",
        deepseek_api_key="sk-llm" if fake else None,
        processing_worker_enabled=False,
        auth_token=SIDECAR_TOKEN,
        service_settings_file=tmp_path / "service-settings.json",
    )
    factory = fake.factory if fake else None
    return TestClient(create_app(settings, model_client_factory=factory))


def answer(client: TestClient, content: str) -> tuple[str, str]:
    session_id = client.post(
        "/api/knowledge-bases/@home/sessions", headers=SIDECAR, json={}
    ).json()["id"]
    message_id = "msg-tts-1"
    with session_scope(client.app.state.tts.sessions) as session:
        session.add(
            SessionMessage(id=message_id, session_id=session_id, role="assistant", content=content)
        )
    return session_id, message_id


QWEN_TTS = "qwen/qwen-audio-3.1-tts-flash"


def setup(client: TestClient, voice: str | None = None, auto_read: bool = False) -> dict:
    """Qwen with a key, and the Answers job on its voice model."""

    response = client.put(
        "/api/settings/tts/providers/qwen",
        headers=SIDECAR,
        json={"apiKey": KEY, "models": ["qwen-audio-3.1-tts-flash"]},
    )
    assert response.status_code == 200, response.text
    return choose(client, voice=voice, auto_read=auto_read)


def choose(
    client: TestClient, model: str = QWEN_TTS, voice: str | None = None, auto_read: bool = False
) -> dict:
    job: dict = {"model": model, "autoRead": auto_read}
    if voice:
        job["options"] = {"voice": voice}
    response = client.put(
        "/api/settings/tts/roles", headers=SIDECAR, json={"roles": {"answers": job}}
    )
    assert response.status_code == 200, response.text
    return response.json()


def answers_job(found: dict) -> dict:
    return next(role for role in found["roles"] if role["id"] == "answers")


# Settings ---------------------------------------------------------------------------


def test_it_starts_off_with_qwen_offered(tmp_path: Path) -> None:
    with app_for(tmp_path) as client:
        found = client.get("/api/settings/tts", headers=SIDECAR).json()
    assert found["autoRead"] is False and "Choose a voice" in found["problem"]
    assert answers_job(found)["model"] is None
    [qwen] = found["providers"]
    assert qwen["kind"] == "qwen" and qwen["status"]["summary"] == "Needs an API key."
    # No model is built in: models are typed by id.
    assert qwen["models"] == []
    [preset] = found["presets"]
    voice = next(option for option in preset["options"] if option["key"] == "voice")
    assert voice["default"] == "longanhuan_v3.6" and voice["allowCustom"] is True


def test_saved_key_is_never_sent_back_and_the_voice_is_kept(tmp_path: Path) -> None:
    with app_for(tmp_path) as client:
        found = setup(client, voice="Ethan", auto_read=True)
        [qwen] = found["providers"]
        job = answers_job(found)
        assert found["autoRead"] is True and found["problem"] is None
        assert qwen["keySet"] and qwen["keyHint"] == "1234" and KEY not in str(found)
        assert job["model"] == QWEN_TTS and job["kind"] == "qwen"
        assert job["options"] == {"voice": "Ethan"}
    # A restart reads it back from the file.
    with app_for(tmp_path) as client:
        again = client.get("/api/settings/tts", headers=SIDECAR).json()
        assert answers_job(again)["options"]["voice"] == "Ethan" and again["autoRead"] is True


def test_settings_saved_before_providers_are_carried_over(tmp_path: Path) -> None:
    old = {
        "active": "qwen",
        "autoRead": True,
        "providers": {
            "qwen": {
                "apiKey": KEY,
                "baseUrl": "https://dashscope-intl.aliyuncs.com",
                "model": "qwen-audio-3.1-tts-flash",
                "options": {"voice": "Kai", "language": "Chinese"},
            }
        },
    }
    (tmp_path / "service-settings.json").write_text(json.dumps({"tts": old}))
    with app_for(tmp_path) as client:
        found = client.get("/api/settings/tts", headers=SIDECAR).json()
    [qwen] = found["providers"]
    assert qwen["baseUrl"] == "https://dashscope-intl.aliyuncs.com" and qwen["keySet"]
    job = answers_job(found)
    assert job["model"] == QWEN_TTS and job["options"] == {"voice": "Kai"}
    assert found["autoRead"] is True and found["problem"] is None


@pytest.mark.parametrize(
    "providers",
    [
        {"qwen": {}},
        {},
        {"qwen": {
            "model": "qwen3-tts-flash", "apiKey": KEY, "baseUrl": "https://voice.example.net",
        }},
    ],
)
def test_legacy_active_supplier_without_a_default_model_starts_and_exports(
    tmp_path: Path, providers: dict,
) -> None:
    legacy = {"active": "qwen", "providers": providers, "autoRead": True}
    (tmp_path / "service-settings.json").write_text(json.dumps({"tts": legacy}))
    with app_for(tmp_path) as client:
        found = client.get("/api/settings/tts", headers=SIDECAR).json()
        exported = client.get("/api/storage/settings-export", headers=SIDECAR)
        exported.raise_for_status()
    [provider] = found["providers"]
    [public] = exported.json()["settings"]["tts"]["providers"]
    assert provider["id"] == public["id"] == "qwen"
    assert KEY not in exported.text
    job = answers_job(found)
    if providers.get("qwen", {}).get("model"):
        assert provider["keySet"] and provider["baseUrl"] == "https://voice.example.net"
        assert job["model"] == "qwen/qwen3-tts-flash" and job["autoRead"]
        assert public["models"] == ["qwen3-tts-flash"]
    else:
        assert provider["models"] == public["models"] == []
        assert job["model"] is None and not job["autoRead"]


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("saved_ref", [QWEN_TTS, f" {QWEN_TTS} "])
def test_orphaned_read_aloud_job_waits_for_an_explicit_voice_selection(
    tmp_path: Path, reverse: bool, saved_ref: str,
) -> None:
    addresses = ["https://one.example", "https://two.example"]
    model = QWEN_TTS.split("/", 1)[1]
    providers = [
        {"kind": "qwen", "baseUrl": url, "apiKey": KEY, "models": [model]}
        for url in addresses
    ]
    config = {
        "providers": providers[::-1] if reverse else providers,
        "roles": {"answers": {"model": saved_ref, "autoRead": True}},
    }
    (tmp_path / "service-settings.json").write_text(json.dumps({"tts": config}))
    with app_for(tmp_path) as client:
        found = client.get("/api/settings/tts", headers=SIDECAR).json()
        assert answers_job(found)["model"] is None and not found["autoRead"]
        store = client.app.state.service_settings
        assert tts_service.resolve(store.tts())[0] is None
        refs = {p["baseUrl"]: p["models"][0]["ref"] for p in found["providers"]}
        assert set(refs) == set(addresses)
        assert len(set(refs.values())) == 2 and QWEN_TTS not in refs.values()
        for address, ref in refs.items():
            selected = choose(client, model=ref, auto_read=True)
            assert answers_job(selected)["model"] == ref and selected["autoRead"]
            voice, problem = tts_service.resolve(store.tts())
            assert problem is None and voice is not None
            assert voice.config.base_url == address


def test_unnamed_voice_cannot_inherit_the_job_of_a_broken_explicit_connection(
    tmp_path: Path,
) -> None:
    # Even a skipped entry owns its saved id for this read.
    voice = {"kind": "qwen", "models": ["reader"]}
    config = {
        "providers": [
            {**voice, "baseUrl": "https://other.example"},
            {**voice, "id": "qwen", "baseUrl": "https://["},
        ],
        "roles": {"answers": {"model": "qwen/reader"}},
    }
    (tmp_path / "service-settings.json").write_text(json.dumps({"tts": config}))
    with app_for(tmp_path) as client:
        saved = client.get("/api/settings/tts", headers=SIDECAR).json()
        [connection] = saved["providers"]
        assert connection["baseUrl"] == "https://other.example"
        assert connection["id"] != "qwen"
        assert answers_job(saved)["model"] is None


def test_invalid_saved_voice_is_rejected_on_save_and_skipped_on_restore(tmp_path: Path) -> None:
    good = {"id": "kept", "kind": "qwen", "models": ["reader"]}
    raw = {
        "providers": [good, {**good, "id": "broken", "baseUrl": "https://host:99999"}],
        "roles": {"answers": {"model": "kept/reader"}},
    }
    with pytest.raises(tts_service.TtsConfigError):
        tts_service.clean_config(raw)

    (tmp_path / "service-settings.json").write_text(json.dumps({"tts": raw}))
    with app_for(tmp_path) as client:
        for fields in ({"baseUrl": "https://["}, {"models": [{"id": [KEY]}]}):
            refused = client.post(
                "/api/settings/tts/providers", headers=SIDECAR, json={"kind": "qwen", **fields},
            )
            assert refused.status_code == 422 and KEY not in refused.text
        found = client.get("/api/settings/tts", headers=SIDECAR).json()
        assert [provider["id"] for provider in found["providers"]] == ["kept"]
        assert answers_job(found)["model"] == "kept/reader"


@pytest.mark.parametrize(
    "fields",
    [
        {"name": {"apiKey": KEY}},
        {"id": ["recording"]},
        {"baseUrl": []},
        {"apiKey": 123},
        {"models": [{"id": True}]},
        {"models": [{"id": "reader", "label": {"apiKey": KEY}}]},
    ],
)
def test_voice_provider_text_fields_reject_non_string_values(fields: dict) -> None:
    with pytest.raises(tts_service.TtsConfigError) as error:
        tts_service.clean_config({"providers": [{"kind": "qwen", **fields}], "roles": {}})
    assert KEY not in str(error.value)


@pytest.mark.parametrize("value", [{"apiKey": KEY}, [], False, 0])
def test_voice_options_and_legacy_models_require_text(value: object) -> None:
    config = {
        "providers": [{"kind": "qwen", "models": ["reader"]}],
        "roles": {"answers": {"model": "qwen/reader", "options": {"voice": value}}},
    }
    with pytest.raises(tts_service.TtsConfigError):
        tts_service.clean_config(config)
    with pytest.raises(tts_service.TtsConfigError):
        tts_service.clean_config({"active": "qwen", "providers": {"qwen": {"model": value}}})


def test_a_key_saved_for_qwen_models_is_shared(tmp_path: Path) -> None:
    intl = "https://dashscope-intl.aliyuncs.com/compatible-mode/v1"
    with app_for(tmp_path) as client:
        client.post(
            "/api/settings/providers",
            headers=SIDECAR,
            json={"kind": "qwen", "apiKey": KEY, "baseUrl": intl, "models": ["qwen3-max"]},
        )
        client.put(
            "/api/settings/tts/providers/qwen",
            headers=SIDECAR,
            json={"models": ["qwen-audio-3.1-tts-flash"]},
        )
        found = choose(client)
        [qwen] = found["providers"]
        assert found["problem"] is None and qwen["keyShared"] is True and qwen["keySet"] is False
        assert qwen["keySource"] == "saved"
        assert qwen["sharedFrom"] == {
            "area": "models", "providerId": "qwen", "providerName": "Qwen",
        }
        assert KEY not in json.dumps(qwen)
        # The key belongs to one region, so the voice follows its address.
        assert qwen["baseUrl"] == "https://dashscope-intl.aliyuncs.com"


def test_voice_provider_rename_keeps_a_job_change_that_saved_first(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    with app_for(tmp_path) as client:
        setup(client, voice="Ethan")
        store = client.app.state.service_settings
        commit = store.mutate_tts_providers

        def interleave(mutate):
            monkeypatch.setattr(store, "mutate_tts_providers", commit)
            choose(client, voice="Kai", auto_read=True)
            commit(mutate)

        monkeypatch.setattr(store, "mutate_tts_providers", interleave)
        saved = client.put(
            "/api/settings/tts/providers/qwen", headers=SIDECAR, json={"name": "Renamed"},
        ).raise_for_status().json()
        [provider] = saved["providers"]
        assert provider["name"] == "Renamed"
        assert saved["autoRead"] and answers_job(saved)["options"] == {"voice": "Kai"}


def test_providers_are_added_edited_and_removed_like_transcription(tmp_path: Path) -> None:
    with app_for(tmp_path) as client:
        setup(client, voice="Ethan")
        added = client.post(
            "/api/settings/tts/providers",
            headers=SIDECAR,
            json={
                "kind": "qwen",
                "baseUrl": "https://dashscope-intl.aliyuncs.com",
                "models": ["qwen-audio-3.1-tts-flash"],
            },
        )
        assert added.status_code == 201
        names = [provider["name"] for provider in added.json()["providers"]]
        second = next(p for p in added.json()["providers"] if p["id"] != "qwen")
        assert names == ["Qwen", "Qwen 2"] and second["status"]["state"] == "not_configured"

        renamed = client.put(
            f"/api/settings/tts/providers/{second['id']}",
            headers=SIDECAR,
            json={"name": "Qwen (international)", "apiKey": "sk-intl-5678"},
        ).json()
        second = next(p for p in renamed["providers"] if p["id"] == second["id"])
        assert second["name"] == "Qwen (international)" and second["keyHint"] == "5678"

        # Removing the provider in use moves the job to the one left, keeping its voice.
        moved = client.delete("/api/settings/tts/providers/qwen", headers=SIDECAR).json()
        job = answers_job(moved)
        assert job["model"] == f"{second['id']}/qwen-audio-3.1-tts-flash"
        assert job["options"]["voice"] == "Ethan" and moved["problem"] is None
        # Removing the last one turns reading off rather than failing.
        off = client.delete(f"/api/settings/tts/providers/{second['id']}", headers=SIDECAR)
        assert answers_job(off.json())["model"] is None
        assert "Choose a voice" in off.json()["problem"]


def test_bad_settings_are_refused(tmp_path: Path) -> None:
    with app_for(tmp_path) as client:
        setup(client)
        refused = [
            client.post("/api/settings/tts/providers", headers=SIDECAR, json={"kind": "nobody"}),
            client.put(
                "/api/settings/tts/providers/qwen", headers=SIDECAR, json={"baseUrl": "ftp://x"}
            ),
            client.put(
                "/api/settings/tts/providers/qwen", headers=SIDECAR, json={"apiKey": "has space"}
            ),
            client.put(
                "/api/settings/tts/roles",
                headers=SIDECAR,
                json={"roles": {"answers": {"model": "nobody/model"}}},
            ),
            client.put(
                "/api/settings/tts/roles",
                headers=SIDECAR,
                json={"roles": {"summaries": {"model": QWEN_TTS}}},
            ),
        ]
        assert [response.status_code for response in refused] == [422] * 5
        missing = client.put("/api/settings/tts/providers/nope", headers=SIDECAR, json={})
        assert missing.status_code == 404


def test_paired_phones_cannot_read_or_change_it(tmp_path: Path) -> None:
    with app_for(tmp_path) as client:
        assert client.get("/api/settings/tts").status_code in (401, 403)


# Reading an answer -----------------------------------------------------------------------


def finish_reading(client: TestClient, url: str, begun: dict) -> dict:
    """Fetch playable parts, then wait for the whole clip to finish saving."""
    job_id = begun["jobId"]
    assert begun["clip"] is None and job_id and begun["parts"] > 0
    for index in range(begun["parts"]):
        part = client.get(f"/api/speech/jobs/{job_id}/parts/{index}", headers=SIDECAR)
        assert part.status_code == 200 and part.headers["content-type"] == "audio/wav"
    # The final part may be ready to play while the background job is saving the clip.
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        replay = client.post(url, headers=SIDECAR).json()
        if replay["clip"] is not None:
            assert replay["clip"]["cached"] and replay["parts"] == 1
            return replay["clip"]
        assert replay["jobId"] == job_id
        time.sleep(0.01)
    pytest.fail("The speech job did not save its clip")


def test_reading_needs_a_voice_first(tmp_path: Path, spoken) -> None:
    with app_for(tmp_path) as client:
        session_id, message_id = answer(client, "Hello.")
        response = client.post(
            f"/api/sessions/{session_id}/messages/{message_id}/speech/begin", headers=SIDECAR
        )
    assert response.status_code == 409 and "Choose a voice" in response.json()["detail"]
    assert spoken == []


def test_the_second_listen_is_played_from_disk_not_made_again(tmp_path: Path, spoken) -> None:
    with app_for(tmp_path) as client:
        setup(client)
        session_id, message_id = answer(client, "## Result\n\nCD3D marks **T cells** [1].")
        url = f"/api/sessions/{session_id}/messages/{message_id}/speech/begin"
        begun = client.post(url, headers=SIDECAR).json()
        clip = finish_reading(client, url, begun)
    with app_for(tmp_path) as client:
        assert client.post(url, headers=SIDECAR).json()["clip"] == clip
        assert len(spoken) == 1 and spoken[0][1] == "Result.\nCD3D marks T cells."
        audio = client.get(f"/api/speech/clips/{clip['id']}/audio", headers=SIDECAR)
        assert audio.status_code == 200 and audio.headers["content-type"] == "audio/wav"
        assert wav_seconds(audio.content) == pytest.approx(0.1, abs=0.01)
        # A different voice is a different clip.
        choose(client, voice="Ethan")
        other_voice = finish_reading(client, url, client.post(url, headers=SIDECAR).json())
        assert other_voice["id"] != clip["id"] and other_voice["voice"] == "Ethan"
        assert len(spoken) == 2
        stats = client.get("/api/settings/tts", headers=SIDECAR).json()["cache"]
        assert stats["clips"] == 2 and stats["bytes"] > 0
        cleared = client.delete("/api/settings/tts/cache", headers=SIDECAR).json()
        assert cleared["cache"]["clips"] == 0
        assert list((tmp_path / "speech").glob("*.wav")) == []
        # After clearing, reading makes it again.
        finish_reading(client, url, client.post(url, headers=SIDECAR).json())
        assert len(spoken) == 3


def test_a_clip_whose_file_was_deleted_is_made_again(tmp_path: Path, spoken) -> None:
    with app_for(tmp_path) as client:
        setup(client)
        session_id, message_id = answer(client, "One sentence.")
        url = f"/api/sessions/{session_id}/messages/{message_id}/speech/begin"
        first = finish_reading(client, url, client.post(url, headers=SIDECAR).json())
        for file in (tmp_path / "speech").glob("*.wav"):
            file.unlink()
        again = finish_reading(client, url, client.post(url, headers=SIDECAR).json())
        assert again["id"] != first["id"]
        assert len(spoken) == 2


def test_a_table_is_described_by_a_model_before_it_is_spoken(tmp_path: Path, spoken) -> None:
    fake = FakeProvider("Drug B, at ten milligrams, worked better than drug A: sixty-five percent.")
    with app_for(tmp_path, fake) as client:
        setup(client)
        session_id, message_id = answer(client, TABLE_ANSWER)
        url = f"/api/sessions/{session_id}/messages/{message_id}/speech/begin"
        begun = client.post(url, headers=SIDECAR).json()
        job_script = client.get(f"/api/speech/jobs/{begun['jobId']}/script", headers=SIDECAR).json()
        clip = finish_reading(client, url, begun)
        script = client.get(f"/api/speech/clips/{clip['id']}/script", headers=SIDECAR).json()
    said = spoken[0][1]
    assert "|" not in said and "5 mg" not in said
    assert said.startswith("Two drugs were compared.")
    assert "sixty-five percent" in said and said.endswith("B works better.")
    assert job_script["script"] == said and script["script"].split() == said.split()
    assert clip["describedBy"] == "DeepSeek:deepseek-flash"
    [request] = fake.requests
    assert "| B | 10 mg | 65% |" in str(request["messages"][-1]["content"])


def test_a_table_without_a_model_is_an_error_not_a_guess(tmp_path: Path, spoken) -> None:
    with app_for(tmp_path) as client:
        setup(client)
        session_id, message_id = answer(client, TABLE_ANSWER)
        response = client.post(
            f"/api/sessions/{session_id}/messages/{message_id}/speech/begin", headers=SIDECAR
        )
    assert response.status_code == 502 and "language model" in response.json()["detail"]
    assert spoken == []


def test_a_long_answer_is_cut_at_sentences_and_joined(tmp_path: Path, spoken) -> None:
    sentence = "This sentence is about forty characters." + " "
    with app_for(tmp_path) as client:
        setup(client)
        session_id, message_id = answer(client, sentence * 40)
        url = f"/api/sessions/{session_id}/messages/{message_id}/speech/begin"
        clip = finish_reading(client, url, client.post(url, headers=SIDECAR).json())
    assert len(spoken) >= 3 and all(len(text) <= 500 for _, text in spoken)
    assert clip["durationSeconds"] == pytest.approx(0.1 * len(spoken), abs=0.05)


def test_a_supplier_failure_is_shown_and_nothing_is_kept(tmp_path: Path, monkeypatch) -> None:
    async def broken(config, text):
        raise TtsError("Qwen did not accept this API key.")

    monkeypatch.setitem(
        tts_providers.PROVIDERS,
        "qwen",
        dataclasses.replace(tts_providers.PROVIDERS["qwen"], synthesize=broken),
    )
    with app_for(tmp_path) as client:
        setup(client)
        session_id, message_id = answer(client, "Hello there.")
        begun = client.post(
            f"/api/sessions/{session_id}/messages/{message_id}/speech/begin", headers=SIDECAR
        )
        assert begun.status_code == 200
        response = client.get(f"/api/speech/jobs/{begun.json()['jobId']}/parts/0", headers=SIDECAR)
        sample = client.post("/api/settings/tts/sample", headers=SIDECAR, json={})
        assert client.get("/api/settings/tts", headers=SIDECAR).json()["cache"]["clips"] == 0
    assert response.status_code == 502 and "API key" in response.json()["detail"]
    assert sample.status_code == 502


def test_a_sample_can_be_heard_before_saving(tmp_path: Path, spoken) -> None:
    with app_for(tmp_path) as client:
        setup(client)
        sample = client.post(
            "/api/settings/tts/sample", headers=SIDECAR, json={"options": {"voice": "Kai"}}
        )
        # A provider being edited is heard with its unsaved key.
        edited = client.post(
            "/api/settings/tts/sample",
            headers=SIDECAR,
            json={"providerId": "qwen", "apiKey": "sk-unsaved-9999"},
        )
        saved = client.get("/api/settings/tts", headers=SIDECAR).json()
    assert sample.status_code == 200 and spoken[0][0]["voice"] == "Kai"
    assert edited.status_code == 200 and spoken[1][0]["voice"] == "longanhuan_v3.6"
    assert answers_job(saved)["options"]["voice"] == "longanhuan_v3.6"
    assert saved["providers"][0]["keyHint"] == "1234"


def test_only_answers_of_this_session_can_be_read(tmp_path: Path, spoken) -> None:
    with app_for(tmp_path) as client:
        setup(client)
        session_id, message_id = answer(client, "Hello.")
        missing = client.post(
            f"/api/sessions/{session_id}/messages/nope/speech/begin", headers=SIDECAR
        )
        wrong = client.post(
            f"/api/sessions/other/messages/{message_id}/speech/begin", headers=SIDECAR
        )
    assert missing.status_code == 404 and wrong.status_code == 404


# Pure parts --------------------------------------------------------------------------------


def test_markdown_becomes_plain_speech() -> None:
    text = tts_narration.clean_text(
        "# Title\n- first [1]\n- second, see [the docs](https://x.org/a) and https://y.org\n"
        "> quoted *text*\n---\nUse `pip` with $$x^2$$ [?]"
    )
    assert text == "Title.\nfirst.\nsecond, see the docs and.\nquoted text.\nUse pip with x^2."
    assert tts_narration.clean_text("It costs $5 and $10") == "It costs $5 and $10."


def test_parts_that_cannot_be_read_as_written_are_found() -> None:
    parts = tts_narration.split_answer(
        "Intro\n\n```py\nprint(1)\n```\n\n![Fig 1](data:image/png;base64,AAAA)\n\n$$E=mc^2$$\n\nEnd"
    )
    kinds = [piece.kind if isinstance(piece, tts_narration.Part) else "text" for piece in parts]
    assert kinds == ["text", "code", "text", "image", "text", "math", "text"]
    image = next(p for p in parts if isinstance(p, tts_narration.Part) and p.kind == "image")
    assert image.image and image.image.media_type == "image/png" and image.text == "Fig 1"


def test_diagram_and_math_fences_use_the_shared_parser() -> None:
    assert tts_narration.NARRATION_VERSION == 4
    parts = tts_narration.split_answer(
        "- A diagram\n\n  ~~~~mermaid label\n  graph TD\n  A --> B\n  ~~~~\n\n"
        "```svg\n<svg/>\n```\n\n```visual\n<div>Card</div>\n```\n\n```math\nx^2\n```"
    )
    assert [p for p in parts if isinstance(p, tts_narration.Part)] == [
        tts_narration.Part("diagram", "graph TD\nA --> B"),
        tts_narration.Part("diagram", "<svg/>"),
        tts_narration.Part("diagram", "<div>Card</div>"),
        tts_narration.Part("math", "x^2"),
    ]


def test_a_diagram_is_described_even_for_a_voice_that_reads_structure() -> None:
    import asyncio

    fake = FakeProvider("The flow moves from the input to the result.")
    script = asyncio.run(tts_narration.narrate(
        "Before.\n\n```mermaid\nflowchart TD\ninput --> result\n```\n\nAfter.",
        gateway(fake),
        understands_structure=True,
    ))
    assert script.described
    assert script.text == "Before.\n\nThe flow moves from the input to the result.\n\nAfter."
    [request] = fake.requests
    assert "Do not read its markup or code." in str(request["messages"][0]["content"])


def test_a_visual_block_is_described_even_for_a_voice_that_reads_structure() -> None:
    import asyncio

    fake = FakeProvider("Two stages lead from input to output.")
    script = asyncio.run(tts_narration.narrate(
        "Before.\n\n```visual\n<div class='flow'>Input to Output</div>\n```\n\nAfter.",
        gateway(fake),
        understands_structure=True,
    ))
    assert script.described
    assert script.text == "Before.\n\nTwo stages lead from input to output.\n\nAfter."
    [request] = fake.requests
    assert "Do not read its markup or code." in str(request["messages"][0]["content"])


def test_a_supplier_that_reads_structure_needs_no_narrator() -> None:
    import asyncio

    script = asyncio.run(
        tts_narration.narrate(TABLE_ANSWER, None, understands_structure=True)
    )
    assert script.described is False and "Drug" in script.text


def test_pictures_go_to_a_model_that_can_see(tmp_path: Path) -> None:
    import asyncio

    fake = FakeProvider("A bar chart of cell counts, highest in the treated group.")
    answer_text = "Before.\n\n![Counts](data:image/png;base64,iVBORw0KGgo=)\n\nAfter."
    from tests.fake_models import model

    seeing = model("vision-model", kind="openai", vision=True)
    script = asyncio.run(tts_narration.narrate(answer_text, gateway(fake, seeing)))
    assert "bar chart" in script.text and script.described
    content = fake.requests[0]["messages"][-1]["content"]
    assert any(isinstance(item, dict) and item.get("type") == "image_url" for item in content)


def test_cutting_keeps_decimals_and_short_pieces() -> None:
    assert split_for_speech("Pi is 3.14 today. Fine.", 500) == ["Pi is 3.14 today. Fine."]
    pieces = split_for_speech("一二三。" * 10, 12)
    assert all(len(piece) <= 12 for piece in pieces) and "".join(pieces) == "一二三。" * 10
    assert len(split_for_speech("word " * 300, 100)) >= 15


def test_joining_wav_files_adds_their_lengths() -> None:
    joined = join_wav([wav(0.1), wav(0.2)])
    assert wav_seconds(joined) == pytest.approx(0.3, abs=0.01)
    with pytest.raises(TtsError):
        join_wav([wav(0.1), b"not audio"])


def test_a_sample_that_speaks_marks_the_provider_connected_until_its_key_changes(
    tmp_path: Path, spoken
) -> None:
    with app_for(tmp_path) as client:
        setup(client)
        before = client.get("/api/settings/tts", headers=SIDECAR).json()["providers"][0]
        assert before["status"]["check"] is None
        sample = client.post(
            "/api/settings/tts/sample", json={"providerId": before["id"]}, headers=SIDECAR
        )
        assert sample.status_code == 200
        after = client.get("/api/settings/tts", headers=SIDECAR).json()["providers"][0]
        assert after["status"]["state"] == "configured" and after["status"]["check"]["ok"] is True
        # A new key has not been heard yet.
        client.put(
            f"/api/settings/tts/providers/{before['id']}",
            json={"apiKey": "sk-qwen-other-9999"},
            headers=SIDECAR,
        )
        changed = client.get("/api/settings/tts", headers=SIDECAR).json()["providers"][0]
        assert changed["status"]["check"] is None



def test_voice_sample_does_not_credit_a_key_changed_during_playback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import asyncio

    with app_for(tmp_path) as client:
        setup(client)
        path = "/api/settings/tts"

        async def rotate(config, text):
            assert config.api_key == KEY
            updated = await asyncio.to_thread(
                client.put, f"{path}/providers/qwen",
                headers=SIDECAR, json={"apiKey": "changed-during-test"},
            )
            updated.raise_for_status()
            return wav()

        monkeypatch.setitem(
            tts_providers.PROVIDERS,
            "qwen",
            dataclasses.replace(tts_providers.PROVIDERS["qwen"], synthesize=rotate),
        )

        client.post(
            f"{path}/sample", headers=SIDECAR, json={"providerId": "qwen"},
        ).raise_for_status()
        [changed] = client.get(path, headers=SIDECAR).json()["providers"]
        assert changed["status"]["check"] is None


def test_bad_draft_voice_never_displaces_a_connected_saved_voice(
    tmp_path: Path, spoken, monkeypatch: pytest.MonkeyPatch,
) -> None:
    with app_for(tmp_path) as client:
        setup(client)
        url = "/api/settings/tts"
        sample = f"{url}/sample"
        payload = {"providerId": "qwen"}
        client.post(sample, headers=SIDECAR, json=payload).raise_for_status()

        def status():
            [provider] = client.get(url, headers=SIDECAR).json()["providers"]
            return provider["status"]

        saved = status()
        current_id = client.get(url, headers=SIDECAR).json()["providers"][0]["models"][0]["id"]
        assert saved["check"]["ok"]

        async def broken(config, text):
            raise TtsError("The sample was rejected.")

        monkeypatch.setitem(
            tts_providers.PROVIDERS,
            "qwen",
            dataclasses.replace(tts_providers.PROVIDERS["qwen"], synthesize=broken),
        )
        for draft in (
            {"model": "preview-only"},
            {"model": "preview-only", "models": ["preview-only"]},
            {"models": [current_id, "additional"]},
            {"apiKey": "replacement"},
        ):
            response = client.post(sample, headers=SIDECAR, json={**payload, **draft})
            assert response.status_code == 502, response.text
            assert status() == saved


def test_split_for_listening_starts_with_the_first_paragraph() -> None:
    first = ("First paragraph, long enough to stand alone. " * 4).strip()
    parts = split_for_listening(f"{first}\n\nShort.\n\nAlso short.", 500)
    assert parts[0] == first[:260].rsplit(" ", 1)[0] or parts[0] == first
    assert parts[-1] == "Short.\nAlso short."


def test_a_long_answer_is_handed_over_in_parts_and_kept_whole(tmp_path: Path, spoken) -> None:
    paragraph = "Paragraph says something fairly long about T cells. " * 5
    text = "\n\n".join(paragraph for _ in range(3))
    with app_for(tmp_path) as client:
        setup(client)
        session_id, message_id = answer(client, text)
        url = f"/api/sessions/{session_id}/messages/{message_id}/speech/begin"
        begun = client.post(url, headers=SIDECAR).json()
        assert begun["clip"] is None and begun["parts"] >= 3
        clip = finish_reading(client, url, begun)
        count = len(spoken)
        assert count == begun["parts"]
        missing = client.get(f"/api/speech/jobs/{begun['jobId']}/parts/99", headers=SIDECAR)
        assert missing.status_code == 404
        # Afterwards the whole answer is on disk and later listens just play it.
        again = client.post(url, headers=SIDECAR).json()
        assert again["clip"] == clip and len(spoken) == count
        # Read again: the kept recording is dropped and made anew.
        redo = client.post(f"{url}?fresh=true", headers=SIDECAR).json()
        assert redo["clip"] is None and redo["jobId"] != begun["jobId"]
        assert finish_reading(client, url, redo)["id"] != clip["id"]
        assert len(spoken) == 2 * count
        assert client.get("/api/settings/tts", headers=SIDECAR).json()["cache"]["clips"] == 1


def test_qwen_speaks_through_the_synthesizer_address_with_the_documented_body(
    monkeypatch,
) -> None:
    import asyncio

    import httpx

    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if request.method == "POST":
            return httpx.Response(200, json={"output": {"audio": {"url": "https://audio.example/a.wav"}}})
        return httpx.Response(200, content=b"RIFF-wav")

    real = httpx.AsyncClient
    monkeypatch.setattr(
        tts_providers.httpx,
        "AsyncClient",
        lambda **kwargs: real(transport=httpx.MockTransport(handler), **kwargs),
    )
    config = tts_providers.ProviderConfig(
        base_url="https://maas.qianwenaiapi.com/compatible-mode/v1",
        api_key=KEY,
        model="qwen-audio-3.1-tts-flash",
        options={"voice": "longanhuan_v3.6"},
    )
    audio = asyncio.run(tts_providers._qwen_synthesize(config, "你好"))
    assert audio == b"RIFF-wav"
    post = seen[0]
    assert str(post.url) == "https://maas.qianwenaiapi.com/api/v1/services/audio/tts/SpeechSynthesizer"
    assert post.headers["authorization"] == f"Bearer {KEY}"
    assert json.loads(post.content) == {
        "model": "qwen-audio-3.1-tts-flash",
        "input": {
            "text": "你好",
            "voice": "longanhuan_v3.6",
            "format": "wav",
            "sample_rate": 24000,
        },
    }


def test_voice_keys_follow_origin_across_accounts_and_then_transcription() -> None:
    first = {"kind": "qwen", "id": "first", "name": "West", "apiKey": KEY,
             "baseUrl": "https://west.example/compatible-mode/v1"}
    east = "https://east.example"
    second = {**first, "apiKey": "east-key", "baseUrl": f"{east}:443/api/v1", "id": "second"}
    speech = {**first, "id": "stt", "name": "Lectures", "apiKey": "speech", "baseUrl": east}
    models = model_registry.Registry([first, second], {}, False)
    transcription = speech_registry.Registry([speech], {}, True)
    [initial] = tts_service.providers_in_use({}, models, transcription)
    assert initial["baseUrl"] == "https://west.example"
    assert tts_service.key_for(initial, models, transcription) == (KEY, True)
    regional = {**initial, "baseUrl": f"{east}/v1/tts"}
    assert tts_service.key_for(regional, models, transcription) == ("east-key", True)
    assert tts_service.key_for({**regional, "apiKey": "direct"}, models) == ("direct", False)
    for url in ("https://other.example", f"{east}:8443", "http://east.example", "https://u@h"):
        draft = {**regional, "baseUrl": url}
        assert tts_service.key_details(draft, models, transcription) == (None, "none", None)
    models.providers.pop()
    assert tts_service.key_details(regional, models, transcription) == (
        "speech", "environment",
        {"area": "transcription", "providerId": "stt", "providerName": "Lectures"},
    )


def test_saved_and_borrowed_voice_keys_never_follow_an_edited_origin(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def unexpected(*args):
        pytest.fail("A changed origin must supply its own credential before synthesis.")

    monkeypatch.setitem(
        tts_providers.PROVIDERS, "qwen",
        dataclasses.replace(tts_providers.PROVIDERS["qwen"], synthesize=unexpected),
    )
    with app_for(tmp_path) as client:
        path = "/api/settings/tts"
        client.post(
            "/api/settings/speech/providers", headers=SIDECAR,
            json={"kind": "qwen", "name": "Lectures", "apiKey": KEY},
        ).raise_for_status()
        [voice] = client.get(path, headers=SIDECAR).json()["providers"]
        assert voice["sharedFrom"] == {
            "area": "transcription", "providerId": "qwen", "providerName": "Lectures",
        }
        assert voice["keyShared"] and not voice["keySet"]
        assert KEY not in json.dumps(voice)
        sample = {
            "providerId": "qwen", "baseUrl": "https://elsewhere.example",
            "model": "qwen-audio-3.1-tts-flash",
        }
        for own in (False, True):
            if own:
                [voice] = setup(client)["providers"]
                assert voice["keySource"] == "saved" and voice["sharedFrom"] is None
            refused = client.post(f"{path}/sample", headers=SIDECAR, json=sample)
            assert refused.status_code == 422 and KEY not in refused.text
        saved = client.put(
            f"{path}/providers/qwen", headers=SIDECAR, json={"baseUrl": sample["baseUrl"]}
        ).raise_for_status().json()
        [changed] = saved["providers"]
        assert changed["sharedFrom"] is None and changed["keySource"] == "none"
        assert not changed["keySet"] and not changed["keyShared"]
        assert KEY not in json.dumps(saved)
