import errno
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from fake_models import FakeProvider
from fake_models import gateway as model_gateway
from fastapi.testclient import TestClient
from sqlalchemy import select
from starlette.websockets import WebSocketDisconnect

from gunther import desktop_server, relay_tunnel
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
            "phase": "running",
            "attempt": 0,
            "nextRetryAt": None,
            "proxyRoute": "direct",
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


def test_gateway_status_keeps_last_error_during_relay_retry(tmp_path: Path) -> None:
    runtime = MobileGatewayRuntime(enabled=True)
    failure = "Could not resolve the relay server address."
    address = "https://relay.example.net:6100/api/"
    runtime.restarting(mode="relay", address=address)
    runtime.stopped(failure)
    with TestClient(create_app(settings_for(tmp_path), mobile_gateway=runtime)) as client:
        def status():
            response = client.get("/api/mobile-gateway/status", headers=SIDECAR_HEADERS)
            assert response.status_code == 200
            return response.json()

        assert status()["phase"] == "error"
        runtime.schedule_retry(2, 10.0)
        waiting = status()
        assert waiting["phase"] == "retrying" and waiting["attempt"] == 2
        assert datetime.fromisoformat(waiting["nextRetryAt"]).utcoffset() == timedelta(0)
        runtime.restarting(mode="relay", address=address)
        retry = status()
        assert retry["phase"] == "starting" and retry["nextRetryAt"] is None
        assert retry["mode"] == "relay"
        assert not retry["running"]
        assert retry["error"] == failure
        runtime.prepared(
            address=address,
            ca_fingerprint="AA:BB:CC:DD",
            ca_certificate_pem=CA_CERTIFICATE,
            mode="relay",
        )
        assert status()["error"] == failure
        runtime.started()
        assert status()["error"] is None

        runtime.stopped(failure, retrying=True)
        reconnect = status()
        assert reconnect["phase"] == "retrying" and reconnect["nextRetryAt"] is None
        runtime.schedule_retry(1, 2)
        assert status()["nextRetryAt"] is not None
        runtime.clear_retry()
        assert status()["phase"] == "retrying" and status()["nextRetryAt"] is None
        runtime.started()
        assert status()["phase"] == "running" and status()["attempt"] == 0

        runtime.stopped(failure)
        assert status()["phase"] == "error"
        runtime.restarting(mode="lan")
        assert status()["error"] is None


def test_relay_retries_keep_only_the_current_address_error() -> None:
    runtime = MobileGatewayRuntime(enabled=True)
    failure = "Could not resolve the relay server address."
    first = "https://relay.example.net:6100/api/"
    second = "https://phone.example.net:8443/api/"

    def prepare(address: str) -> None:
        runtime.prepared(
            address=address,
            ca_fingerprint="AA:BB:CC:DD",
            ca_certificate_pem=CA_CERTIFICATE,
            mode="relay",
        )

    prepare(first)
    runtime.stopped(failure)
    prepare(first)
    assert runtime.snapshot().error == failure
    prepare(second)
    assert runtime.snapshot().error is None

    # The controller clears the published address before preparing the listener.
    runtime.stopped(failure)
    runtime.restarting(mode="relay", address=second)
    assert runtime.snapshot().error == failure
    prepare(second)
    assert runtime.snapshot().error == failure
    runtime.restarting(mode="relay", address=first)
    assert runtime.snapshot().address is None
    assert runtime.snapshot().error is None
    prepare(first)
    assert runtime.snapshot().error is None

    # Losing selection breaks retry continuity even if the same address later returns.
    runtime.stopped(failure)
    runtime.restarting(mode="relay")
    assert runtime.snapshot().error is None
    runtime.stopped("Saved relay settings are invalid.")
    runtime.restarting(mode="relay")
    assert runtime.snapshot().error == "Saved relay settings are invalid."
    prepare(first)
    assert runtime.snapshot().error is None


