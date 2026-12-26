from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from fake_models import FakeProvider
from fake_models import gateway as model_gateway
from fastapi.testclient import TestClient
from sqlalchemy import select
from starlette.websockets import WebSocketDisconnect

from gunther.config import Settings
from gunther.database import session_scope
from gunther.extraction import ModelExtractor
from gunther.main import create_app
from gunther.mobile_gateway_runtime import MobileGatewayRuntime
from gunther.models import ProcessingJob
from gunther.pairing_exchange_guard import PairingExchangeGuard, PairingExchangeRejected
from gunther.service_settings import ServiceSettingsStore

SIDECAR_TOKEN = "sidecar-token-with-at-least-256-bits-000000000000000000000000"
SIDECAR_HEADERS = {"X-Gunther-Token": SIDECAR_TOKEN}
CA_CERTIFICATE = """-----BEGIN CERTIFICATE-----
public-ca-certificate-only
-----END CERTIFICATE-----
"""


def settings_for(tmp_path: Path) -> Settings:
    return Settings(
        database_url=f"sqlite+pysqlite:///{tmp_path / 'gunther.sqlite'}",
        assets_dir=tmp_path / "assets",
        recordings_dir=tmp_path / "recordings",
        deepseek_api_key=None,
        stt_provider="compatible",
        auth_token=SIDECAR_TOKEN,
        cors_origins=["http://tauri.localhost"],
    )


def running_gateway() -> MobileGatewayRuntime:
    runtime = MobileGatewayRuntime(enabled=True)
    runtime.prepared(
        address="https://192.168.1.8:8788/api/",
        ca_fingerprint="AA:BB:CC:DD",
        ca_certificate_pem=CA_CERTIFICATE,
    )
    runtime.started()
    return runtime


def test_gateway_status_is_sidecar_admin_only_and_contains_no_secret(
    tmp_path: Path,
) -> None:
    runtime = running_gateway()
    with TestClient(create_app(settings_for(tmp_path), mobile_gateway=runtime)) as client:
        assert client.get("/api/mobile-gateway/status").status_code == 401
        assert (
            client.get(
                "/api/mobile-gateway/status",
                headers={"X-Gunther-Token": "wrong"},
            ).status_code
            == 401
        )

        response = client.get("/api/mobile-gateway/status", headers=SIDECAR_HEADERS)
        assert response.status_code == 200
        assert response.json() == {
            "enabled": True,
            "running": True,
            "address": "https://192.168.1.8:8788/api/",
            "caFingerprint": "AA:BB:CC:DD",
            "caCertificatePem": CA_CERTIFICATE,
            "protocolVersion": 1,
            "error": None,
            "mode": "lan",
        }
        assert SIDECAR_TOKEN not in response.text
        assert "PRIVATE KEY" not in response.text


