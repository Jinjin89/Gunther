from __future__ import annotations

import errno
import json
import logging
import os
import socket
import ssl
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from textwrap import dedent
from types import SimpleNamespace

import pytest
from cryptography import x509
from fastapi.testclient import TestClient

import gunther.desktop_server as desktop_server
from gunther import mobile_gateway_pki, relay_tunnel
from gunther.config import Settings
from gunther.main import create_app
from gunther.mobile_gateway_runtime import MobileGatewayRuntime
from gunther.service_settings import ServiceSettingsStore

SIDECAR_TOKEN = "sidecar-token-with-at-least-256-bits-000000000000000000000000"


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


def wait_until(predicate, timeout: float = 5.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(0.01)
    raise AssertionError("mobile gateway did not reach the expected state")


def reserve_port() -> int:
    listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        listener.bind(("127.0.0.1", 0))
        return int(listener.getsockname()[1])
    finally:
        listener.close()


def test_gateway_address_prefers_a_private_ipv4_and_never_has_a_token() -> None:
    address = desktop_server._gateway_public_address(
        "192.168.1.20",
        8788,
        "/api",
    )

    assert address == "https://192.168.1.20:8788/api/"
    assert "token" not in address.lower()


def test_gateway_uses_the_normalized_configured_api_prefix() -> None:
    settings = Settings(api_prefix="/v1/")

    assert settings.api_prefix == "/v1"
    assert (
        desktop_server._gateway_public_address("192.168.1.20", 8788, settings.api_prefix)
        == "https://192.168.1.20:8788/v1/"
    )


def test_gateway_api_prefix_rejects_unsafe_or_ambiguous_paths() -> None:
    assert Settings(api_prefix="/").api_prefix == ""
    for value in ("api", "//api", "/../api", "/api?token=x", "/api#x", "/api%2Fv1", "/api\\v1"):
        with pytest.raises(ValueError):
            Settings(api_prefix=value)


def test_gateway_rejects_non_private_addresses() -> None:
    try:
        desktop_server._gateway_public_address(
            "8.8.8.8",
            8788,
            "/api",
        )
    except desktop_server.MobileGatewayNetworkUnavailableError as error:
        assert "private IPv4 LAN address" in str(error)
    else:
        raise AssertionError("an IPv6-only hostname was incorrectly published on IPv4")


def test_gateway_ignores_vpn_and_virtual_interfaces_and_prefers_default_en() -> None:
    selected = desktop_server._select_private_lan_interface(
        (
            desktop_server.MobileGatewayInterface("utun4", "10.8.0.2", True),
            desktop_server.MobileGatewayInterface("bridge0", "192.168.64.1", False),
            desktop_server.MobileGatewayInterface("en0", "192.168.1.44", False),
        )
    )
    assert selected.name == "en0"
    assert selected.ipv4_address == "192.168.1.44"

    default_selected = desktop_server._select_private_lan_interface(
        (
            desktop_server.MobileGatewayInterface("en0", "192.168.1.44", False),
            desktop_server.MobileGatewayInterface("en5", "10.20.1.8", True),
        )
    )
    assert default_selected.name == "en5"


def test_interface_discovery_uses_only_local_physical_en_addresses(monkeypatch) -> None:
    monkeypatch.setattr(desktop_server.sys, "platform", "darwin")
    monkeypatch.setattr(desktop_server, "_default_route_interface", lambda: "en0")
    ifconfig_output = """en0: flags=8863<UP,BROADCAST,RUNNING,SIMPLEX,MULTICAST>
\tinet 192.168.1.12 netmask 0xffffff00 broadcast 192.168.1.255
\tstatus: active
feth961: flags=8963<UP,BROADCAST,SMART,RUNNING,PROMISC,SIMPLEX,MULTICAST>
\tinet 192.168.196.166 netmask 0xffffff00 broadcast 192.168.196.255
\tstatus: active
utun0: flags=8051<UP,POINTOPOINT,RUNNING,MULTICAST>
\tinet 10.20.11.90 --> 10.20.11.90 netmask 0xffffffff
awdl0: flags=8943<UP,BROADCAST,RUNNING,PROMISC,SIMPLEX,MULTICAST>
\tinet 192.168.1.4 netmask 0xffffff00 broadcast 192.168.1.255
\tstatus: active
bridge0: flags=8863<UP,BROADCAST,RUNNING,SIMPLEX,MULTICAST>
\tinet 192.168.1.15 netmask 0xffffff00 broadcast 192.168.1.255
\tstatus: active
"""
    monkeypatch.setattr(
        desktop_server,
        "_run_bounded_readonly_command",
        lambda arguments, max_output_bytes: (
            ifconfig_output if arguments == ["/sbin/ifconfig", "-a"] else None
        ),
    )
    monkeypatch.setattr(
        desktop_server.socket,
        "getaddrinfo",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            AssertionError("hostname peers must never become gateway candidates")
        ),
    )

    discovered = desktop_server._private_lan_interfaces()

    assert discovered == (desktop_server.MobileGatewayInterface("en0", "192.168.1.12", True),)


def test_interface_command_output_is_bounded_and_fails_closed(monkeypatch) -> None:
    class SuccessfulResult:
        returncode = 0

    def oversized_command(*_args, **kwargs):
        kwargs["stdout"].write(b"x" * 17)
        return SuccessfulResult()

    monkeypatch.setattr(
        desktop_server.subprocess,
        "run",
        oversized_command,
    )

    assert (
        desktop_server._run_bounded_readonly_command(
            ["/sbin/ifconfig", "-a"],
            max_output_bytes=16,
        )
        is None
    )


def test_gateway_fails_closed_when_physical_interfaces_are_ambiguous() -> None:
    try:
        desktop_server._select_private_lan_interface(
            (
                desktop_server.MobileGatewayInterface("en0", "192.168.1.44", False),
                desktop_server.MobileGatewayInterface("en5", "10.20.1.8", False),
            )
        )
    except desktop_server.MobileGatewayNetworkUnavailableError as error:
        assert "reliably choose" in str(error)
    else:
        raise AssertionError("an ambiguous interface set did not fail closed")