def test_preparation_failure_stays_private_to_the_attempted_target(tmp_path: Path) -> None:
    runtime = MobileGatewayRuntime(enabled=True)
    first = "https://first.example.net:6100/api/"
    second = "https://second.example.net:6100/api/"
    failure = "HTTPS mobile gateway could not bind port 8788"
    runtime.restarting(mode="relay", address=first)
    runtime.stopped(failure)
    runtime.restarting(mode="relay", address=first)
    assert runtime.snapshot().address is None
    assert runtime.snapshot().error == failure

    runtime.restarting(mode="relay", address=second)
    assert runtime.snapshot().address is None
    assert runtime.snapshot().error is None
    runtime.stopped(failure)
    runtime.prepared(
        mode="relay",
        address=first,
        ca_fingerprint="AA:BB:CC:DD",
        ca_certificate_pem=CA_CERTIFICATE,
    )
    with TestClient(create_app(settings_for(tmp_path), mobile_gateway=runtime)) as client:
        response = client.get("/api/mobile-gateway/status", headers=SIDECAR_HEADERS)
        assert response.status_code == 200
        assert response.json()["error"] is None
        assert "target_key" not in response.text
        assert second not in response.text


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


def test_gateway_refresh_reports_unknown_route_for_a_rejected_proxy(tmp_path, monkeypatch):
    monkeypatch.setenv("HTTPS_PROXY", "http://user:private-password@proxy.example.net:3128")
    monkeypatch.setenv("NO_PROXY", "unrelated.example.net")
    settings = settings_for(tmp_path)
    store = ServiceSettingsStore(tmp_path / "service-settings.json")
    store.save_relay(url="https://relay.example.net", token="synthetic-relay-token")
    runtime = running_gateway()
    controller = desktop_server.MobileGatewayController(tmp_path, settings, runtime, 19000, store)
    try:
        app = create_app(
            settings, mobile_gateway=runtime, service_settings=store, background_tasks=False,
        )
        with TestClient(app) as client:
            response = client.post("/api/mobile-gateway/refresh", headers=SIDECAR_HEADERS)
            assert response.status_code == 200
            status = response.json()
            snapshot = runtime.snapshot()
            assert snapshot.mode == status["mode"] == "relay"
            assert snapshot.phase == status["phase"] == "error"
            assert snapshot.proxy_route == status["proxyRoute"] == "unknown"
            assert "Authenticated proxies" in status["error"]
            assert "private-password" not in response.text
            assert "proxy.example.net" not in response.text
            current = client.get("/api/mobile-gateway/status", headers=SIDECAR_HEADERS)
            assert current.status_code == 200 and current.json() == status
    finally:
        controller.stop()


def test_saving_valid_relay_clears_selection_error_before_binding(tmp_path, monkeypatch):
    path = tmp_path / "service-settings.json"
    path.write_text('{"relay":{"url":"http://invalid.example.net"}}', encoding="utf-8")
    store = ServiceSettingsStore(path)
    runtime = MobileGatewayRuntime(enabled=True)
    settings = settings_for(tmp_path)
    controller = desktop_server.MobileGatewayController(tmp_path, settings, runtime, 19000, store)
    attempts = []

    def bind(_port):
        attempts.append((runtime.snapshot(), controller._wake.is_set()))
        raise OSError(errno.EADDRINUSE, "Listener unavailable")

    monkeypatch.setattr(desktop_server, "_bind_loopback_socket", bind)
    try:
        initial = controller.refresh()
        assert initial.mode == "relay" and initial.error == store.relay_error()
        assert initial.error is not None
        assert controller.refresh() == initial
        assert not controller._wake.is_set()
        app = create_app(settings, mobile_gateway=runtime, service_settings=store)
        with TestClient(app) as client:
            saved = client.put(
                "/api/mobile-gateway/relay",
                headers=SIDECAR_HEADERS,
                json={"url": "https://relay.example.net", "token": "synthetic-relay-token"},
            )
            assert saved.status_code == 200
            assert saved.json()["error"] is None
            assert len(attempts) == 1
            pending, woken = attempts[0]
            assert pending.mode == "relay" and not pending.running
            assert pending.address is None and pending.error is None
            assert woken

            # A new listener error now belongs to the concrete binding.
            status = client.get("/api/mobile-gateway/status", headers=SIDECAR_HEADERS)
            assert status.status_code == 200
            assert status.json()["error"] and status.json()["error"] != initial.error
            assert "relay.example.net" not in status.text
            assert "synthetic-relay-token" not in status.text
            controller._wake.clear()
            assert controller.refresh().error == status.json()["error"]
            assert attempts[1][0].error == status.json()["error"]
            assert not controller._wake.is_set()
    finally:
        controller.stop()