def test_gateway_surface_accepts_pairing_and_bearer_but_never_sidecar_token(
    tmp_path: Path,
) -> None:
    settings = settings_for(tmp_path).model_copy(update={"processing_worker_enabled": False})
    guard = PairingExchangeGuard()
    sidecar_app = create_app(
        settings, mobile_gateway=running_gateway(), pairing_exchange_guard=guard
    )
    gateway_app = create_app(
        settings,
        allow_sidecar_auth=False,
        mobile_gateway=running_gateway(),
        pairing_exchange_guard=guard,
    )
    provider = FakeProvider()
    for app in (sidecar_app, gateway_app):
        app.state.knowledge_service.extractor = ModelExtractor(model_gateway(provider))

    with TestClient(sidecar_app) as sidecar, TestClient(gateway_app) as gateway:
        pairing = sidecar.post(
            "/api/pairing/sessions",
            headers=SIDECAR_HEADERS,
            json={"scopes": ["api:access", "transcription:stream"]},
        ).json()
        exchanged = gateway.post(
            "/api/pairing/exchange",
            json={
                "pairingId": pairing["pairingId"],
                "pairingCode": pairing["pairingCode"],
                "deviceName": "LAN phone",
                "platform": "android",
            },
        )
        assert exchanged.status_code == 201
        bearer = {"Authorization": f"Bearer {exchanged.json()['accessToken']}"}

        for target in (b"another-workspace", "工作区".encode()):
            wrong_target = {**bearer, "X-Gunther-Workspace-Id": target}
            mismatch = gateway.get("/api/health", headers=wrong_target)
            assert mismatch.status_code == 409
            assert mismatch.json() == {"detail": "Workspace identity changed"}
            assert mismatch.headers["X-Gunther-Error-Code"] == "workspace_identity_mismatch"
            with (
                pytest.raises(WebSocketDisconnect) as mismatch_close,
                gateway.websocket_connect("/api/recordings/live", headers=wrong_target),
            ):
                pass
            assert mismatch_close.value.code == 1008

        assert gateway.get("/api/health", headers=bearer).status_code == 200
        assert gateway.get("/api/mobile-gateway/status", headers=bearer).status_code == 403
        assert gateway.post("/api/mobile-gateway/refresh", headers=bearer).status_code == 403
        for method in ("GET", "PUT", "DELETE"):
            assert (
                gateway.request(method, "/api/mobile-gateway/relay", headers=bearer).status_code
                == 403
            )
        assert gateway.get("/api/health", headers=SIDECAR_HEADERS).status_code == 401
        assert gateway.get(f"/api/health?token={SIDECAR_TOKEN}").status_code == 401
        assert (
            gateway.post(
                f"/api/pairing/exchange?token={SIDECAR_TOKEN}",
                json={
                    "pairingId": pairing["pairingId"],
                    "pairingCode": pairing["pairingCode"],
                    "deviceName": "Never created",
                    "platform": "android",
                },
            ).status_code
            == 401
        )

        with (
            pytest.raises(WebSocketDisconnect) as rejected,
            gateway.websocket_connect(f"/api/recordings/live?token={SIDECAR_TOKEN}"),
        ):
            pass
        assert rejected.value.code == 1008

        sources = []
        for client, auth, title in ((sidecar, SIDECAR_HEADERS, "Desktop"),
                                    (gateway, bearer, "Mobile")):
            receipt = client.post(
                "/api/captures/assets", params={"title": title, "fileName": "sample.txt"},
                headers={**auth, "Content-Type": "text/plain"},
                content=b"Exercise improves memory.",
            ).raise_for_status().json()
            assert receipt["importResult"]["source"]["processing"]["state"] == "queued"
            sources.append(receipt["importResult"]["source"]["id"])

        worker = sidecar_app.state.processing_worker
        while worker.run_once():
            pass
        with session_scope(worker.sessions) as session:
            for source_id in sources:
                jobs = session.execute(select(ProcessingJob.kind, ProcessingJob.state).where(
                    ProcessingJob.source_id == source_id,
                )).all()
                assert sorted(jobs) == [("parse_asset", "completed"), ("summarize", "completed")]
        assert provider.requests == []


def test_gateway_failure_remains_visible_without_publishable_address(
    tmp_path: Path,
) -> None:
    runtime = MobileGatewayRuntime(enabled=True)
    runtime.stopped("HTTPS gateway could not bind port 8788")
    with TestClient(create_app(settings_for(tmp_path), mobile_gateway=runtime)) as client:
        status = client.get(
            "/api/mobile-gateway/status",
            headers=SIDECAR_HEADERS,
        ).json()

    assert status["enabled"] is True
    assert status["running"] is False
    assert status["address"] is None
    assert status["error"] == "HTTPS gateway could not bind port 8788"


def test_pairing_exchange_rejects_declared_and_chunked_oversized_bodies(
    tmp_path: Path,
) -> None:
    gateway_app = create_app(
        settings_for(tmp_path),
        allow_sidecar_auth=False,
        mobile_gateway=running_gateway(),
    )
    gateway_app.state.pairing_exchange_guard.open_window(
        "active-pairing", datetime.now(UTC) + timedelta(minutes=5)
    )
    with TestClient(gateway_app) as gateway:
        declared = gateway.post(
            "/api/pairing/exchange",
            content=b"x" * (16 * 1024 + 1),
            headers={"Content-Type": "application/json"},
        )

        def chunked_body():
            yield b'{"deviceName":"'
            yield b"x" * (16 * 1024)
            yield b'"}'

        chunked = gateway.post(
            "/api/pairing/exchange",
            content=chunked_body(),
            headers={
                "Content-Type": "application/json",
                "Transfer-Encoding": "chunked",
            },
        )

    assert declared.status_code == 413
    assert declared.json()["detail"] == "Pairing request is too large"
    assert chunked.status_code == 413
    assert chunked.json()["detail"] == "Pairing request is too large"