def test_gateway_socket_binds_only_the_selected_private_address(monkeypatch) -> None:
    class FakeSocket:
        bound_to: tuple[str, int] | None = None
        backlog: int | None = None
        inheritable: bool | None = None

        def setsockopt(self, *_args) -> None:
            pass

        def bind(self, target: tuple[str, int]) -> None:
            self.bound_to = target

        def listen(self, backlog: int) -> None:
            self.backlog = backlog

        def set_inheritable(self, value: bool) -> None:
            self.inheritable = value

        def close(self) -> None:
            pass

    fake = FakeSocket()
    monkeypatch.setattr(desktop_server.socket, "socket", lambda *_args: fake)

    listener = desktop_server._bind_gateway_socket("192.168.1.44", 18443)

    assert listener is fake
    assert fake.bound_to == ("192.168.1.44", 18443)
    assert fake.backlog == socket.SOMAXCONN
    assert fake.inheritable is False


def test_https_gateway_serves_tls_and_rejects_unauthenticated_api(
    tmp_path: Path,
    monkeypatch,
) -> None:
    monkeypatch.setattr(desktop_server, "_local_mdns_hostname", lambda: "gunther-test.local")
    monkeypatch.setattr(
        desktop_server,
        "_discover_mobile_gateway_interface",
        lambda: desktop_server.MobileGatewayInterface("en0", "192.168.50.8", True),
    )

    def bind_test_loopback(_address: str, selected_port: int) -> socket.socket:
        listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        listener.bind(("127.0.0.1", selected_port))
        listener.set_inheritable(False)
        return listener

    monkeypatch.setattr(desktop_server, "_bind_gateway_socket", bind_test_loopback)
    runtime = MobileGatewayRuntime(enabled=True)
    port = reserve_port()
    handle = desktop_server._start_mobile_gateway(
        tmp_path,
        settings_for(tmp_path),
        runtime,
        port,
    )
    try:
        wait_until(lambda: runtime.snapshot().running or runtime.snapshot().error is not None)
        snapshot = runtime.snapshot()
        assert snapshot.error is None
        assert snapshot.running is True
        assert snapshot.address == f"https://192.168.50.8:{port}/api/"
        assert snapshot.ca_certificate_pem is not None

        context = ssl.create_default_context(cadata=snapshot.ca_certificate_pem)
        response = b""

        def gateway_responded() -> bool:
            nonlocal response
            try:
                with (
                    socket.create_connection(("127.0.0.1", port), timeout=0.5) as tcp,
                    context.wrap_socket(
                        tcp,
                        server_hostname="gunther-test.local",
                    ) as tls,
                ):
                    tls.sendall(
                        b"GET /api/health HTTP/1.1\r\n"
                        b"Host: gunther-test.local\r\n"
                        b"Connection: close\r\n\r\n"
                    )
                    response = tls.recv(512)
                    return bool(response)
            except OSError:
                return False

        wait_until(gateway_responded)
        assert b" 401 " in response
    finally:
        handle.stop()
    assert runtime.snapshot().running is False
    assert runtime.snapshot().error is None


def test_gateway_bind_failure_is_reported_while_loopback_app_stays_healthy(
    tmp_path: Path,
    monkeypatch,
) -> None:
    monkeypatch.setattr(desktop_server, "_local_mdns_hostname", lambda: "gunther-test.local")
    monkeypatch.setattr(
        desktop_server,
        "_discover_mobile_gateway_interface",
        lambda: desktop_server.MobileGatewayInterface("en0", "192.168.50.8", True),
    )
    port = reserve_port()
    monkeypatch.setattr(
        desktop_server,
        "_bind_gateway_socket",
        lambda _address, _port: (_ for _ in ()).throw(OSError(48, "Address already in use")),
    )
    runtime = MobileGatewayRuntime(enabled=True)
    settings = settings_for(tmp_path)
    sidecar_app = create_app(settings, mobile_gateway=runtime)
    handle = desktop_server._start_mobile_gateway(
        tmp_path,
        settings,
        runtime,
        port,
    )
    try:
        wait_until(lambda: runtime.snapshot().error is not None)
        with TestClient(sidecar_app) as client:
            health = client.get(
                "/api/health",
                headers={"X-Gunther-Token": SIDECAR_TOKEN},
            )
            gateway_status = client.get(
                "/api/mobile-gateway/status",
                headers={"X-Gunther-Token": SIDECAR_TOKEN},
            )

        assert health.status_code == 200
        assert gateway_status.status_code == 200
        assert gateway_status.json()["running"] is False
        assert f"port {port}" in gateway_status.json()["error"]
    finally:
        handle.stop()


def test_gateway_stop_timeout_is_visible_and_never_reports_running() -> None:
    runtime = MobileGatewayRuntime(enabled=True)
    runtime.started()
    handle = desktop_server.MobileGatewayHandle(runtime)
    release = threading.Event()
    thread = threading.Thread(target=release.wait, daemon=True)
    handle.attach_thread(thread)
    thread.start()
    try:
        handle.stop(timeout=0.01)
        snapshot = runtime.snapshot()
        assert snapshot.running is False
        assert snapshot.error == "HTTPS mobile gateway shutdown timed out"
    finally:
        release.set()
        thread.join(timeout=1)