def test_relay_probe_respects_an_exclusive_live_reverse_port(tmp_path, monkeypatch):
    path = "/api/mobile-gateway/relay/test"
    config = tmp_path / "service-settings.json"
    store = ServiceSettingsStore(config)
    settings = settings_for(tmp_path)
    runtime = MobileGatewayRuntime(enabled=True)
    url = "https://relay.example.net"
    phone = "https://phone.example.net:8443"
    token = "synthetic-live-credential"
    changed = "synthetic-other-credential"
    store.save_relay(url=url, public_url=phone, token=token)
    monkeypatch.setenv("HTTPS_PROXY", "http://proxy.example.net:8080")
    monkeypatch.setenv("NO_PROXY", "elsewhere.example.net")
    binding = desktop_server._select_gateway_binding(settings, 19000, store)
    runtime.prepared(
        mode=binding.mode, address=binding.public_address, target_key=binding.fingerprint,
        proxy_route=binding.proxy_route, ca_fingerprint="AA:BB", ca_certificate_pem=CA_CERTIFICATE,
    )
    runtime.started()
    original = runtime.snapshot()
    saved = config.read_bytes()
    occupied = {(url, 8443)}
    starts = []

    class ExclusiveRelay:
        def start(self, control, _token, remote, _local, **kwargs):
            self.binding = (control, remote)
            assert self.binding not in occupied, "probe attempted a duplicate reverse bind"
            occupied.add(self.binding)
            starts.append(self.binding)

        def stop(self):
            occupied.remove(self.binding)

    monkeypatch.setattr(relay_tunnel, "ChiselTunnel", ExclusiveRelay)
    app = create_app(settings, mobile_gateway=runtime, service_settings=store)
    with TestClient(app) as client:
        def probe(**draft):
            response = client.post(path, headers=SIDECAR_HEADERS, json=draft).raise_for_status()
            assert token not in response.text and changed not in response.text
            return response.json()

        same = {"url": "https://RELAY.example.net:443/", "publicUrl": phone.upper() + "/"}
        for credentials in ({}, {"token": token}):
            assert probe(**same, **credentials) == {
                "ok": True, "message": "Already connected to this relay server.",
                "proxyRoute": original.proxy_route,
            }
        for draft in (
            {**same, "token": changed},
            {"url": url, "publicUrl": "https://alias.example.net:8443"},
        ):
            conflict = probe(**draft)
            assert not conflict["ok"] and "in use" in conflict["message"]
        assert not starts
        runtime.stopped("Waiting to reconnect.")
        runtime.schedule_retry(2, 60)
        assert runtime.snapshot().phase == "retrying"
        assert not probe(**same)["ok"] and not starts
        runtime.clear_retry()
        runtime.set_maintenance(True)
        assert runtime.snapshot().phase == "retrying"
        assert not probe(**same)["ok"] and not starts
        runtime.set_maintenance(False)
        runtime.started()
        runtime.stopped("The relay is reconnecting.", retrying=True)
        assert not probe(**same)["ok"] and not starts
        runtime.started()
        assert probe(url=url, publicUrl="https://phone.example.net:9443")["ok"]
        assert probe(url="https://next.example.net", token=changed, publicUrl=phone)["ok"]
        assert starts == [(url, 9443), ("https://next.example.net", 8443)]
        assert occupied == {(url, 8443)}
        assert runtime.snapshot() == original and config.read_bytes() == saved
        status = client.get("/api/mobile-gateway/status", headers=SIDECAR_HEADERS)
        assert token not in status.text and "token_fingerprint" not in status.text