def test_pairing_exchange_rate_limit_is_explicit(tmp_path: Path) -> None:
    guard = PairingExchangeGuard(max_attempts=2, window_seconds=60, max_concurrent=1)
    gateway_app = create_app(
        settings_for(tmp_path),
        allow_sidecar_auth=False,
        mobile_gateway=running_gateway(),
        pairing_exchange_guard=guard,
    )
    guard.open_window("active-pairing", datetime.now(UTC) + timedelta(minutes=5))
    with TestClient(gateway_app) as gateway:
        assert gateway.post("/api/pairing/exchange", json={}).status_code == 422
        assert gateway.post("/api/pairing/exchange", json={}).status_code == 422
        limited = gateway.post("/api/pairing/exchange", json={})

    assert limited.status_code == 429
    assert limited.headers["retry-after"] == "60"
    assert limited.json()["detail"] == "Too many pairing attempts from this device"


def test_closed_pairing_window_is_rejected_before_body_and_rate_limit(tmp_path: Path) -> None:
    guard = PairingExchangeGuard(max_attempts=1, window_seconds=60)
    app = create_app(
        settings_for(tmp_path), allow_sidecar_auth=False, pairing_exchange_guard=guard
    )
    body_read = False

    def chunked_body():
        nonlocal body_read
        body_read = True
        yield b"x" * (16 * 1024 + 1)

    with TestClient(app) as gateway:
        closed = gateway.post(
            "/api/pairing/exchange",
            content=chunked_body(),
            headers={"Content-Type": "application/json", "Transfer-Encoding": "chunked"},
        )
        assert closed.status_code == 410
        assert closed.json()["detail"] == (
            "No active pairing code. Create a new code on the desktop."
        )
        assert not body_read
        guard.open_window("active-pairing", datetime.now(UTC) + timedelta(minutes=5))
        assert gateway.post("/api/pairing/exchange", json={}).status_code == 422
        assert gateway.post("/api/pairing/exchange", json={}).status_code == 429


def test_mobile_relay_settings_are_admin_only_and_mask_the_token(tmp_path: Path) -> None:
    path = "/api/mobile-gateway/relay"
    store = ServiceSettingsStore(tmp_path / "service-settings.json")
    runtime = running_gateway()
    refreshed = []

    def refresh():
        refreshed.append(store.relay_public())
        return runtime.snapshot()

    runtime.set_refresher(refresh)
    token = "synthetic-relay-test-token"
    disabled = {"enabled": False, "url": None, "publicUrl": None, "tokenSet": False, "error": None}
    enabled = {
        "enabled": True,
        "url": "https://relay.example.net",
        "publicUrl": "https://phone.example.net",
        "tokenSet": True,
        "error": None,
    }
    with TestClient(
        create_app(settings_for(tmp_path), mobile_gateway=runtime, service_settings=store)
    ) as client:
        for method in ("GET", "PUT", "DELETE"):
            assert client.request(method, path).status_code == 401
        assert client.get(path, headers=SIDECAR_HEADERS).json() == disabled
        saved = client.put(
            path,
            headers=SIDECAR_HEADERS,
            json={"url": enabled["url"], "publicUrl": enabled["publicUrl"], "token": token},
        )
        assert saved.status_code == 200
        assert saved.json() == enabled
        assert client.get(path, headers=SIDECAR_HEADERS).json() == enabled
        status = client.get("/api/mobile-gateway/status", headers=SIDECAR_HEADERS)
        assert token not in status.text
        rejected = client.put(path, headers=SIDECAR_HEADERS, json={"token": [token]})
        assert rejected.status_code == 422
        assert token not in rejected.text
        cleared = client.delete(path, headers=SIDECAR_HEADERS)
        assert cleared.status_code == 200
        assert cleared.json() == disabled

    assert refreshed == [enabled, disabled]
    assert store.relay() is None