def test_lan_discovery_recovery_resets_backoff_before_listener_setup(tmp_path, monkeypatch):
    online = threading.Event()
    long_wait = threading.Event()
    short_wait = threading.Event()
    delays = []
    attempts = []
    runtime = MobileGatewayRuntime(enabled=True)

    def discover():
        if not online.is_set():
            raise desktop_server.MobileGatewayNetworkUnavailableError("Offline at boot")
        return desktop_server.MobileGatewayInterface("en0", "192.168.50.8", True)

    def bind(_host, _port):
        attempts.append(runtime.snapshot())
        raise OSError(errno.EADDRINUSE, "Listener unavailable")

    monkeypatch.setattr(desktop_server, "_discover_mobile_gateway_interface", discover)
    monkeypatch.setattr(desktop_server, "_bind_gateway_socket", bind)
    controller = desktop_server.MobileGatewayController(
        tmp_path, settings_for(tmp_path), runtime, 19000, retry_delays=(5.0, 10.0, 300.0)
    )
    wait_for_wake = controller._wake.wait

    def wait(delay):
        delays.append(delay)
        if len(delays) < 3:
            return False
        if len(delays) == 3:
            long_wait.set()
        else:
            short_wait.set()
        return wait_for_wake(timeout=5)

    monkeypatch.setattr(controller._wake, "wait", wait)
    try:
        controller.start()
        assert long_wait.wait(timeout=5)
        assert delays == [5.0, 10.0, 300.0]
        assert runtime.snapshot().error == "Offline at boot"
        backoff = runtime.snapshot()
        assert backoff.phase == "retrying" and backoff.attempt == 3
        assert backoff.next_retry_at is not None and backoff.proxy_route == "direct"
        online.set()
        # The short delay must resume even if this newly selected address cannot bind.
        failure = controller.refresh()
        assert len(attempts) == 1
        assert attempts[0].mode == "lan"
        assert attempts[0].phase == "starting" and attempts[0].next_retry_at is None
        assert attempts[0].error is None and not attempts[0].running
        assert failure.error and failure.error != "Offline at boot"
        assert short_wait.wait(timeout=5)
        assert delays == [5.0, 10.0, 300.0, 5.0]
        assert runtime.snapshot().attempt == 1
    finally:
        controller.stop(timeout=1)
    assert controller._maintenance is not None and not controller._maintenance.is_alive()
    assert runtime.snapshot().next_retry_at is None


def test_gateway_controller_recovers_after_offline_start_and_rebinds_on_ip_change(
    tmp_path: Path,
    monkeypatch,
) -> None:
    monkeypatch.setattr(desktop_server, "_local_mdns_hostname", lambda: "gunther-test.local")
    current_interface: list[desktop_server.MobileGatewayInterface | None] = [None]

    def discover() -> desktop_server.MobileGatewayInterface:
        if current_interface[0] is None:
            raise desktop_server.MobileGatewayNetworkUnavailableError(
                "HTTPS mobile gateway could not find a private IPv4 LAN interface"
            )
        return current_interface[0]

    monkeypatch.setattr(desktop_server, "_discover_mobile_gateway_interface", discover)

    bound_addresses: list[str] = []

    def bind_test_loopback(address: str, selected_port: int) -> socket.socket:
        bound_addresses.append(address)
        listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        listener.bind(("127.0.0.1", selected_port))
        listener.listen(socket.SOMAXCONN)
        listener.set_inheritable(False)
        return listener

    monkeypatch.setattr(desktop_server, "_bind_gateway_socket", bind_test_loopback)
    runtime = MobileGatewayRuntime(enabled=True)
    port = reserve_port()
    controller = desktop_server.MobileGatewayController(
        tmp_path,
        settings_for(tmp_path),
        runtime,
        port,
    )
    try:
        controller.start()
        wait_until(lambda: runtime.snapshot().error is not None)
        assert runtime.snapshot().running is False

        # Joining Wi-Fi lets refresh bring the gateway online.
        current_interface[0] = desktop_server.MobileGatewayInterface("en0", "192.168.50.8", True)
        started = controller.refresh()
        assert started.running is True
        assert started.error is None
        assert started.address == f"https://192.168.50.8:{port}/api/"
        first_ca = started.ca_fingerprint
        assert first_ca is not None
        assert bound_addresses == ["192.168.50.8"]

        # Refreshing while on the same IP does not restart the listener.
        unchanged = controller.refresh()
        assert unchanged.running is True
        assert bound_addresses == ["192.168.50.8"]

        # Switching Wi-Fi / DHCP IP rebinds and preserves the persistent CA.
        current_interface[0] = desktop_server.MobileGatewayInterface("en0", "10.0.1.9", True)
        rebound = controller.refresh()
        assert rebound.running is True
        assert rebound.address == f"https://10.0.1.9:{port}/api/"
        assert rebound.ca_fingerprint == first_ca
        assert bound_addresses == ["192.168.50.8", "10.0.1.9"]

        # Losing the LAN interface stops the stale listener cleanly.
        current_interface[0] = None
        offline = controller.refresh()
        assert offline.running is False
        assert offline.error is not None
    finally:
        controller.stop()
    assert runtime.snapshot().running is False


def test_saving_a_relay_waits_for_the_probe_to_release_its_reverse_port(
    tmp_path: Path, monkeypatch,
) -> None:
    settings = settings_for(tmp_path)
    runtime = MobileGatewayRuntime(enabled=True)
    store = ServiceSettingsStore(tmp_path / "service-settings.json")
    url = "https://relay.example.net"
    draft = {
        "url": url, "publicUrl": "https://phone.example.net:8443",
        "token": "synthetic-draft-credential",
    }
    headers = {"X-Gunther-Token": SIDECAR_TOKEN}
    held = threading.Event()
    release = threading.Event()
    waiting = threading.Event()
    occupied = set()
    binds = []
    wait_for_probe = runtime.wait_for_relay_probe

    def signal_start(endpoint, stopping):
        waiting.set()
        wait_for_probe(endpoint, stopping)

    class ExclusiveRelay:
        running = False

        def start(self, control, _token, remote, _local, **kwargs):
            self.binding = control, remote
            assert self.binding not in occupied, "a controller startup collided with the probe"
            occupied.add(self.binding)
            self.running = True
            if "connect_timeout" in kwargs:
                binds.append("probe")
                held.set()
                assert release.wait(timeout=10)
            else:
                binds.append("gateway")

        def stop(self, timeout=5.0):
            if self.running:
                occupied.remove(self.binding)
                self.running = False

        def is_running(self):
            return self.running

    bind = desktop_server._bind_loopback_socket
    monkeypatch.setattr(desktop_server, "_bind_loopback_socket", lambda _port: bind(0))
    monkeypatch.setattr(desktop_server, "ChiselTunnel", ExclusiveRelay)
    monkeypatch.setattr(relay_tunnel, "ChiselTunnel", ExclusiveRelay)
    monkeypatch.setattr(runtime, "wait_for_relay_probe", signal_start)
    controller = desktop_server.MobileGatewayController(
        tmp_path, settings, runtime, 19000, store
    )
    app = create_app(
        settings, mobile_gateway=runtime, service_settings=store, background_tasks=False,
    )
    try:
        with TestClient(app) as client, ThreadPoolExecutor(max_workers=2) as pool:
            path = "/api/mobile-gateway/relay"
            probe = pool.submit(client.post, f"{path}/test", headers=headers, json=draft)
            try:
                assert held.wait(timeout=5)
                save = pool.submit(client.put, path, headers=headers, json=draft)
                assert waiting.wait(timeout=5)
                assert runtime.snapshot().phase == "starting"
                assert not save.done() and binds == ["probe"]
            finally:
                release.set()
            assert probe.result(timeout=5).raise_for_status().json()["ok"]
            assert save.result(timeout=10).raise_for_status().json()["enabled"]
            assert runtime.snapshot().running and binds == ["probe", "gateway"]
            assert occupied == {(url, 8443)}
    finally:
        release.set()
        controller.stop()
    assert not occupied


