import asyncio
import json
import os
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path
from threading import Event, local
from unittest.mock import Mock

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import event
from sqlalchemy.exc import OperationalError

from gunther import model_registry, service_settings, speech_registry, tts_service, web_capture
from gunther.config import Settings
from gunther.main import create_app
from gunther.mobile_gateway_runtime import MobileGatewayRuntime
from gunther.pairing_exchange_guard import PairingExchangeGuard
from gunther.provider_settings import provider_fingerprint
from gunther.service_settings import ServiceField, ServiceSettingsError, ServiceSettingsStore

SIDECAR_TOKEN = "sidecar-token-with-at-least-256-bits-000000000000000000000000"
SIDECAR = {"X-Gunther-Token": SIDECAR_TOKEN}
KEY = "sk-test-0000000000001234"
RELAY_TOKEN = "relay-token-for-tests-12345678"
RELAY_ORIGIN = "https://relay.example.net"
RELAY_DISABLED = {
    "enabled": False, "url": None, "publicUrl": None, "tokenSet": False, "error": None,
}
INVALID_RELAY = "Saved relay settings are invalid. Re-enter or clear them in Settings → Devices."
UNREADABLE_SETTINGS = (
    "Saved relay settings could not be read. "
    "Re-enter or clear relay settings in Settings → Devices."
)


def test_relay_settings_persist_separately_and_keep_the_token_private(tmp_path: Path) -> None:
    path = tmp_path / "service-settings.json"
    store = ServiceSettingsStore(path)
    notifications = []
    store.subscribe(lambda: notifications.append(store.relay_public()))
    assert store.relay() is None
    assert store.relay_public() == RELAY_DISABLED

    public = store.save_relay(
        url="https://RELAY.Example.NET.:443/", token=RELAY_TOKEN,
        public_url="https://Bücher.EXAMPLE.net:8443/",
    )
    assert public == {
        "enabled": True, "url": RELAY_ORIGIN,
        "publicUrl": "https://xn--bcher-kva.example.net:8443", "tokenSet": True, "error": None,
    }
    assert RELAY_TOKEN[-4:] not in json.dumps(public)
    assert notifications == [public]
    assert store.values() == {}
    stored = json.loads(path.read_text())
    assert stored["values"] == {}
    assert stored["relay"] == {
        "url": RELAY_ORIGIN, "token": RELAY_TOKEN, "publicUrl": public["publicUrl"],
    }
    if os.name != "nt":
        assert path.stat().st_mode & 0o777 == 0o600

    reopened = ServiceSettingsStore(path)
    assert reopened.relay_public() == public
    loaded = reopened.relay()
    assert loaded == stored["relay"]
    loaded["token"] = "modified copy"
    assert reopened.relay() == stored["relay"]


def test_relay_token_reuse_requires_the_same_normalized_origin(tmp_path: Path) -> None:
    path = tmp_path / "service-settings.json"
    store = ServiceSettingsStore(path)
    store.save_relay(url=RELAY_ORIGIN, token=RELAY_TOKEN)
    store = ServiceSettingsStore(path)
    public = store.save_relay(
        url="https://Relay.Example.NET:443/", token="", public_url="https://phone.example.net",
    )
    assert public["tokenSet"]
    original = store.relay()
    assert original["token"] == RELAY_TOKEN

    for changed_origin in ("https://other.example.net", "https://relay.example.net:8443"):
        with pytest.raises(
            ServiceSettingsError, match="Enter the relay token for this server address"
        ):
            store.save_relay(url=changed_origin)
        assert store.relay() == original
    store.save_relay(url="https://other.example.net", token="a-different-relay-token")
    assert store.relay() == {
        "url": "https://other.example.net", "token": "a-different-relay-token", "publicUrl": None,
    }


def test_relay_token_reuse_distinguishes_nontransitional_idna_origins(tmp_path: Path) -> None:
    path = tmp_path / "service-settings.json"
    store = ServiceSettingsStore(path)
    public = store.save_relay(url="https://faß.example", token=RELAY_TOKEN)
    assert public["url"] == "https://xn--fa-hia.example"
    store = ServiceSettingsStore(path)
    assert store.save_relay(url="https://XN--FA-HIA.example:443/") == public
    with pytest.raises(ServiceSettingsError, match="Enter the relay token for this server address"):
        store.save_relay(url="https://fass.example")
    assert store.relay()["token"] == RELAY_TOKEN


@pytest.mark.parametrize(
    ("url", "canonical"),
    [
        ("https://ΟΣ-1.example", "https://xn---1-ibcq.example"),
        ("https://relay.ΕΛΛΑΣ", "https://relay.xn--mxahsa5b"),
    ],
)
def test_relay_token_reuse_matches_original_case_idna(
    tmp_path: Path, url: str, canonical: str,
) -> None:
    path = tmp_path / "service-settings.json"
    store = ServiceSettingsStore(path)
    public = store.save_relay(url=url, token=RELAY_TOKEN)
    assert public["url"] == canonical

    reopened = ServiceSettingsStore(path)
    before = path.read_bytes()
    notifications = []
    reopened.subscribe(lambda: notifications.append(reopened.relay_public()))
    reopened.validate_relay(url=canonical)
    with pytest.raises(ServiceSettingsError, match="Enter the relay token for this server address"):
        reopened.validate_relay(url=url.lower())
    assert reopened.relay_public() == public
    assert notifications == []
    assert path.read_bytes() == before

    assert reopened.save_relay(url=canonical) == public
    assert reopened.relay()["token"] == RELAY_TOKEN


@pytest.mark.parametrize(
    ("url", "public_url", "field", "message"),
    [
        (
            "https://Relay.EXAMPLE.net:443/", RELAY_ORIGIN, "publicUrl",
            "Public phone URL must differ from the relay server address",
        ),
        (
            "https://relay.example.net:6100", None, "url",
            "Relay control URL cannot use the default phone port 6100 "
            "without a separate public phone URL",
        ),
    ],
    ids=["same-origin", "default-phone-port"],
)
def test_relay_control_and_phone_origins_must_differ(
    tmp_path: Path, url: str, public_url: str | None, field: str, message: str,
) -> None:
    path = tmp_path / "service-settings.json"
    store = ServiceSettingsStore(path)
    with pytest.raises(ServiceSettingsError, match=message) as error:
        store.save_relay(url=url, token=RELAY_TOKEN, public_url=public_url)
    assert error.value.field == field
    assert not path.exists()


@pytest.mark.parametrize("url", [None, " \t"])
def test_clearing_relay_updates_disk_and_public_status(tmp_path: Path, url: str | None) -> None:
    path = tmp_path / "service-settings.json"
    store = ServiceSettingsStore(path)
    store.save_relay(url=RELAY_ORIGIN, token=RELAY_TOKEN)
    assert store.save_relay(url=url) == RELAY_DISABLED
    assert store.relay() is None
    assert json.loads(path.read_text())["relay"] is None
    assert ServiceSettingsStore(path).relay_public() == RELAY_DISABLED


@pytest.mark.parametrize(
    "url",
    [
        "http://relay.example.net", "https://localhost", "https://relay.localhost",
        "https://127.0.0.1", "https://0x7f.0x1", "https://[::1]", "https://*.example.net",
        "https://relay_name.example.net", "https://relay.example.net/path",
        "https://relay.example.net?q=1", "https://relay.example.net?", "https://relay.example.net#",
        "https://user@relay.example.net", "https://relay.example.net:",
        "https://relay.example.net:0", "https://relay.example.net:65536",
        "https://relay.example\n.net", "\nhttps://relay.example.net",
        "https://relay.example.net\r\n", "https://[v1.relay.example.net]",
    ],
)
def test_relay_origins_validate_both_fields(tmp_path: Path, url: str) -> None:
    path = tmp_path / "service-settings.json"
    store = ServiceSettingsStore(path)
    with pytest.raises(ServiceSettingsError, match="Relay server address must be an HTTPS origin"):
        store.save_relay(url=url, token=RELAY_TOKEN)
    with pytest.raises(
        ServiceSettingsError, match="Public gateway address must be an HTTPS origin"
    ):
        store.save_relay(url=RELAY_ORIGIN, token=RELAY_TOKEN, public_url=url)
    assert store.relay() is None
    assert not path.exists()