def test_concurrent_probes_serialize_only_the_same_reverse_port(tmp_path, monkeypatch):
    path = "/api/mobile-gateway/relay/test"
    runtime = MobileGatewayRuntime(enabled=True)
    app = create_app(settings_for(tmp_path), mobile_gateway=runtime, background_tasks=False)
    occupied = set()
    starts = []
    bound = threading.Event()
    release = threading.Event()
    url = "https://relay.example.net"
    phone = "https://phone.example.net:8443"
    token = "synthetic-draft-credential"

    class ExclusiveRelay:
        def start(self, control, _token, remote, _local, **kwargs):
            self.binding = (control, remote)
            assert self.binding not in occupied, "two probes attempted the same reverse bind"
            occupied.add(self.binding)
            starts.append(self.binding)
            if len(starts) == 1:
                bound.set()
                assert release.wait(timeout=10)
                raise relay_tunnel.ChiselTunnelError("The relay test failed.")

        def stop(self):
            occupied.remove(self.binding)

    monkeypatch.setattr(relay_tunnel, "ChiselTunnel", ExclusiveRelay)
    with TestClient(app) as client, ThreadPoolExecutor(max_workers=2) as pool:
        def probe(server=url, public_url=phone):
            draft = {"url": server, "token": token, "publicUrl": public_url}
            response = client.post(path, headers=SIDECAR_HEADERS, json=draft).raise_for_status()
            assert token not in response.text
            return response.json()

        first = pool.submit(probe)
        try:
            assert bound.wait(timeout=5)
            duplicate = pool.submit(probe, url.upper() + ":443/", "https://alias.example.net:8443")
            conflict = duplicate.result(timeout=5)
            assert not conflict["ok"]
            assert conflict["message"] == (
                "A connection test for this relay port is already in progress."
            )
            assert probe(public_url="https://phone.example.net:9443")["ok"]
            assert starts == [(url, 8443), (url, 9443)]
        finally:
            release.set()
        assert not first.result(timeout=5)["ok"]
        assert probe()["ok"] and not occupied


def test_relay_probe_is_read_only_and_respects_the_saved_origin(tmp_path, monkeypatch):
    path = "/api/mobile-gateway/relay/test"
    config = tmp_path / "service-settings.json"
    store = ServiceSettingsStore(config)
    url = "https://relay.example.net"
    token = "synthetic-saved-token"
    candidate = "synthetic-draft-token"
    store.save_relay(url=url, token=token)
    saved = config.read_bytes()
    runtime = running_gateway()
    original = runtime.snapshot()
    runtime.set_refresher(lambda: pytest.fail("the probe refreshed the active gateway"))
    calls = []

    def probe(url, token, public_url):
        calls.append((url, token, public_url))
        return token == candidate, "Probe finished.", "direct"

    monkeypatch.setattr(relay_tunnel, "test_relay_connection", probe)
    app = create_app(settings_for(tmp_path), mobile_gateway=runtime, service_settings=store)
    with TestClient(app) as client:
        assert client.post(path, content=b"{").status_code == 401
        pairing = client.post(
            "/api/pairing/sessions", headers=SIDECAR_HEADERS, json={"scopes": ["api:access"]}
        ).raise_for_status().json()
        for payload in ({}, {"url": " "}, {"url": None}):
            invalid = client.post(path, headers=SIDECAR_HEADERS, json=payload)
            assert invalid.status_code == 422
            assert invalid.json()["detail"] == "Enter a relay URL to test."
        other = "https://other.example.net"
        for payload in (
            {"url": other}, {"url": url, "token": [candidate]},
            {"url": f"https://user:{candidate}@relay.example.net", "token": token},
        ):
            invalid = client.post(path, headers=SIDECAR_HEADERS, json=payload)
            assert invalid.status_code == 422
            assert candidate not in invalid.text and token not in invalid.text
        public_url = "https://phone.example.net:8443"
        draft = {"url": other, "token": candidate, "publicUrl": public_url}
        success = client.post(path, headers=SIDECAR_HEADERS, json=draft)
        assert success.json() == {"ok": True, "message": "Probe finished.", "proxyRoute": "direct"}
        same = "https://RELAY.example.net:443/"
        failed = client.post(path, headers=SIDECAR_HEADERS, json={"url": same})
        assert failed.status_code == 200
        assert failed.json() == {"ok": False, "message": "Probe finished.", "proxyRoute": "direct"}
        assert calls == [(other, candidate, public_url), (same, token, None)]
        assert config.read_bytes() == saved
        assert runtime.snapshot() == original
        assert app.state.pairing_exchange_guard.has_open_window()
        assert app.state.device_auth.active_pairing_windows()[0][0] == pairing["pairingId"]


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