def test_relay_binds_only_loopback_and_refreshes_the_transport_and_leaf(
    tmp_path: Path, monkeypatch
) -> None:
    lan_ipv4 = "192.168.50.8"
    lan_enabled = False

    def discover() -> desktop_server.MobileGatewayInterface:
        assert lan_enabled, "relay mode must not attempt LAN discovery"
        return desktop_server.MobileGatewayInterface("en0", lan_ipv4, True)

    monkeypatch.setattr(desktop_server, "_local_mdns_hostname", lambda: "gunther-test.local")
    monkeypatch.setattr(desktop_server, "_discover_mobile_gateway_interface", discover)

    bind_loopback = desktop_server._bind_loopback_socket
    requested_binds: list[tuple[str, int]] = []
    listeners: list[socket.socket] = []
    runtime = MobileGatewayRuntime(enabled=True)

    def assert_local_health_response() -> None:
        ca_certificate = runtime.snapshot().ca_certificate_pem
        assert ca_certificate is not None
        context = ssl.create_default_context(cadata=ca_certificate)
        with (
            socket.create_connection(listeners[-1].getsockname(), timeout=2) as tcp,
            context.wrap_socket(tcp, server_hostname="phone.example.net") as tls,
        ):
            tls.sendall(b"GET /api/health HTTP/1.1\r\nHost: phone.example.net\r\n\r\n")
            assert b" 401 " in tls.recv(512)

    def bind_for_test(host: str, port: int) -> socket.socket:
        requested_binds.append((host, port))
        listener = bind_loopback(0)
        listeners.append(listener)
        return listener

    monkeypatch.setattr(
        desktop_server, "_bind_loopback_socket", lambda port: bind_for_test("127.0.0.1", port)
    )
    monkeypatch.setattr(desktop_server, "_bind_gateway_socket", bind_for_test)
    tunnels = []
    starts = []

    class FakeChiselTunnel:
        running = False

        def __init__(self) -> None:
            tunnels.append(self)

        def start(
            self, control_url, token, remote_port, local_port, *, on_disconnect, on_state_change
        ) -> None:
            assert not runtime.snapshot().running
            assert runtime.snapshot().mode == "relay"
            assert_local_health_response()
            self.on_disconnect = on_disconnect
            self.on_state_change = on_state_change
            self.running = True
            starts.append((control_url, token, remote_port, local_port))

        def stop(self, timeout: float = 5.0) -> None:
            self.running = False

        def is_running(self) -> bool:
            return self.running

    monkeypatch.setattr(desktop_server, "ChiselTunnel", FakeChiselTunnel)
    control_url = "https://relay.example.net"
    public_url = "https://phone.example.net:8443"
    token = "synthetic-relay-token-1"
    store = ServiceSettingsStore(tmp_path / "service-settings.json")
    store.save_relay(url=control_url, token=token, public_url=public_url)
    controller = desktop_server.MobileGatewayController(
        tmp_path, settings_for(tmp_path), runtime, 19000, store
    )
    leaf_path = (
        tmp_path / desktop_server.MOBILE_GATEWAY_PKI_DIR_NAME
        / mobile_gateway_pki.SERVER_CERTIFICATE_FILE_NAME
    )

    try:
        controller.start()
        first = controller.refresh()
        assert first.running and first.error is None
        assert first.mode == "relay"
        assert first.address == f"{public_url}/api/"
        assert starts == [(control_url, token, 8443, 8788)]
        assert requested_binds == [("127.0.0.1", 8788)]
        assert token not in repr(first)
        leaf = x509.load_pem_x509_certificate(leaf_path.read_bytes())
        san = leaf.extensions.get_extension_for_class(x509.SubjectAlternativeName).value
        assert san.get_values_for_type(x509.DNSName) == ["phone.example.net"]
        assert san.get_values_for_type(x509.IPAddress) == []
        assert leaf.subject.get_attributes_for_oid(x509.NameOID.COMMON_NAME)[0].value == (
            "phone.example.net"
        )

        assert controller.refresh() == first
        assert len(tunnels) == 1

        tunnels[0].running = False
        tunnels[0].on_state_change(False, "The relay connection dropped. Reconnecting.")
        assert not runtime.snapshot().running
        assert runtime.snapshot().phase == "retrying" and runtime.snapshot().next_retry_at is None
        assert runtime.snapshot().error == "The relay connection dropped. Reconnecting."
        assert controller.refresh().phase == "retrying"
        assert len(tunnels) == 1
        assert_local_health_response()
        tunnels[0].running = True
        tunnels[0].on_state_change(True, None)
        assert runtime.snapshot().phase == "running"
        assert runtime.snapshot() == first

        tunnels[0].running = False
        tunnels[0].on_disconnect("The relay tunnel stopped unexpectedly")
        assert runtime.snapshot().running is False
        assert runtime.snapshot().error == "The relay tunnel stopped unexpectedly"
        assert controller.refresh().running
        assert listeners[0].fileno() == -1

        rotated = "synthetic-relay-token-2"
        store.save_relay(url=control_url, token=rotated, public_url=public_url)
        barrier = threading.Barrier(4)

        def refresh_concurrently():
            barrier.wait(timeout=5)
            return controller.refresh()

        with ThreadPoolExecutor(max_workers=4) as workers:
            refreshed = [workers.submit(refresh_concurrently) for _ in range(4)]
            assert all(result.result(timeout=5).running for result in refreshed)
        assert len(starts) == 3
        assert starts[-1] == (control_url, rotated, 8443, 8788)
        assert not tunnels[1].is_running()
        assert listeners[1].fileno() == -1

        lan_enabled = True
        store.save_relay(url=None)
        lan = controller.refresh()
        assert lan.running and lan.mode == "lan"
        assert lan.address == f"https://{lan_ipv4}:19000/api/"
        assert lan.ca_fingerprint == first.ca_fingerprint
        assert requested_binds[-1] == (lan_ipv4, 19000)
        assert not tunnels[-1].is_running()

        lan_leaf = x509.load_pem_x509_certificate(leaf_path.read_bytes())
        checked_expiry = []

        def needs_renewal(expires_at) -> bool:
            checked_expiry.append(expires_at)
            return expires_at == lan_leaf.not_valid_after_utc

        monkeypatch.setattr(desktop_server, "leaf_needs_renewal", needs_renewal)
        monkeypatch.setattr(mobile_gateway_pki, "leaf_needs_renewal", needs_renewal)
        rebound = controller.refresh()
        renewed_leaf = x509.load_pem_x509_certificate(leaf_path.read_bytes())
        assert rebound.running and rebound.ca_fingerprint == first.ca_fingerprint
        assert checked_expiry[0] == lan_leaf.not_valid_after_utc
        assert renewed_leaf.serial_number != lan_leaf.serial_number
        assert requested_binds[-2:] == [(lan_ipv4, 19000), (lan_ipv4, 19000)]
        assert listeners[-2].fileno() == -1
    finally:
        controller.stop()
    assert all(listener.fileno() == -1 for listener in listeners)
    assert not runtime.snapshot().running