@pytest.mark.parametrize(
    "token",
    ["too-short", "x" * 513, RELAY_TOKEN + " ", RELAY_TOKEN + "\0"],
    ids=["too-short", "too-long", "whitespace", "nul"],
)
def test_relay_rejects_invalid_tokens(tmp_path: Path, token: str) -> None:
    path = tmp_path / "service-settings.json"
    store = ServiceSettingsStore(path)
    with pytest.raises(ServiceSettingsError, match="16 to 512 characters"):
        store.save_relay(url=RELAY_ORIGIN, token=token)
    assert not path.exists()


@pytest.mark.parametrize(
    "relay",
    [RELAY_TOKEN, {"url": f"https://{RELAY_TOKEN}@relay.example.net"}, {"url": " "}],
    ids=["wrong-type", "invalid-origin", "blank-origin"],
)
def test_invalid_saved_relay_stays_blocked_and_keeps_values_private(
    tmp_path: Path, caplog, relay: object,
) -> None:
    path = tmp_path / "service-settings.json"
    path.write_text(json.dumps({"relay": relay}))
    store = ServiceSettingsStore(path)
    public = {**RELAY_DISABLED, "error": INVALID_RELAY}
    assert store.relay() is None
    assert store.relay_error() == INVALID_RELAY
    assert store.relay_public() == public
    assert "Saved relay settings could not be used" in caplog.text
    assert RELAY_TOKEN not in caplog.text

    store.save_developer(traces=True)
    assert json.loads(path.read_text())["relay"] == relay
    assert ServiceSettingsStore(path).relay_public() == public


@pytest.mark.parametrize("url", [RELAY_ORIGIN, None], ids=["replace", "clear"])
def test_successful_save_clears_blocked_relay_state(tmp_path: Path, url: str | None) -> None:
    path = tmp_path / "service-settings.json"
    path.write_text(json.dumps({"relay": {"url": RELAY_ORIGIN}}))
    store = ServiceSettingsStore(path)
    assert store.relay_error() == INVALID_RELAY

    saved = store.save_relay(url=url, token=RELAY_TOKEN)
    assert saved["error"] is None
    assert store.relay_error() is None
    assert saved["enabled"] == (url is not None)
    assert ServiceSettingsStore(path).relay_public() == saved