def test_saving_relay_settings_closes_open_pairing_windows(tmp_path: Path) -> None:
    settings = settings_for(tmp_path)
    guard = PairingExchangeGuard()
    runtime = running_gateway()
    store = ServiceSettingsStore(tmp_path / "service-settings.json")
    sidecar_app = create_app(
        settings, mobile_gateway=runtime, service_settings=store, pairing_exchange_guard=guard
    )
    gateway_app = create_app(
        settings, allow_sidecar_auth=False, mobile_gateway=runtime, pairing_exchange_guard=guard
    )
    with TestClient(sidecar_app) as sidecar, TestClient(gateway_app) as gateway:
        created = sidecar.post(
            "/api/pairing/sessions", headers=SIDECAR_HEADERS, json={"scopes": ["api:access"]}
        )
        assert created.status_code == 201
        assert guard.has_open_window()
        pairing = created.json()

        saved = sidecar.put(
            "/api/mobile-gateway/relay",
            headers=SIDECAR_HEADERS,
            json={"url": "https://relay.example.net", "token": "synthetic-relay-token"},
        )
        assert saved.status_code == 200
        assert not guard.has_open_window()
        assert sidecar_app.state.device_auth.active_pairing_windows() == []
        exchange = gateway.post(
            "/api/pairing/exchange",
            json={
                "pairingId": pairing["pairingId"],
                "pairingCode": pairing["pairingCode"],
                "deviceName": "Paired phone",
                "platform": "android",
            },
        )
        assert exchange.status_code == 410

        # A restarted gateway app synced from SQLite must not resurrect the invalidated code.
        restarted_guard = PairingExchangeGuard()
        restarted_gateway_app = create_app(
            settings,
            allow_sidecar_auth=False,
            mobile_gateway=runtime,
            pairing_exchange_guard=restarted_guard,
        )
        assert not restarted_guard.has_open_window()
        restarted_gateway_app.state.dispose_resources()

        # Even if a brand-new pairing code opens the window, the old code was deleted (404),
        # so it cannot be claimed regardless of wall-clock skew.
        fresh = sidecar.post(
            "/api/pairing/sessions", headers=SIDECAR_HEADERS, json={"scopes": ["api:access"]}
        )
        assert fresh.status_code == 201
        replay_old = gateway.post(
            "/api/pairing/exchange",
            json={
                "pairingId": pairing["pairingId"],
                "pairingCode": pairing["pairingCode"],
                "deviceName": "Paired phone",
                "platform": "android",
            },
        )
        assert replay_old.status_code == 404


def test_pairing_exchange_global_concurrency_limit_is_nonblocking() -> None:
    guard = PairingExchangeGuard(
        max_attempts=10,
        window_seconds=60,
        max_concurrent=1,
    )
    with (
        guard.acquire("first-device"),
        pytest.raises(PairingExchangeRejected) as rejected,
        guard.acquire("second-device"),
    ):
        pass

    assert rejected.value.detail == "Too many pairing exchanges are in progress"
    assert rejected.value.retry_after_seconds == 1


def test_gateway_refresh_is_sidecar_admin_only_and_invokes_refresher(
    tmp_path: Path,
) -> None:
    runtime = MobileGatewayRuntime(enabled=True)
    calls = 0

    def refresh():
        nonlocal calls
        calls += 1
        runtime.prepared(
            address="https://192.168.1.9:8788/api/",
            ca_fingerprint="AA:BB:CC:DD",
            ca_certificate_pem=CA_CERTIFICATE,
        )
        runtime.started()
        return runtime.snapshot()

    runtime.set_refresher(refresh)
    with TestClient(create_app(settings_for(tmp_path), mobile_gateway=runtime)) as client:
        assert client.post("/api/mobile-gateway/refresh").status_code == 401
        response = client.post("/api/mobile-gateway/refresh", headers=SIDECAR_HEADERS)

    assert calls == 1
    assert response.status_code == 200
    assert response.json()["running"] is True
    assert response.json()["address"] == "https://192.168.1.9:8788/api/"