def test_relay_startup_reports_unknown_route_for_a_rejected_proxy(tmp_path, monkeypatch, caplog):
    monkeypatch.setenv("HTTPS_PROXY", "http://user:private-password@proxy.example.net:3128")
    monkeypatch.setenv("NO_PROXY", "unrelated.example.net")
    store = ServiceSettingsStore(tmp_path / "service-settings.json")
    store.save_relay(url="https://relay.example.net", token="synthetic-relay-token")
    runtime = MobileGatewayRuntime(enabled=True)
    handle = desktop_server._start_mobile_gateway(
        tmp_path, settings_for(tmp_path), runtime, 19000, store
    )
    try:
        assert handle.wait_settled()
        snapshot = runtime.snapshot()
        assert snapshot.mode == "relay" and snapshot.phase == "error"
        assert snapshot.proxy_route == "unknown"
        assert snapshot.error and "Authenticated proxies" in snapshot.error
        for secret in ("private-password", "proxy.example.net"):
            assert secret not in snapshot.error and secret not in caplog.text
    finally:
        handle.stop()


def test_relay_rejects_an_occupied_port_without_falling_back(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("HTTPS_PROXY", "http://proxy.example.net:3128")
    monkeypatch.setenv("NO_PROXY", "unrelated.example.net")

    def occupied(port: int) -> socket.socket:
        assert port == 8788
        raise OSError(errno.EADDRINUSE, "Address already in use")

    monkeypatch.setattr(desktop_server, "_bind_loopback_socket", occupied)
    monkeypatch.setattr(
        desktop_server,
        "_bind_loopback_socket_or_any",
        lambda port: pytest.fail(f"relay tried to use a fallback for port {port}"),
    )
    store = ServiceSettingsStore(tmp_path / "service-settings.json")
    store.save_relay(url="https://relay.example.net", token="synthetic-relay-token")
    runtime = MobileGatewayRuntime(enabled=True)
    handle = desktop_server._start_mobile_gateway(
        tmp_path, settings_for(tmp_path), runtime, 19000, store
    )
    try:
        assert handle.wait_settled()
        snapshot = runtime.snapshot()
        assert snapshot.mode == "relay"
        assert snapshot.proxy_route == "proxy (http://proxy.example.net:3128)"
        assert snapshot.address is None
        assert not snapshot.running
        assert snapshot.error is not None and "port 8788" in snapshot.error
    finally:
        handle.stop()


@pytest.mark.parametrize(
    ("contents", "expected_error"),
    [
        (
            json.dumps({"relay": {"url": "http://relay.example.net"}}),
            "Saved relay settings are invalid.",
        ),
        ('{"relay":', "Saved relay settings could not be read."),
    ],
    ids=["invalid-relay", "truncated-settings"],
)
def test_invalid_saved_relay_never_discovers_lan(
    tmp_path: Path, monkeypatch, contents, expected_error
) -> None:
    path = tmp_path / "service-settings.json"
    path.write_text(contents, encoding="utf-8")
    store = ServiceSettingsStore(path)
    monkeypatch.setattr(
        desktop_server,
        "_discover_mobile_gateway_interface",
        lambda: pytest.fail("invalid saved relay must fail closed"),
    )
    runtime = MobileGatewayRuntime(enabled=True)
    controller = desktop_server.MobileGatewayController(
        tmp_path, settings_for(tmp_path), runtime, 19000, store
    )
    try:
        controller.start()
        wait_until(lambda: runtime.snapshot().phase == "retrying")
        initial = runtime.snapshot()
        assert initial.mode == "relay"
        assert initial.proxy_route == "unknown"
        assert initial.error == store.relay_error()
        assert initial.error is not None and initial.error.startswith(expected_error)
        assert not initial.running and initial.address is None
        assert controller.refresh() == initial
        assert path.read_text(encoding="utf-8") == contents
    finally:
        controller.stop()


@pytest.mark.parametrize("failure_phase", ["config", "chisel"])
def test_failed_relay_start_disposes_gateway_resources(tmp_path: Path, monkeypatch, failure_phase):
    store = ServiceSettingsStore(tmp_path / "service-settings.json")
    store.save_relay(url="https://relay.example.net", token="synthetic-relay-token")
    bind = desktop_server._bind_loopback_socket
    monkeypatch.setattr(desktop_server, "_bind_loopback_socket", lambda _port: bind(0))
    calls = []

    def fail_start(*_args, **_kwargs):
        calls.append(len(store._listeners))
        raise desktop_server.ChiselTunnelError("Relay test failure")

    if failure_phase == "config":
        monkeypatch.setattr(desktop_server.uvicorn.Config, "load", fail_start)
    else:
        monkeypatch.setattr(desktop_server.ChiselTunnel, "start", fail_start)

    runtime = MobileGatewayRuntime(enabled=True)
    controller = desktop_server.MobileGatewayController(
        tmp_path, settings_for(tmp_path), runtime, 19000, store
    )
    try:
        for _ in range(3):
            failed = controller.refresh()
            assert not failed.running
            assert failed.error == "Relay test failure"
            assert not store._listeners
        assert calls == [1, 1, 1]
    finally:
        controller.stop()


def test_relay_logs_only_changes_in_failure_and_readiness(tmp_path, monkeypatch, caplog):
    caplog.set_level(logging.INFO, logger="gunther.desktop_server")
    store = ServiceSettingsStore(tmp_path / "service-settings.json")
    store.save_relay(url="https://relay.example.net", token="synthetic-relay-token")
    bind = desktop_server._bind_loopback_socket
    monkeypatch.setattr(desktop_server, "_bind_loopback_socket", lambda _port: bind(0))
    unreachable = "Could not reach the relay server."
    lookup_failed = "Could not resolve the relay server address."
    failure = unreachable
    callbacks = []

    def connect(*_args, on_state_change, **_kwargs):
        if failure is not None:
            raise desktop_server.ChiselTunnelError(failure)
        callbacks.append(on_state_change)

    monkeypatch.setattr(desktop_server.ChiselTunnel, "start", connect)
    monkeypatch.setattr(desktop_server.ChiselTunnel, "is_running", lambda _self: failure is None)
    runtime = MobileGatewayRuntime(enabled=True)
    controller = desktop_server.MobileGatewayController(
        tmp_path, settings_for(tmp_path), runtime, 19000, store
    )
    try:
        for _ in range(3):
            assert controller.refresh().error == unreachable

        failure = lookup_failed
        assert controller.refresh().error == lookup_failed
        assert controller.refresh().error == lookup_failed

        failure = None
        assert controller.refresh().running
        assert controller.refresh().running
        assert len(callbacks) == 1
        assert runtime.snapshot().error is None

        failure = lookup_failed
        callbacks[0](False, failure)
        callbacks[0](False, failure)
        assert runtime.snapshot().error == failure
        assert not runtime.snapshot().running
    finally:
        controller.stop()
    assert runtime.snapshot().error is None
    assert [
        (record.levelname, record.getMessage())
        for record in caplog.records
        if record.name == "gunther.desktop_server"
    ] == [
        ("WARNING", f"HTTPS mobile gateway stopped: {unreachable}"),
        ("WARNING", f"HTTPS mobile gateway stopped: {lookup_failed}"),
        ("INFO", "HTTPS mobile gateway listening in relay mode"),
        ("WARNING", f"HTTPS mobile gateway stopped: {lookup_failed}"),
    ]


def test_relay_background_retry_keeps_error_until_connection_settles(tmp_path, monkeypatch):
    monkeypatch.setenv("HTTPS_PROXY", "http://Proxy.Example.Net:8080/")
    monkeypatch.setenv("NO_PROXY", "unrelated.example.net")
    store = ServiceSettingsStore(tmp_path / "service-settings.json")
    store.save_relay(url="https://relay.example.net", token="synthetic-relay-token")
    runtime = MobileGatewayRuntime(enabled=True)
    original = "Could not reach the relay server."
    changed = "Could not resolve the relay server address."
    starting_errors = []
    connecting = threading.Event()
    release = threading.Event()
    bind = desktop_server._bind_loopback_socket

    def bind_for_test(_port):
        starting_errors.append(runtime.snapshot().error)
        return bind(0)

    def connect(*_args, **_kwargs):
        if len(starting_errors) == 1:
            raise desktop_server.ChiselTunnelError(original)
        connecting.set()
        assert release.wait(timeout=5)
        raise desktop_server.ChiselTunnelError(changed)

    monkeypatch.setattr(desktop_server, "_bind_loopback_socket", bind_for_test)
    monkeypatch.setattr(desktop_server.ChiselTunnel, "start", connect)
    controller = desktop_server.MobileGatewayController(
        tmp_path, settings_for(tmp_path), runtime, 19000, store, retry_delays=(0.02, 60.0)
    )
    before_refresh = []
    refresh = controller.refresh

    def observe_refresh():
        before_refresh.append(runtime.snapshot())
        return refresh()

    monkeypatch.setattr(controller, "refresh", observe_refresh)
    try:
        # Let the first failure settle before starting the maintenance timer.
        assert refresh().phase == "error"
        controller.start()
        assert connecting.wait(timeout=5)
        assert before_refresh[0].phase == "retrying" and before_refresh[0].next_retry_at is None
        assert starting_errors == [None, original]
        retry = runtime.snapshot()
        assert retry.mode == "relay"
        assert retry.phase == "starting" and retry.next_retry_at is None
        assert retry.proxy_route == "proxy (http://proxy.example.net:8080)"
        assert retry.address is not None
        assert not retry.running
        assert retry.error == original
        release.set()
        wait_until(lambda: runtime.snapshot().error == changed)
        wait_until(lambda: runtime.snapshot().phase == "retrying")
        assert runtime.snapshot().attempt == 2
        assert runtime.snapshot().proxy_route == retry.proxy_route
    finally:
        release.set()
        controller.stop()
    assert runtime.snapshot().error is None


def test_control_port_change_clears_failure_before_listener_setup(tmp_path, monkeypatch):
    store = ServiceSettingsStore(tmp_path / "service-settings.json")
    public_url = "https://phone.example.net:8443"
    token = "synthetic-relay-token"
    store.save_relay(url="https://relay.example.net:9443", token=token, public_url=public_url)
    runtime = MobileGatewayRuntime(enabled=True)
    attempts = []

    def bind_for_test(_port):
        attempts.append(runtime.snapshot())
        raise OSError(errno.EADDRINUSE, "Listener unavailable")

    monkeypatch.setattr(desktop_server, "_bind_loopback_socket", bind_for_test)
    controller = desktop_server.MobileGatewayController(
        tmp_path, settings_for(tmp_path), runtime, 19000, store
    )
    try:
        first = controller.refresh()
        assert first.error and first.address is None
        assert controller.refresh().error == first.error
        assert attempts[1].error == first.error
        store.save_relay(url="https://relay.example.net:9444", token=token, public_url=public_url)
        # The new attempt can fail identically. Check its state before bind fails again.
        assert controller.refresh().error == first.error
        assert [attempt.error for attempt in attempts] == [None, first.error, None]
        assert all(attempt.address is None for attempt in attempts)
        assert token not in repr(attempts)
        assert "relay.example.net" not in repr(attempts)
        assert public_url not in repr(attempts)
    finally:
        controller.stop()


def test_gateway_maintenance_retries_and_renews_the_leaf(tmp_path: Path, monkeypatch) -> None:
    online = threading.Event()
    attempts = []

    def discover() -> desktop_server.MobileGatewayInterface:
        attempts.append(online.is_set())
        if not attempts[-1]:
            raise desktop_server.MobileGatewayNetworkUnavailableError("Offline at boot")
        return desktop_server.MobileGatewayInterface("en0", "192.168.50.8", True)

    monkeypatch.setattr(desktop_server, "_discover_mobile_gateway_interface", discover)
    bind = desktop_server._bind_loopback_socket
    monkeypatch.setattr(desktop_server, "_bind_gateway_socket", lambda _host, _port: bind(0))
    runtime = MobileGatewayRuntime(enabled=True)
    controller = desktop_server.MobileGatewayController(
        tmp_path,
        settings_for(tmp_path),
        runtime,
        19000,
        retry_delays=(0.02, 0.04, 0.08),
        renewal_interval=0.05,
    )
    leaf_path = (
        tmp_path / desktop_server.MOBILE_GATEWAY_PKI_DIR_NAME
        / mobile_gateway_pki.SERVER_CERTIFICATE_FILE_NAME
    )

    def leaf_serial() -> int:
        return x509.load_pem_x509_certificate(leaf_path.read_bytes()).serial_number

    try:
        controller.start()
        wait_until(lambda: len(attempts) >= 2 and runtime.snapshot().error == "Offline at boot")
        assert not runtime.snapshot().running
        online.set()
        wait_until(lambda: runtime.snapshot().running)
        initial_serial = leaf_serial()
        initial_ca = runtime.snapshot().ca_fingerprint
        assert initial_ca

        expiring = threading.Event()

        def renew_once(_expires_at) -> bool:
            renewal_due = expiring.is_set()
            expiring.clear()
            return renewal_due

        monkeypatch.setattr(desktop_server, "leaf_needs_renewal", lambda _: expiring.is_set())
        monkeypatch.setattr(mobile_gateway_pki, "leaf_needs_renewal", renew_once)
        expiring.set()
        wait_until(lambda: runtime.snapshot().running and leaf_serial() != initial_serial)
        assert runtime.snapshot().ca_fingerprint == initial_ca
    finally:
        controller.stop()
    assert controller._maintenance is not None and not controller._maintenance.is_alive()
    assert not runtime.snapshot().running


@pytest.mark.parametrize("recovery", ["manual", "new-binding", "self-recovery", "terminal-exit"])
def test_recovery_resets_gateway_backoff(tmp_path, monkeypatch, recovery):
    store = ServiceSettingsStore(tmp_path / "service-settings.json")
    store.save_relay(url="https://relay.example.net", token="synthetic-relay-token")
    bind = desktop_server._bind_loopback_socket
    monkeypatch.setattr(desktop_server, "_bind_loopback_socket", lambda _port: bind(0))
    online = threading.Event()
    disconnects = []
    state_changes = []

    def connect(*_args, on_disconnect, on_state_change, **_kwargs):
        if not online.is_set():
            raise desktop_server.ChiselTunnelError("Could not reach the relay server.")
        disconnects.append(on_disconnect)
        state_changes.append(on_state_change)

    monkeypatch.setattr(desktop_server.ChiselTunnel, "start", connect)
    monkeypatch.setattr(desktop_server.ChiselTunnel, "is_running", lambda _self: online.is_set())
    runtime = MobileGatewayRuntime(enabled=True)
    controller = desktop_server.MobileGatewayController(
        tmp_path, settings_for(tmp_path), runtime, 19000, store,
        retry_delays=(5.0, 10.0, 300.0), renewal_interval=60.0,
    )
    clock = 0.0
    delays = []
    backing_off = threading.Event()
    polling = threading.Event()
    callbacks_done = threading.Event()
    advance = threading.Event()
    wait_for_wake = controller._wake.wait

    def wait(delay):
        nonlocal clock
        if wait_for_wake(timeout=0):
            return True
        delays.append(delay)
        if len(delays) == 3:
            # The old renewal deadline passes while maintenance is in the long wait.
            clock += 120
            backing_off.set()
            if recovery in ("self-recovery", "terminal-exit"):
                # Both callbacks can arrive before maintenance gets to inspect readiness.
                assert callbacks_done.wait(timeout=5)
            return wait_for_wake(timeout=5)
        if len(delays) == 4:
            polling.set()
            assert advance.wait(timeout=5)
        elif len(delays) > 4:
            return wait_for_wake(timeout=5)
        clock += delay
        return False

    monkeypatch.setattr(desktop_server, "time", SimpleNamespace(monotonic=lambda: clock))
    monkeypatch.setattr(controller._wake, "wait", wait)
    try:
        # Settle the initial target selection before advancing the maintenance clock.
        if recovery in ("self-recovery", "terminal-exit"):
            online.set()
            assert controller.refresh().running
            online.clear()
            state_changes[0](False, "The relay connection dropped. Reconnecting.")
        else:
            assert controller.refresh().error == "Could not reach the relay server."
        assert not runtime.snapshot().running
        controller.start()
        assert backing_off.wait(timeout=5)
        assert delays == [5.0, 10.0, 300.0]
        if recovery == "new-binding":
            store.save_relay(url="https://next.example.net", token="synthetic-relay-token")
            assert not controller.refresh().running
        elif recovery == "manual":
            online.set()
            assert controller.refresh().running
        else:
            online.set()
            if recovery == "self-recovery":
                state_changes[0](True, None)
                assert runtime.snapshot().running
                assert controller._wake.is_set()
            disconnects[0]("The relay tunnel stopped unexpectedly (exit status 23)")
            assert controller._wake.is_set()
            callbacks_done.set()
        assert polling.wait(timeout=5)
        assert delays[-1] == 5.0
        if recovery == "new-binding":
            online.set()
        elif recovery == "manual":
            disconnects[0]("The relay tunnel stopped unexpectedly (exit status 23)")
        assert not runtime.snapshot().running
        advance.set()
        wait_until(lambda: runtime.snapshot().running)
        assert len(disconnects) == (1 if recovery == "new-binding" else 2)
        assert clock == 140.0
    finally:
        callbacks_done.set()
        advance.set()
        controller.stop(timeout=1)
    assert controller._maintenance is not None and not controller._maintenance.is_alive()


def test_gateway_maintenance_recovers_from_a_refresh_oserror(tmp_path: Path, monkeypatch, caplog):
    offline = threading.Event()
    failures = []

    def discover() -> desktop_server.MobileGatewayInterface:
        if offline.is_set():
            failures.append(time.monotonic())
            raise OSError(errno.EIO, "synthetic private discovery detail")
        return desktop_server.MobileGatewayInterface("en0", "192.168.50.8", True)

    monkeypatch.setattr(desktop_server, "_discover_mobile_gateway_interface", discover)
    bind = desktop_server._bind_loopback_socket
    listeners = []

    def bind_for_test(_host: str, _port: int) -> socket.socket:
        listener = bind(0)
        listeners.append(listener)
        return listener

    monkeypatch.setattr(desktop_server, "_bind_gateway_socket", bind_for_test)
    runtime = MobileGatewayRuntime(enabled=True)
    controller = desktop_server.MobileGatewayController(
        tmp_path,
        settings_for(tmp_path),
        runtime,
        19000,
        retry_delays=(0.02, 0.04),
        renewal_interval=0.05,
    )
    try:
        controller.start()
        wait_until(lambda: runtime.snapshot().running)
        initial = runtime.snapshot()

        offline.set()
        wait_until(lambda: len(failures) >= 3)
        failure = runtime.snapshot()
        assert not failure.running
        assert failure.error == (
            f"HTTPS mobile gateway could not bind port 19000: {os.strerror(errno.EIO)}"
        )
        def gateway_warnings():
            return [
                record.getMessage() for record in caplog.records
                if record.name == "gunther.desktop_server" and record.levelno == logging.WARNING
            ]

        warning = f"HTTPS mobile gateway refresh failed: {failure.error}"
        assert gateway_warnings() == [warning]
        offline.clear()
        wait_until(lambda: runtime.snapshot().running)
        assert runtime.snapshot() == initial
        assert len(listeners) == 1
        offline.set()
        wait_until(lambda: runtime.snapshot().error == failure.error)
        assert gateway_warnings() == [warning, warning]
        assert "synthetic private discovery detail" not in caplog.text
    finally:
        offline.clear()
        controller.stop()


@pytest.mark.skipif(os.name == "nt", reason="Uses a POSIX script and a child ignoring SIGTERM")
def test_forced_parent_stop_reaps_chisel_while_refresh_is_busy(tmp_path: Path, monkeypatch) -> None:
    pid_file = tmp_path / "client-pid"
    chisel = tmp_path / "chisel"
    chisel.write_text(f"#!{sys.executable}\n" + dedent(f"""
        import os
        import signal
        import time
        from pathlib import Path

        signal.signal(signal.SIGTERM, signal.SIG_IGN)
        Path({str(pid_file)!r}).write_text(str(os.getpid()))
        print('client: Connected', flush=True)
        while True:
            time.sleep(0.05)
    """).lstrip(), encoding="utf-8")
    chisel.chmod(0o700)
    monkeypatch.setenv("GUNTHER_CHISEL_BIN", str(chisel))
    bind = desktop_server._bind_loopback_socket
    monkeypatch.setattr(desktop_server, "_bind_loopback_socket", lambda _port: bind(0))
    store = ServiceSettingsStore(tmp_path / "service-settings.json")
    store.save_relay(url="https://relay.example.net", token="synthetic-relay-token")
    runtime = MobileGatewayRuntime(enabled=True)
    controller = desktop_server.MobileGatewayController(
        tmp_path, settings_for(tmp_path), runtime, 19000, store
    )
    server = SimpleNamespace(should_exit=False)
    exited = threading.Event()
    status_codes = []

    def exit_now(code: int) -> None:
        status_codes.append(code)
        exited.set()

    try:
        controller.start()
        wait_until(lambda: runtime.snapshot().running)
        pid = int(pid_file.read_text(encoding="utf-8"))
        read_fd, write_fd = os.pipe()
        try:
            with controller._lock:
                desktop_server._stop_when_app_is_gone(
                    server,
                    parent_pid=os.getppid(),
                    stdin_fd=read_fd,
                    forced_after=0.02,
                    exit_now=exit_now,
                    on_force_stop=controller.force_stop,
                )
                os.close(write_fd)
                assert exited.wait(3)
                assert server.should_exit
                assert status_codes == [0]
                with pytest.raises(ChildProcessError):
                    os.waitpid(pid, os.WNOHANG)
        finally:
            os.close(read_fd)
    finally:
        controller.stop()


def test_mobile_gateway_sets_keep_alive_above_client_idle_pool(
    tmp_path: Path, monkeypatch
) -> None:
    captured_configs: list[desktop_server.uvicorn.Config] = []

    class FakeServer:
        def __init__(self, config, _on_started) -> None:
            captured_configs.append(config)
            self.should_exit = False
            self.startup_error = None

        def run(self, sockets=None) -> None:
            return None

    class FakeListener:
        def close(self) -> None:
            return None

    monkeypatch.setattr(desktop_server, "_bind_loopback_socket", lambda _port: FakeListener())
    monkeypatch.setattr(desktop_server, "_GatewayUvicornServer", FakeServer)
    store = ServiceSettingsStore(tmp_path / "service-settings.json")
    store.save_relay(url="https://relay.example.net", token="synthetic-relay-token")
    runtime = MobileGatewayRuntime(enabled=True)
    handle = desktop_server._start_mobile_gateway(
        tmp_path, settings_for(tmp_path), runtime, 19000, store
    )
    try:
        assert handle.wait_settled()
        assert len(captured_configs) == 1
        assert (
            captured_configs[0].timeout_keep_alive
            == desktop_server.MOBILE_GATEWAY_KEEP_ALIVE_SECONDS
        )
    finally:
        handle.stop()