def test_failed_relay_write_leaves_disk_memory_and_listeners_unchanged(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    path = tmp_path / "service-settings.json"
    store = ServiceSettingsStore(path)
    before_public = store.save_relay(url=RELAY_ORIGIN, token=RELAY_TOKEN)
    before = path.read_bytes()
    notifications = []
    store.subscribe(lambda: notifications.append(store.relay_public()))

    def fail_replace(*_args):
        raise OSError("Disk is full")

    with monkeypatch.context() as patch:
        patch.setattr(service_settings.os, "replace", fail_replace)
        with pytest.raises(OSError, match="Disk is full"):
            store.save_relay(url=None)

    assert path.read_bytes() == before
    assert store.relay_public() == before_public
    assert store.relay()["token"] == RELAY_TOKEN
    assert notifications == []
    assert list(tmp_path.glob(".service-settings.*")) == []


@pytest.mark.parametrize("kind", ["models", "speech", "tts"])
def test_failed_provider_save_keeps_effective_settings(tmp_path, monkeypatch, kind):
    path = tmp_path / "service-settings.json"
    original = {"llm_api_key": KEY, "stt_api_key": "existing-transcription-key"}
    path.write_text(json.dumps({"values": original}))
    store = ServiceSettingsStore(path)
    read = getattr(store, kind)
    changes = {"providers": [], "roles": {}}

    def save():
        if kind == "speech":
            store.mutate_speech_providers(
                lambda providers: providers.clear(),
                fallback_providers=[{"id": "local", "models": []}], fallback_roles={},
            )
        elif kind == "models":
            store.mutate_model_providers(
                lambda providers, roles: roles.clear(),
                fallback_providers=[], fallback_roles=model_registry.default_roles([]),
            )
        else:
            store.mutate_tts_providers(lambda _: changes)

    before = read()
    notifications = []
    store.subscribe(lambda: notifications.append(read()))

    def fail_write(_changes):
        raise OSError("disk full")

    with monkeypatch.context() as patch:
        patch.setattr(store, "_write", fail_write)
        with pytest.raises(OSError, match="disk full"):
            save()

    assert read() == before
    assert store.values() == original
    assert json.loads(path.read_text()) == {"values": original}
    assert notifications == []

    save()
    expected = changes if kind == "tts" else ([], {})
    assert notifications == [expected]
    assert getattr(ServiceSettingsStore(path), kind)() == expected


def test_failed_provider_check_preserves_the_saved_probe_and_the_matching_draft(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    path = tmp_path / "service-settings.json"
    store = ServiceSettingsStore(path)
    provider = model_registry.clean_provider({
        "kind": "compatible", "baseUrl": "https://models.example.net", "apiKey": KEY,
        "models": ["reader"],
    })
    store.save_models([provider])
    provider_id = provider["id"]
    saved_id = provider_fingerprint(provider, KEY)
    saved = {
        "ok": True, "message": "Saved", "warning": None, "fingerprint": saved_id,
        "toolProbe": {"ok": True, "modelId": "reader", "wireApi": "chat"},
    }
    store.record_provider_check("provider", provider_id, saved)
    previous = store.provider_check("provider", provider_id, saved_id)
    assert previous and previous["toolProbe"] == saved["toolProbe"]

    edited = {**provider, "apiKey": "edited-key"}
    draft_id = provider_fingerprint(edited, edited["apiKey"])
    draft = {**saved, "fingerprint": draft_id, "message": "Draft"}
    store.record_provider_check("provider", provider_id, draft, current=lambda: saved_id)
    before = path.read_bytes()
    notifications = []
    store.subscribe(
        lambda: notifications.append("settings"),
        reconnect_models=lambda: notifications.append("models"),
    )

    def fail_publish(_path, content):
        candidate = json.loads(content)["checks"][f"provider:{provider_id}"]
        assert candidate["toolProbe"]["ok"] is False
        raise OSError("Disk full")

    with monkeypatch.context() as patch:
        patch.setattr(service_settings, "_publish_settings_file", fail_publish)
        store.record_provider_check(
            "provider", provider_id, {**draft, "ok": False, "toolProbe": {"ok": False}},
            current=lambda: draft_id,
        )

    assert notifications == []
    assert path.read_bytes() == before
    assert store.provider_check("provider", provider_id, saved_id) == previous
    assert store.provider_check("provider", provider_id, draft_id) is None
    store.save_developer(traces=True)
    assert json.loads(path.read_bytes())["checks"] == json.loads(before)["checks"]
    # The next matching edit can still promote the original draft.
    store.save_models([edited])
    promoted = store.provider_check("provider", provider_id, draft_id)
    assert promoted and promoted["message"] == "Draft"
    assert promoted["toolProbe"] == draft["toolProbe"]


def test_failed_service_check_only_returns_the_transient_result(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    path = tmp_path / "service-settings.json"
    store = ServiceSettingsStore(path)
    base = settings_for(tmp_path, tavily_api_key=KEY)
    service = service_settings.SERVICE_BY_ID["web_search"]
    saved = store.record_check(service, base, service_settings.CheckResult(True, "Connected"))
    before = path.read_bytes()
    notifications = []
    store.subscribe(
        lambda: notifications.append("settings"),
        reconnect_models=lambda: notifications.append("models"),
    )

    def fail_write(_changes=None):
        raise OSError("Disk full")

    with monkeypatch.context() as patch:
        patch.setattr(store, "_write", fail_write)
        failed = store.record_check(service, base, service_settings.CheckResult(False, "Offline"))

    assert failed["ok"] is False and failed["checkedAt"]
    assert notifications == []
    assert path.read_bytes() == before
    assert store.last_check(service, base) == saved
    store.save_developer(traces=True)
    assert ServiceSettingsStore(path).last_check(service, base) == saved


def test_saved_developer_settings_load_with_retired_output_preferences(tmp_path: Path) -> None:
    path = tmp_path / "service-settings.json"
    path.write_text(json.dumps({
        "developer": {"output_method": "skills", "output_skills": False, "traces": False},
    }))
    store = ServiceSettingsStore(path)
    assert store.developer() == {"traces": False}
    store.save_developer(traces=True)
    assert ServiceSettingsStore(path).developer() == {"traces": True}
    assert json.loads(path.read_text())["developer"] == {"traces": True}


def settings_for(tmp_path: Path, **overrides: object) -> Settings:
    values: dict[str, object] = {
        "database_url": f"sqlite+pysqlite:///{tmp_path / 'gunther.sqlite'}",
        "assets_dir": tmp_path / "assets",
        "recordings_dir": tmp_path / "recordings",
        "deepseek_api_key": None,
        "tavily_api_key": None,
        "stt_provider": "auto",
        "auth_token": SIDECAR_TOKEN,
        "service_settings_file": tmp_path / "service-settings.json",
        **overrides,
    }
    return Settings(**values)


@pytest.mark.parametrize(
    "body",
    [
        json.dumps({"url": RELAY_ORIGIN, "token": {"value": RELAY_TOKEN}}),
        f'{{"token":"{RELAY_TOKEN}"',
        json.dumps({"url": f"https://{RELAY_TOKEN}@relay.example.net", "token": RELAY_TOKEN}),
    ],
    ids=["invalid-token-type", "malformed-json", "credentials-in-address"],
)
def test_relay_api_validation_errors_do_not_echo_secrets(tmp_path: Path, caplog, body: str) -> None:
    with TestClient(create_app(settings_for(tmp_path))) as client:
        response = client.put(
            "/api/mobile-gateway/relay", headers={**SIDECAR, "Content-Type": "application/json"},
            content=body,
        )
    assert response.status_code == 422
    assert RELAY_TOKEN not in response.text
    assert RELAY_TOKEN not in caplog.text
    assert not (tmp_path / "service-settings.json").exists()


def test_relay_api_closes_pairing_windows_even_if_refresh_reloads_them(tmp_path: Path) -> None:
    guard = PairingExchangeGuard()
    runtime = MobileGatewayRuntime(enabled=True)
    app = create_app(
        settings_for(tmp_path), mobile_gateway=runtime, pairing_exchange_guard=guard,
        background_tasks=False,
    )

    def refresh():
        assert not guard.has_open_window()
        guard.sync_active_sessions(app.state.device_auth.active_pairing_windows())
        assert not guard.has_open_window()
        return runtime.snapshot()

    runtime.set_refresher(refresh)
    path = "/api/mobile-gateway/relay"
    with TestClient(app) as client:
        client.post("/api/pairing/sessions", headers=SIDECAR, json={}).raise_for_status()
        invalid = client.put(path, headers=SIDECAR, json={"url": RELAY_ORIGIN})
        assert invalid.status_code == 422
        assert guard.has_open_window()

        saved = client.put(path, headers=SIDECAR, json={"url": RELAY_ORIGIN, "token": RELAY_TOKEN})
        assert saved.status_code == 200
        assert saved.json()["error"] is None
        assert not guard.has_open_window()
        assert client.post("/api/pairing/exchange", json={}).status_code == 410

        client.post("/api/pairing/sessions", headers=SIDECAR, json={}).raise_for_status()
        assert client.delete(path, headers=SIDECAR).json() == RELAY_DISABLED
        assert not guard.has_open_window()


def test_database_commit_failure_preserves_previous_relay_binding(tmp_path: Path) -> None:
    settings = settings_for(tmp_path)
    store = ServiceSettingsStore(settings.service_settings_file)
    before = store.save_relay(url=RELAY_ORIGIN, token=RELAY_TOKEN)
    saved_bytes = settings.service_settings_file.read_bytes()
    guard = PairingExchangeGuard()
    runtime = MobileGatewayRuntime(enabled=True)
    runtime.set_refresher(lambda: pytest.fail("A failed relay save must leave the gateway alone"))
    app = create_app(
        settings, mobile_gateway=runtime, service_settings=store, pairing_exchange_guard=guard,
        background_tasks=False,
    )
    engine = app.state.device_auth.sessions.kw["bind"]

    def refuse_commit(_connection):
        assert store.relay_public() == before
        raise OperationalError(None, None, sqlite3.OperationalError("simulated commit failure"))

    with TestClient(app) as client:
        client.post("/api/pairing/sessions", headers=SIDECAR, json={}).raise_for_status()
        windows = app.state.device_auth.active_pairing_windows()
        event.listen(engine, "commit", refuse_commit)
        try:
            rejected = client.put(
                "/api/mobile-gateway/relay", headers=SIDECAR,
                json={"url": "https://new.example.net", "token": RELAY_TOKEN},
            )
        finally:
            event.remove(engine, "commit", refuse_commit)

        assert rejected.status_code == 503
        assert rejected.json()["detail"] == "Existing pairing sessions could not be invalidated"
        assert store.relay_public() == before
        assert settings.service_settings_file.read_bytes() == saved_bytes
        assert guard.has_open_window()
        assert app.state.device_auth.active_pairing_windows() == windows


def test_relay_save_serializes_with_pairing_issuance(tmp_path: Path, monkeypatch) -> None:
    guard = PairingExchangeGuard()
    app = create_app(settings_for(tmp_path), pairing_exchange_guard=guard, background_tasks=False)
    auth = app.state.device_auth
    row_committed = Event()
    finish_issuance = Event()
    save_waiting = Event()
    worker = local()
    transaction = guard.window_transaction
    create_pairing = auth.create_pairing_session
    open_window = guard.open_window

    @contextmanager
    def observe_transaction():
        if row_committed.is_set():
            save_waiting.set()
        with transaction():
            worker.in_transaction = True
            try:
                yield
            finally:
                worker.in_transaction = False

    def pause_after_insert(*args):
        assert getattr(worker, "in_transaction", False)
        pairing = create_pairing(*args)
        row_committed.set()
        assert finish_issuance.wait(timeout=5)
        return pairing

    def check_window_opened_in_transaction(*args):
        assert getattr(worker, "in_transaction", False)
        return open_window(*args)

    monkeypatch.setattr(guard, "window_transaction", observe_transaction)
    monkeypatch.setattr(auth, "create_pairing_session", pause_after_insert)
    monkeypatch.setattr(guard, "open_window", check_window_opened_in_transaction)

    with TestClient(app) as client, ThreadPoolExecutor(max_workers=2) as workers:
        issued = workers.submit(client.post, "/api/pairing/sessions", headers=SIDECAR, json={})
        try:
            assert row_committed.wait(timeout=5)
            saved = workers.submit(
                client.put, "/api/mobile-gateway/relay", headers=SIDECAR,
                json={"url": RELAY_ORIGIN, "token": RELAY_TOKEN},
            )
            assert save_waiting.wait(timeout=5)
        finally:
            finish_issuance.set()
        assert issued.result(timeout=5).status_code == 201
        assert saved.result(timeout=5).status_code == 200

    assert not guard.has_open_window()
    assert auth.active_pairing_windows() == []


def services(client: TestClient) -> dict[str, dict]:
    response = client.get("/api/settings/services", headers=SIDECAR)
    assert response.status_code == 200
    return {service["id"]: service for service in response.json()["services"]}


def field(service: dict, key: str) -> dict:
    return next(item for item in service["fields"] if item["key"] == key)


@pytest.fixture
def fake_api(monkeypatch: pytest.MonkeyPatch):
    """Answer connection tests without the network: returns the requests seen."""

    seen: list[httpx.Request] = []
    answer = {"status": 200, "models": ["deepseek-v4-flash", "gpt-5.6"]}
    real_client = httpx.AsyncClient

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if answer["status"] != 200:
            return httpx.Response(answer["status"], json={"error": "no"})
        if request.url.path == "/usage":
            return httpx.Response(200, json={"key": {"usage": 3, "limit": 1000}})
        return httpx.Response(200, json={"data": [{"id": model} for model in answer["models"]]})

    monkeypatch.setattr(
        service_settings.httpx,
        "AsyncClient",
        lambda **kwargs: real_client(transport=httpx.MockTransport(handler), **kwargs),
    )
    return seen, answer


def test_services_are_described_without_their_secrets(tmp_path: Path) -> None:
    with TestClient(create_app(settings_for(tmp_path, tavily_api_key=KEY))) as client:
        listed = services(client)
    key = field(listed["web_search"], "tavily_api_key")
    assert key["value"] is None and key["isSet"] is True and key["hint"] == "1234"
    assert key["source"] == "environment"
    assert listed["web_search"]["status"]["state"] == "configured"
    assert listed["summaries"]["status"] == {
        "state": "not_configured",
        "summary": "Needs a model: set one up under Models.",
        "checkedAt": None,
        "check": None,
    }
    assert "transcription" not in listed
    assert "openai" not in listed


@pytest.mark.parametrize("host", [
    "localhost", "127.0.0.1", "127.255.255.254", "[::1]", "10.0.0.1", "172.16.0.1",
    "172.31.255.254", "192.168.1.1", "100.64.0.1", "100.127.255.254", "[fc00::1]", "[fdff::1]",
])
def test_bridge_http_accepts_explicit_local_destinations(host: str) -> None:
    url = f"http://{host}:1200/feeds"
    assert service_settings.normalize_feed_bridge_url(url + "/") == url


@pytest.mark.parametrize("host", [
    "public.example", "100.63.255.255", "100.128.0.1", "172.15.255.255", "172.32.0.1",
    "169.254.1.1", "192.0.2.1", "198.18.0.1", "240.0.0.1", "[fe80::1]", "[2001:3::1]",
])
def test_bridge_http_rejects_hosts_outside_local_ranges(host: str) -> None:
    with pytest.raises(ValueError, match="HTTPS"):
        service_settings.normalize_feed_bridge_url(f"http://{host}")


@pytest.mark.parametrize("host", [
    "0.0.0.1", "0.0.0.1.", "[::7f00:1]", "[::ffff:0:a9fe:a9fe]", "255.255.255.255",
    "[100::1]", "169.254.169.254", "224.0.0.1", "[fe80::1]", "...",
])
def test_https_bridge_rejects_nonlocal_nonpublic_literals_and_empty_hosts(host: str) -> None:
    with pytest.raises(ValueError):
        service_settings.normalize_feed_bridge_url(f"https://{host}:1200")


@pytest.mark.parametrize(("url", "expected"), [
    ("http://localhost.:1200/", "http://localhost:1200"),
    ("http://127.0.0.1.:9000/path/", "http://127.0.0.1:9000/path"),
    ("https://Bücher.example.org./feeds/", "https://xn--bcher-kva.example.org/feeds"),
    ("https://8.8.8.8/", "https://8.8.8.8"),
])
def test_bridge_normalizes_hosts_before_selecting_local_or_public_policy(
    url: str, expected: str,
) -> None:
    assert service_settings.normalize_feed_bridge_url(url) == expected


@pytest.mark.parametrize("path", [
    "/a/./b", "/a/..", "/a//b", "//", "/a/%2e%2E/b", "/a/..;x/b", "/a%2fb", "/a%5Cb",
    "/a/%252e%252e/b",
])
def test_invalid_bridge_mount_cannot_discard_a_bound_key(path: str) -> None:
    store = ServiceSettingsStore(None)
    url = "https://bridge.example.org"
    saved = {"feed_bridge_url": url, "feed_bridge_access_key": KEY}
    store.update(saved)
    with pytest.raises(ServiceSettingsError, match="path"):
        store.update({"feed_bridge_url": url + path})
    assert store.values() == saved


@pytest.mark.parametrize("address", [
    "fec0::1", "feff::1", "::ffff:127.0.0.1", "64:ff9b::1", "64:ff9b:1::1", "2001::1", "2002::1",
])
def test_site_local_and_transition_ipv6_are_never_bridge_or_public_targets(address: str) -> None:
    for scheme in ("http", "https"):
        with pytest.raises(ValueError):
            service_settings.normalize_feed_bridge_url(f"{scheme}://[{address}]")
    with pytest.raises(web_capture.WebCaptureValidationError):
        web_capture._public_address(address)


def test_feed_bridge_is_unavailable_through_generic_services(tmp_path: Path, fake_api) -> None:
    seen, _ = fake_api
    route = "/api/settings/services/feeds_bridge"
    settings = settings_for(
        tmp_path, feed_bridge_url="https://bridge.example", feed_bridge_access_key=KEY,
    )
    with TestClient(create_app(settings)) as client:
        assert "feeds_bridge" not in services(client)
        payload = {"values": {"feed_bridge_url": "https://other.example"}}
        assert client.put(route, headers=SIDECAR, json=payload).status_code == 404
        assert client.post(route + "/test", headers=SIDECAR, json=payload).status_code == 404
        assert client.app.state.settings.feed_bridge_url == settings.feed_bridge_url
    assert not seen


def test_feed_bridge_key_requires_a_persisted_destination(tmp_path: Path) -> None:
    path = tmp_path / "service-settings.json"
    store = ServiceSettingsStore(path)
    message = "Set a bridge URL before saving an access key."
    with pytest.raises(ValueError, match=message):
        store.update({"feed_bridge_access_key": KEY})
    assert store.values() == {} and not path.exists()

    url = "https://bridge.example/rsshub"
    store.update({
        "feed_bridge_access_key": KEY, "feed_bridge_url": url + "/",
        "feed_bridge_radar_enabled": True,
    })
    saved = path.read_bytes()
    with pytest.raises(ValueError, match=message):
        store.update({"feed_bridge_url": "  ", "feed_bridge_access_key": KEY})
    assert path.read_bytes() == saved
    assert service_settings.FIELD_BY_KEY["feed_bridge_access_key"].kind == "secret"
    base = settings_for(tmp_path, feed_bridge_url="https://other.example")
    settings = ServiceSettingsStore(path).apply(base)
    assert settings.feed_bridge_url == url and settings.feed_bridge_radar_enabled
    assert settings.feed_bridge_access_key == KEY
    assert service_settings.secret_hint(settings.feed_bridge_access_key) == "1234"


def test_url_bound_secrets_follow_field_metadata(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    class ExtraSettings(Settings):
        server_url: str = ""
        server_key: str | None = None

    for spec in (
        ServiceField(
            "server_url", "Server URL", "url",
            normalize_url=service_settings.normalize_feed_bridge_url,
        ),
        ServiceField("server_key", "Server key", "secret", bound_to="server_url"),
    ):
        monkeypatch.setitem(service_settings.FIELD_BY_KEY, spec.key, spec)

    path = tmp_path / "service-settings.json"
    store = ServiceSettingsStore(path)
    base = ExtraSettings(server_url="https://base.example", server_key=KEY)
    with pytest.raises(ValueError, match="Set a URL"):
        store.update({"server_key": "unbound"})
    with pytest.raises(ServiceSettingsError, match="HTTPS"):
        store.update({"server_url": "http://public.example"})

    url = "https://saved.example"
    store.update({"server_key": "saved-key", "server_url": url + "/", "tavily_api_key": KEY})
    store = ServiceSettingsStore(path)
    assert store.apply(base, draft={"server_url": url}).server_key == "saved-key"
    change = {"server_url": "https://new.example"}
    assert store.apply(base, draft=change).server_key is None
    assert store.apply(base).server_key == "saved-key"
    store.update(change)
    assert "server_key" not in store.values()
    settings = ServiceSettingsStore(path).apply(base)
    assert settings.server_key is None
    assert settings.tavily_api_key == KEY


def test_cleared_bridge_key_stays_cleared_until_reset(tmp_path: Path) -> None:
    url = "https://bridge.example"
    base = settings_for(tmp_path, feed_bridge_url=url, feed_bridge_access_key=KEY)
    path = tmp_path / "service-settings.json"
    store = ServiceSettingsStore(path)
    store.update({"feed_bridge_url": url, "feed_bridge_access_key": ""})
    store = ServiceSettingsStore(path)
    assert store.apply(base).feed_bridge_access_key is None
    store.update({"feed_bridge_access_key": None})
    assert store.apply(base).feed_bridge_access_key == KEY


def test_bridge_saves_publish_to_all_apps_before_any_model_work(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings = settings_for(tmp_path)
    store = ServiceSettingsStore(settings.service_settings_file)
    desktop = create_app(settings, service_settings=store, background_tasks=False)
    gateway = create_app(
        settings, service_settings=store, allow_sidecar_auth=False, background_tasks=False,
    )
    with TestClient(desktop) as client, TestClient(gateway):
        states = (desktop.state, gateway.state)

        def fail_reconnect(*_args):
            assert all(state.settings.feed_bridge_access_key is None for state in states)
            assert all(state.settings.tavily_api_key == KEY for state in states)
            raise RuntimeError("model refresh failed")

        monkeypatch.setattr("gunther.main._connect_models", fail_reconnect)
        client.headers.update(SIDECAR)
        workspace = desktop.state.device_auth.workspace()
        client.headers["X-Gunther-Workspace-Id"] = workspace.workspace_id
        url = "https://bridge.example.org"
        response = client.put(
            "/api/feeds/bridge", json={"url": url, "accessKey": KEY, "radarEnabled": True},
        )
        assert response.raise_for_status().json()["hasAccessKey"]
        for state in states:
            assert state.settings.feed_bridge_url == url
            assert state.settings.feed_bridge_access_key == KEY
            assert state.settings.feed_bridge_radar_enabled

        # A mixed save still reconnects, but a failure cannot leave either app on the old key.
        with pytest.raises(RuntimeError, match="model refresh failed"):
            store.update({"feed_bridge_access_key": "", "tavily_api_key": KEY})
        reopened = ServiceSettingsStore(settings.service_settings_file)
        assert reopened.apply(settings) == desktop.state.settings


def test_bridge_clear_reaches_both_apps_during_gateway_reconnect(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings = settings_for(tmp_path)
    store = ServiceSettingsStore(settings.service_settings_file)
    store.update({"feed_bridge_url": "https://bridge.example.org", "feed_bridge_access_key": KEY})
    desktop = create_app(settings, service_settings=store, background_tasks=False)
    gateway = create_app(
        settings, service_settings=store, allow_sidecar_auth=False, background_tasks=False,
    )
    started, resume = Event(), Event()

    def pause_gateway(app, *_args):
        if app is gateway:
            started.set()
            assert resume.wait(timeout=10)

    with TestClient(desktop), TestClient(gateway), ThreadPoolExecutor(max_workers=2) as workers:
        monkeypatch.setattr("gunther.main._connect_models", pause_gateway)
        reconnect = workers.submit(store.update, {"tavily_api_key": KEY})
        try:
            assert started.wait(timeout=5)
            clear = workers.submit(store.update, {"feed_bridge_access_key": ""})
            clear.result(timeout=5)
            for app in (desktop, gateway):
                assert app.state.settings.feed_bridge_access_key is None
                assert app.state.settings.tavily_api_key == KEY
        finally:
            resume.set()
        reconnect.result(timeout=5)
        assert gateway.state.settings.feed_bridge_access_key is None


def test_disconnected_bridge_does_not_reactivate_an_environment_key(tmp_path: Path) -> None:
    url = "https://bridge.example"
    base = settings_for(tmp_path, feed_bridge_url=url, feed_bridge_access_key=KEY)
    path = "/api/feeds/bridge"
    with TestClient(create_app(base, background_tasks=False)) as client:
        client.headers.update(SIDECAR)
        workspace = client.app.state.device_auth.workspace()
        client.headers["X-Gunther-Workspace-Id"] = workspace.workspace_id
        assert client.get(path).raise_for_status().json()["hasAccessKey"]
        client.put(path, json={"url": ""}).raise_for_status()
        store = ServiceSettingsStore(base.service_settings_file)
        assert store.values()["feed_bridge_access_key"] is None
        assert store.apply(base, draft={"feed_bridge_url": url}).feed_bridge_access_key is None

        response = client.put(path, json={"url": url, "accessKey": "", "clearAccessKey": True})
        assert not response.raise_for_status().json()["hasAccessKey"]
        assert client.app.state.settings.feed_bridge_access_key is None

    store = ServiceSettingsStore(base.service_settings_file)
    store.update({"feed_bridge_url": "https://other.example"})
    store.update({"feed_bridge_url": url})
    assert store.apply(base).feed_bridge_access_key is None
    store.update({"feed_bridge_access_key": "replacement-key"})
    assert store.apply(base).feed_bridge_access_key == "replacement-key"


@pytest.mark.parametrize("saved_url", [None, "", "http://public.example"])
def test_unbound_saved_bridge_key_never_follows_an_environment_url(
    tmp_path: Path, saved_url: str | None
) -> None:
    path = tmp_path / "service-settings.json"
    values = {"feed_bridge_access_key": KEY}
    if saved_url is not None:
        values["feed_bridge_url"] = saved_url
    path.write_text(json.dumps({"values": values}), encoding="utf-8")
    store = ServiceSettingsStore(path)
    assert "feed_bridge_access_key" not in store.values()
    for url in ("https://first.example", "https://second.example"):
        base = settings_for(tmp_path, feed_bridge_url=url, feed_bridge_access_key=None)
        assert store.apply(base).feed_bridge_access_key is None
    store.update({"feed_bridge_radar_enabled": False})
    assert KEY not in path.read_text(encoding="utf-8")


def test_saving_applies_at_once_and_survives_a_restart(tmp_path: Path) -> None:
    settings = settings_for(tmp_path)
    with TestClient(create_app(settings)) as client:
        health = client.get("/api/health", headers=SIDECAR).json()
        assert health["webSearchMode"] == "not_configured"
        saved = client.put(
            "/api/settings/services/web_search",
            headers=SIDECAR,
            json={"values": {"tavily_api_key": f"  {KEY} ", "web_search_depth": "advanced"}},
        )
        assert saved.status_code == 200
        assert saved.json()["status"] == {
            "state": "configured",
            "summary": "Tavily · advanced search",
            "checkedAt": None,
            "check": None,
        }
        assert KEY not in saved.text
        assert client.get("/api/health", headers=SIDECAR).json()["webSearchMode"] == "tavily"
        assert client.app.state.settings.tavily_api_key == KEY

    stored = tmp_path / "service-settings.json"
    assert json.loads(stored.read_text())["values"]["web_search_depth"] == "advanced"
    if os.name != "nt":
        assert stored.stat().st_mode & 0o777 == 0o600

    with TestClient(create_app(settings)) as client:
        web = services(client)["web_search"]
        assert field(web, "web_search_depth")["value"] == "advanced"
        assert field(web, "web_search_depth")["source"] == "saved"
        assert client.get("/api/health", headers=SIDECAR).json()["webSearchMode"] == "tavily"

        # null goes back to the default; an empty key removes one set elsewhere.
        client.put(
            "/api/settings/services/web_search",
            headers=SIDECAR,
            json={"values": {"web_search_depth": None, "tavily_api_key": ""}},
        )
        web = services(client)["web_search"]
        assert field(web, "web_search_depth")["value"] == "basic"
        assert field(web, "tavily_api_key")["isSet"] is False
        health = client.get("/api/health", headers=SIDECAR).json()
        assert health["webSearchMode"] == "not_configured"


def test_a_failed_service_save_leaves_disk_memory_and_listeners_at_the_previous_value(
    tmp_path, monkeypatch,
):
    path = tmp_path / "service-settings.json"
    route = "/api/settings/services/web_search"
    with TestClient(create_app(settings_for(tmp_path))) as client:
        seeded = client.put(route, headers=SIDECAR, json={"values": {"tavily_api_key": KEY}})
        seeded.raise_for_status()
        store = client.app.state.service_settings
        previous_bytes = path.read_bytes()
        previous_values = store.values()
        notifications = []
        store.subscribe(lambda: notifications.append(store.values()))
        real_replace = os.replace

        def fail_replace(source, destination):
            if destination == path:
                assert store._values == previous_values
                assert json.loads(Path(source).read_text())["values"]["tavily_api_key"] is None
                raise OSError("Disk is full")
            return real_replace(source, destination)

        change = {"values": {"tavily_api_key": ""}}
        with monkeypatch.context() as patch:
            patch.setattr(service_settings.os, "replace", fail_replace)
            failed = client.put(route, headers=SIDECAR, json=change)
        assert failed.status_code == 503
        assert path.read_bytes() == previous_bytes
        assert store.values() == previous_values
        assert notifications == []
        assert field(services(client)["web_search"], "tavily_api_key")["hint"] == "1234"

        client.put(route, headers=SIDECAR, json=change).raise_for_status()
        assert notifications == [{"tavily_api_key": None}]
        assert json.loads(path.read_bytes())["values"] == notifications[0]


@pytest.mark.parametrize(
    ("service", "values", "message"),
    [
        ("web_search", {"tavily_api_key": "tvly two"}, "Tavily API key: Paste the key on its own"),
        ("web_search", {"web_search_max_results": 40}, "Use a number from 1 to 10"),
        ("summaries", {"ai_summary_images": "yes"}, "Turn it on or off"),
        ("web_search", {"stt_provider": "auto"}, "Unknown setting"),
        ("web_search", {"auth_token": "x"}, "Unknown setting"),
    ],
)
def test_values_that_cannot_work_are_refused(
    tmp_path: Path, service: str, values: dict, message: str
) -> None:
    with TestClient(create_app(settings_for(tmp_path))) as client:
        response = client.put(
            f"/api/settings/services/{service}", headers=SIDECAR, json={"values": values}
        )
    assert response.status_code == 422
    assert message in response.json()["detail"]
    assert not (tmp_path / "service-settings.json").exists()


def test_a_connection_test_uses_the_values_on_screen(tmp_path: Path, fake_api) -> None:
    seen, answer = fake_api
    with TestClient(create_app(settings_for(tmp_path))) as client:
        tested = client.post(
            "/api/settings/services/web_search/test",
            headers=SIDECAR,
            json={"values": {"tavily_api_key": KEY}},
        ).json()
        assert tested["ok"] is True
        assert tested["message"] == "Connected, and the key works. 3 searches used so far."
        assert str(seen[-1].url) == "https://api.tavily.com/usage"
        assert seen[-1].headers["authorization"] == f"Bearer {KEY}"
        # Testing saves nothing, and an unsaved draft's result does not mark the saved one.
        assert client.app.state.settings.tavily_api_key is None
        assert tested["service"]["status"]["state"] == "not_configured"

        client.put(
            "/api/settings/services/web_search",
            headers=SIDECAR,
            json={"values": {"tavily_api_key": KEY}},
        )
        answer["status"] = 401
        tested = client.post(
            "/api/settings/services/web_search/test", headers=SIDECAR, json={"values": {}}
        ).json()
        assert tested["ok"] is False
        assert tested["message"] == "Tavily did not accept the API key."
        assert tested["service"]["status"]["state"] == "error"
        assert tested["service"]["status"]["summary"] == tested["message"]

        # A new key retires the failed check.
        answer["status"] = 200
        client.put(
            "/api/settings/services/web_search",
            headers=SIDECAR,
            json={"values": {"tavily_api_key": "tvly-another-000000005678"}},
        )
        assert services(client)["web_search"]["status"]["state"] == "configured"


def test_testing_an_unsaved_web_search_key_preserves_the_saved_check(
    tmp_path: Path, fake_api, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, answer = fake_api
    route = "/api/settings/services/web_search"
    with TestClient(create_app(settings_for(tmp_path))) as client:
        client.put(
            route, headers=SIDECAR, json={"values": {"tavily_api_key": KEY}},
        ).raise_for_status()
        saved = client.post(f"{route}/test", headers=SIDECAR, json={"values": {}}).json()
        assert saved["ok"] is True
        status = saved["service"]["status"]
        assert status["check"]["ok"] is True

        answer["status"] = 401
        write = Mock()
        monkeypatch.setattr(client.app.state.service_settings, "_write", write)
        draft = client.post(
            f"{route}/test", headers=SIDECAR, json={"values": {"tavily_api_key": "draft-key"}},
        ).json()
        assert draft["ok"] is False and draft["checkedAt"]
        write.assert_not_called()
        assert draft["service"]["status"] == status
        assert services(client)["web_search"]["status"] == status


def test_slow_draft_check_finishing_after_a_new_key_is_saved_and_tested(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    started, resume = Event(), Event()

    async def check_key(key):
        if key == "draft-key":
            started.set()
            assert await asyncio.to_thread(resume.wait, 10)
            return False, "Draft failed."
        return True, "Connected."

    monkeypatch.setattr(service_settings, "check_tavily_key", check_key)
    route = "/api/settings/services/web_search"
    with TestClient(create_app(settings_for(tmp_path, tavily_api_key=KEY))) as client:
        with ThreadPoolExecutor(max_workers=1) as pool:
            pending = pool.submit(
                client.post, f"{route}/test", headers=SIDECAR,
                json={"values": {"tavily_api_key": "draft-key"}},
            )
            try:
                assert started.wait(10)
                client.put(
                    route, headers=SIDECAR, json={"values": {"tavily_api_key": "new-key"}},
                ).raise_for_status()
                saved = client.post(f"{route}/test", headers=SIDECAR, json={"values": {}}).json()
                assert saved["ok"] is True
            finally:
                resume.set()
            late = pending.result().json()
        assert late["ok"] is False and late["checkedAt"]
        assert late["service"]["status"] == saved["service"]["status"]
        assert services(client)["web_search"]["status"] == saved["service"]["status"]


def test_a_service_that_cannot_be_tested_says_so(tmp_path: Path) -> None:
    with TestClient(create_app(settings_for(tmp_path))) as client:
        assert (
            client.post(
                "/api/settings/services/summaries/test", headers=SIDECAR, json={"values": {}}
            ).status_code
            == 409
        )


def test_a_paired_phone_cannot_read_or_change_service_settings(tmp_path: Path) -> None:
    settings = settings_for(tmp_path)
    store = ServiceSettingsStore(settings.service_settings_file)
    guard = PairingExchangeGuard()
    sidecar_app = create_app(settings, service_settings=store, pairing_exchange_guard=guard)
    gateway_app = create_app(
        settings,
        allow_sidecar_auth=False,
        mobile_gateway=MobileGatewayRuntime(enabled=False),
        service_settings=store,
        pairing_exchange_guard=guard,
    )
    with TestClient(sidecar_app) as sidecar, TestClient(gateway_app) as gateway:
        pairing = sidecar.post(
            "/api/pairing/sessions", headers=SIDECAR, json={"scopes": ["api:access"]}
        ).json()
        token = gateway.post(
            "/api/pairing/exchange",
            json={
                "pairingId": pairing["pairingId"],
                "pairingCode": pairing["pairingCode"],
                "deviceName": "Phone",
                "platform": "ios",
            },
        ).json()["accessToken"]
        phone = {"Authorization": f"Bearer {token}"}
        assert gateway.get("/api/settings/services", headers=phone).status_code == 403
        assert (
            gateway.put(
                "/api/settings/services/web_search", headers=phone, json={"values": {}}
            ).status_code
            == 403
        )

        # A change saved on the desktop reaches the phone's app too.
        sidecar.put(
            "/api/settings/services/web_search",
            headers=SIDECAR,
            json={"values": {"tavily_api_key": KEY}},
        )
        assert gateway.app.state.settings.tavily_api_key == KEY


@pytest.mark.parametrize(
    ("problem", "repair_url"),
    [
        ("truncated", RELAY_ORIGIN),
        ("non-object", None),
        ("read-error", None),
        ("numeric-values", RELAY_ORIGIN),
        ("array-checks", None),
    ],
    ids=["truncated", "non-object", "read-error", "numeric-values", "array-checks"],
)
def test_unreadable_settings_are_preserved_once_while_unrelated_saves_work(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog, problem: str, repair_url: str | None,
) -> None:
    path = tmp_path / "service-settings.json"
    if problem == "truncated":
        path.write_text(f'{{"relay": {{"token": "{RELAY_TOKEN}"')
    elif problem == "non-object":
        path.write_text(json.dumps([RELAY_TOKEN]))
    elif problem == "numeric-values":
        payload = {"values": 42, "relay": {"url": RELAY_ORIGIN, "token": RELAY_TOKEN}}
        path.write_text(json.dumps(payload))
    elif problem == "array-checks":
        payload = {"checks": ["bad"], "relay": {"url": RELAY_ORIGIN, "token": RELAY_TOKEN}}
        path.write_text(json.dumps(payload))
    else:
        path.write_text(json.dumps({"relay": {"url": RELAY_ORIGIN, "token": RELAY_TOKEN}}))
    before = path.read_bytes()

    def fail_read(*_args, **_kwargs):
        raise OSError(f"synthetic read error containing {RELAY_TOKEN}")

    with monkeypatch.context() as patch:
        if problem == "read-error":
            patch.setattr(Path, "read_text", fail_read)
        store = ServiceSettingsStore(path)
        # Another reader encounters the same failure before any unrelated save.
        second = ServiceSettingsStore(path)

    assert store.relay() is None
    assert store.values() == {}
    assert store.relay_error() == UNREADABLE_SETTINGS
    assert store.relay_public() == {**RELAY_DISABLED, "error": UNREADABLE_SETTINGS}
    assert RELAY_TOKEN not in caplog.text
    assert path.read_bytes() == before

    backups = list(tmp_path.glob("service-settings.corrupt-*.json"))
    assert len(backups) == 1
    backup = backups[0]
    assert backup.read_bytes() == before
    if os.name != "nt":
        assert backup.stat().st_mode & 0o777 == 0o600
    assert second.relay_error() == UNREADABLE_SETTINGS
    assert list(tmp_path.glob("service-settings.corrupt-*.json")) == backups

    store.save_models(providers=[], roles={})
    store.mutate_speech_providers(
        lambda providers: providers.clear(), fallback_providers=[], fallback_roles={}
    )
    store.save_developer(traces=True)
    store = ServiceSettingsStore(path)
    assert store.models() == ([], {})
    assert store.speech() == ([], {})
    assert store.developer() == {"traces": True}
    assert store.relay_error() == UNREADABLE_SETTINGS
    assert store.relay() is None
    assert store.relay_public() == {**RELAY_DISABLED, "error": UNREADABLE_SETTINGS}
    assert before == backup.read_bytes()
    assert RELAY_TOKEN not in path.read_text()
    assert RELAY_TOKEN not in caplog.text

    repaired = store.save_relay(url=repair_url, token=RELAY_TOKEN)
    assert store.relay_error() is None
    assert repaired["enabled"] == (repair_url is not None)
    assert ServiceSettingsStore(path).relay_public() == repaired


@pytest.mark.parametrize(
    ("registry", "error"),
    [
        (model_registry, model_registry.RegistryError),
        (speech_registry, speech_registry.SpeechError),
        (tts_service, tts_service.TtsConfigError),
    ],
)
def test_provider_addresses_are_checked_and_normalized(registry, error) -> None:
    provider = {"kind": "qwen"}
    for address in ("https://[", "https://:443", "https://host:0", "https://host:99999"):
        with pytest.raises(error) as refused:
            registry.clean_provider({**provider, "baseUrl": address})
        assert "http:// or https://" in str(refused.value)
        assert address not in str(refused.value)
    clean = registry.clean_provider({**provider, "baseUrl": "  https://[::1]:8443/api/  "})
    assert clean["baseUrl"] == "https://[::1]:8443/api"


@pytest.mark.parametrize(
    ("registry", "error"),
    [
        (model_registry, model_registry.RegistryError),
        (speech_registry, speech_registry.SpeechError),
        (tts_service, tts_service.TtsConfigError),
    ],
)
@pytest.mark.parametrize(
    "fields",
    [
        {"name": {"apiKey": KEY}},
        {"id": []},
        {"apiKey": False},
        {"baseUrl": {}},
        {"models": "reader"},
        {"models": ("reader",)},
        {"models": {"apiKey": KEY}},
        {"models": [{"id": [KEY]}]},
        {"models": [{"id": "reader", "label": {"apiKey": KEY}}]},
    ],
)
def test_provider_metadata_requires_text_and_a_list_of_models(registry, error, fields) -> None:
    with pytest.raises(error) as refused:
        registry.clean_provider({"kind": "qwen", **fields})
    assert KEY not in str(refused.value)


@pytest.mark.parametrize("idless_first", [True, False])
@pytest.mark.parametrize("missing_id", [{}, {"id": "  "}, {"id": None}])
def test_explicit_provider_ids_keep_their_job_targets_in_either_order(
    tmp_path: Path, idless_first: bool, missing_id: dict,
) -> None:
    path = tmp_path / "service-settings.json"
    kind = "qwen"
    common = {"kind": kind, "models": ["reader"]}
    implicit = {**common, **missing_id, "baseUrl": "https://unassigned.example/v1"}
    explicit = {**common, "id": kind, "baseUrl": "https://selected.example/v1"}
    entries = [implicit, explicit] if idless_first else [explicit, implicit]
    job = {"model": f"{kind}/reader"}
    path.write_text(json.dumps({
        "providers": entries,
        "roles": {"ask": job},
        "speechProviders": entries,
        "speechRoles": {"recording": job},
        "tts": {"providers": entries, "roles": {"answers": job}},
    }))
    original = path.read_bytes()
    store = ServiceSettingsStore(path)
    voice = store.tts()
    for providers, roles, role in (
        (*store.models(), "ask"),
        (*store.speech(), "recording"),
        (voice["providers"], voice["roles"], "answers"),
    ):
        assert [p["baseUrl"] for p in providers] == [item["baseUrl"] for item in entries]
        by_id = {p["id"]: p for p in providers}
        assert len(by_id) == 2
        assert roles[role]["model"] == job["model"]
        provider_id, model_id = roles[role]["model"].split("/", 1)
        assert by_id[provider_id]["baseUrl"] == explicit["baseUrl"]
        assert by_id[provider_id]["models"][0]["id"] == model_id

    assert path.read_bytes() == original
    store.save_developer(traces=True)
    reopened = ServiceSettingsStore(path)
    assert reopened.models() == store.models()
    assert reopened.speech() == store.speech()
    assert reopened.tts() == voice


@pytest.mark.parametrize("job_ref", [
    "qwen/group/reader", " qwen/group/reader ", "\tqwen  /group/reader ",
])
def test_saved_job_id_reservations_are_local_to_each_provider_list(
    tmp_path: Path, job_ref: str,
) -> None:
    kind = "qwen"
    connection = {"kind": kind, "models": ["reader"]}
    path = tmp_path / "service-settings.json"
    path.write_text(json.dumps({
        "providers": [connection],
        "roles": {"ask": {"model": job_ref}, "analysis": None},
        "speechProviders": [connection],
        "speechRoles": {"recording": {"model": None}, "dictation": {"model": [kind]}},
        "tts": {"providers": [connection], "roles": {"answers": {"model": kind}}},
    }))

    store = ServiceSettingsStore(path)
    [language], jobs = store.models()
    assert language["id"] != kind and jobs["ask"]["model"] is None
    # A missing, malformed or unqualified choice in another area makes no claim.
    [speech], _ = store.speech()
    [voice] = store.tts()["providers"]
    assert speech["id"] == voice["id"] == kind


def test_empty_saved_directories_clear_jobs_but_absent_directories_keep_environment_refs(
    tmp_path: Path,
) -> None:
    path = tmp_path / "service-settings.json"
    choice = {"model": "compatible/reader"}
    raw = {"roles": {"ask": choice}, "speechRoles": {"recording": choice}}
    path.write_text(json.dumps(raw))
    store = ServiceSettingsStore(path)
    for providers, roles, role in (
        (*store.models(), "ask"), (*store.speech(), "recording"),
    ):
        assert providers is None
        assert roles[role]["model"] == choice["model"]

    path.write_text(json.dumps({**raw, "providers": [], "speechProviders": []}))
    empty = ServiceSettingsStore(path)
    for providers, roles, role in (
        (*empty.models(), "ask"), (*empty.speech(), "recording"),
    ):
        assert providers == []
        assert roles[role]["model"] is None


def test_saved_provider_lists_skip_corrupt_entries_and_keep_valid_jobs(
    tmp_path: Path, caplog: pytest.LogCaptureFixture,
) -> None:
    path = tmp_path / "service-settings.json"
    marker = "nested-private-value"
    good = {"id": "kept", "kind": "qwen", "models": ["reader"]}
    providers = [
        {**good, "id": "bad-name", "name": {"apiKey": marker}},
        good,
        {**good, "id": "bad-model", "models": [{"id": [marker]}]},
    ]
    valid = {"model": "kept/reader"}
    malformed = {"model": [marker]}
    path.write_text(json.dumps({
        "providers": providers,
        "roles": {"ask": valid, "analysis": malformed},
        "speechProviders": providers,
        "speechRoles": {"recording": valid, "dictation": malformed},
        "tts": {"providers": providers, "roles": {"answers": valid}},
    }))

    store = ServiceSettingsStore(path)
    for saved, jobs, role in (
        (*store.models(), "ask"),
        (*store.speech(), "recording"),
        (store.tts()["providers"], store.tts()["roles"], "answers"),
    ):
        assert [provider["id"] for provider in saved] == ["kept"]
        assert jobs[role]["model"] == "kept/reader"
        assert marker not in json.dumps([saved, jobs])
    assert caplog.records and marker not in caplog.text
    store.save_developer(traces=True)
    assert marker not in path.read_text()


def test_startup_and_export_keep_valid_connections_after_bad_saved_addresses(
    tmp_path: Path, caplog: pytest.LogCaptureFixture,
) -> None:
    settings = settings_for(tmp_path)
    good = {"id": "kept", "kind": "qwen", "models": ["reader"]}
    providers = [{**good, "id": "broken", "baseUrl": "https://["}, good]
    raw = {
        "providers": providers,
        "speechProviders": providers,
        "tts": {"providers": providers, "roles": {"answers": {"model": "broken/reader"}}},
    }
    path = tmp_path / "service-settings.json"
    path.write_text(json.dumps(raw))
    before = path.read_bytes()
    with TestClient(create_app(settings, background_tasks=False)) as client:
        for area in ("models", "speech", "tts"):
            overview = client.get(f"/api/settings/{area}", headers=SIDECAR)
            overview.raise_for_status()
            [provider] = overview.json()["providers"]
            assert provider["id"] == "kept"
        exported = client.get("/api/storage/settings-export", headers=SIDECAR)
        exported.raise_for_status()
        public = exported.json()["settings"]
        for group in (public["providers"], public["speechProviders"], public["tts"]["providers"]):
            assert [provider["id"] for provider in group] == ["kept"]
        assert "broken/reader" not in exported.text
    assert path.read_bytes() == before
    assert caplog.records and "https://[" not in caplog.text


def test_an_outdated_file_loads_its_supported_settings(tmp_path: Path) -> None:
    path = tmp_path / "service-settings.json"
    path.write_text(
        json.dumps(
            {
                "version": 1,
                "values": {
                    "stt_provider": "sensevoice",
                    "openai_api_key": "sk-old",
                    "retired_setting": 1,
                },
            }
        )
    )
    assert ServiceSettingsStore(path).values() == {"stt_provider": "sensevoice"}


def test_deepseek_names_from_earlier_versions_still_configure_the_language_model(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("DEEPSEEK_API_KEY", KEY)
    monkeypatch.setenv("DEEPSEEK_MODEL", "deepseek-old")
    settings = Settings()
    assert settings.llm_api_key == KEY
    assert settings.llm_model == "deepseek-old"
    assert Settings.model_fields["llm_model"].default == "deepseek-flash"
    monkeypatch.setenv("LLM_MODEL", "new-model")
    assert Settings().llm_model == "new-model"


def test_closing_gateway_app_unsubscribes_its_settings_listener(tmp_path: Path) -> None:
    settings = settings_for(tmp_path)
    store = ServiceSettingsStore(settings.service_settings_file)
    hits: list[int] = []
    unsubscribe = store.subscribe(lambda: hits.append(1))
    unsubscribe()
    unsubscribe()  # idempotent

    with TestClient(
        create_app(settings, allow_sidecar_auth=False, service_settings=store)
    ):
        assert len(store._listeners) == 1

    assert store._listeners == []
    assert store._model_listeners == []
    store.save_relay(url="https://relay.example.net", token=RELAY_TOKEN)
    assert hits == []


def test_backup_failure_retains_the_only_copy_and_retries_on_save(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog,
) -> None:
    path = tmp_path / "service-settings.json"
    original = f'{{"relay": {{"token": "{RELAY_TOKEN}"'.encode()
    path.write_bytes(original)

    def fail_backup(*args, **kwargs):
        raise OSError(f"synthetic backup failure containing {RELAY_TOKEN}")

    with monkeypatch.context() as patch:
        patch.setattr(service_settings.os, "link", fail_backup)
        store = ServiceSettingsStore(path)
        with pytest.raises(OSError, match="backed up"):
            store.save_developer(traces=True)
        assert path.read_bytes() == original
        assert store.developer() == {"traces": False}
        assert list(tmp_path.glob(".service-settings.*")) == []

    store.save_developer(traces=True)
    [backup] = tmp_path.glob("service-settings.corrupt-*.json")
    assert backup.read_bytes() == original
    assert ServiceSettingsStore(path).relay_error() == UNREADABLE_SETTINGS
    assert RELAY_TOKEN not in caplog.text


@pytest.mark.parametrize("url", [RELAY_ORIGIN, None], ids=["replace", "clear"])
def test_relay_repair_retries_pending_backup_before_replacing_original(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, url: str | None,
) -> None:
    path = tmp_path / "service-settings.json"
    original = f'{{"relay": {{"token": "{RELAY_TOKEN}"'.encode()
    path.write_bytes(original)

    def fail_backup(*args, **kwargs):
        raise OSError("backup unavailable")

    with monkeypatch.context() as patch:
        patch.setattr(service_settings.os, "link", fail_backup)
        store = ServiceSettingsStore(path)
        before = store.relay_public()
        with pytest.raises(OSError, match="backed up"):
            store.save_relay(url=url, token=RELAY_TOKEN)
        assert path.read_bytes() == original
        assert store.relay_public() == before
        assert list(tmp_path.glob(".service-settings.*")) == []

    repaired = store.save_relay(url=url, token=RELAY_TOKEN)
    [backup] = tmp_path.glob("service-settings.corrupt-*.json")
    assert backup.read_bytes() == original
    assert repaired["enabled"] is (url is not None)
    assert repaired["error"] is None
    assert ServiceSettingsStore(path).relay_public() == repaired
