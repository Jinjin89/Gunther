import json
import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
from pathlib import Path
from queue import Queue
from textwrap import dedent

import pytest

from gunther import relay_tunnel
from gunther.relay_tunnel import (
    ChiselTunnel,
    ChiselTunnelError,
    RelayEndpoint,
    derive_relay_endpoint,
)

CONTROL_URL = "https://relay.example.net"
TEST_TOKEN = "synthetic-relay-token-1"


@pytest.mark.parametrize(
    ("public_url", "prefix", "public_address", "hostname", "port"),
    [
        (None, "/api", "https://relay.example.net:6100/api/", "relay.example.net", 6100),
        (
            "https://relay.example.net:8443/",
            "/v2/",
            "https://relay.example.net:8443/v2/",
            "relay.example.net",
            8443,
        ),
        (
            "https://Phone.Relay.Example.net",
            "/api",
            "https://phone.relay.example.net/api/",
            "phone.relay.example.net",
            6100,
        ),
        (
            "https://phone.relay.example.net:443/",
            "/",
            "https://phone.relay.example.net/",
            "phone.relay.example.net",
            6100,
        ),
        (
            "https://faß.example",
            "/api",
            "https://xn--fa-hia.example/api/",
            "xn--fa-hia.example",
            6100,
        ),
    ],
)
def test_derive_relay_endpoint(public_url, prefix, public_address, hostname, port) -> None:
    assert derive_relay_endpoint("https://Relay.Example.net/", public_url, prefix) == RelayEndpoint(
        CONTROL_URL, public_address, hostname, port
    )


def test_relay_endpoint_rejects_a_url_containing_credentials() -> None:
    with pytest.raises(ChiselTunnelError, match="Relay URL must be an HTTPS origin") as rejected:
        derive_relay_endpoint(f"https://user:{TEST_TOKEN}@relay.example.net", None, "/api")
    assert TEST_TOKEN not in str(rejected.value)


def test_dev_chisel_discovery_prefers_override_then_cache_then_path(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(relay_tunnel.sys, "platform", "linux")
    monkeypatch.setattr(relay_tunnel.sys, "frozen", False, raising=False)
    monkeypatch.setattr(
        relay_tunnel, "__file__", str(tmp_path / "apps/backend/gunther/relay_tunnel.py")
    )
    cached = tmp_path / "tools/chisel/.cache/chisel"
    cached.parent.mkdir(parents=True)
    installed = tmp_path / "bin" / "chisel"
    installed.parent.mkdir()
    override = tmp_path / "configured"
    for binary in (override, cached, installed):
        binary.touch(mode=0o700)
    monkeypatch.setenv("GUNTHER_CHISEL_BIN", str(override))
    monkeypatch.setenv("PATH", str(installed.parent))

    assert relay_tunnel.find_chisel_binary() == override
    override.unlink()
    assert relay_tunnel.find_chisel_binary() == cached
    cached.unlink()
    assert relay_tunnel.find_chisel_binary() == installed
    installed.unlink()
    assert relay_tunnel.find_chisel_binary() is None


@pytest.mark.parametrize(
    ("platform", "helper_dir", "client_dir", "manifest_dir", "binary_name"),
    [
        (
            "darwin",
            "Gunther.app/Contents/MacOS",
            "Gunther.app/Contents/MacOS",
            "Gunther.app/Contents/Resources",
            "chisel",
        ),
        ("linux", "backend", "backend/_internal", "backend/_internal", "chisel"),
        ("win32", "backend", "backend/_internal", "backend/_internal", "chisel.exe"),
    ],
)
def test_frozen_chisel_requires_the_bundled_manifest(
    tmp_path, monkeypatch, platform, helper_dir, client_dir, manifest_dir, binary_name
) -> None:
    monkeypatch.setattr(relay_tunnel.sys, "platform", platform)
    monkeypatch.setattr(relay_tunnel.sys, "frozen", True, raising=False)
    monkeypatch.setattr(relay_tunnel.sys, "executable", str(tmp_path / helper_dir / "helper"))
    alternate = tmp_path / binary_name
    alternate.touch(mode=0o700)
    monkeypatch.setenv("GUNTHER_CHISEL_BIN", str(alternate))
    monkeypatch.setenv("PATH", str(tmp_path))
    monkeypatch.setattr(relay_tunnel.shutil, "which", lambda *_: pytest.fail("frozen PATH lookup"))

    binary = tmp_path / client_dir / binary_name
    binary.parent.mkdir(parents=True)
    binary.write_bytes(b"bundled binary")
    binary.chmod(0o700)
    with pytest.raises(ChiselTunnelError, match="does not include the Chisel relay client"):
        relay_tunnel.find_chisel_binary()

    manifest = tmp_path / manifest_dir / "chisel-manifest.json"
    manifest.parent.mkdir(parents=True, exist_ok=True)
    manifest.write_text(json.dumps({
        "version": "1.12.0", "executable": binary_name,
        "sha256": sha256(binary.read_bytes()).hexdigest(),
    }), encoding="utf-8")
    assert relay_tunnel.find_chisel_binary() == binary

    binary.write_bytes(b"changed executable")
    with pytest.raises(ChiselTunnelError, match="failed integrity check"):
        relay_tunnel.find_chisel_binary()
    manifest.write_text("{", encoding="utf-8")
    with pytest.raises(ChiselTunnelError, match="failed integrity check"):
        relay_tunnel.find_chisel_binary()


@pytest.fixture
def fake_chisel(tmp_path: Path, monkeypatch):
    if os.name == "nt":
        pytest.skip("The fake client uses a POSIX executable script")

    def install(body: str) -> None:
        executable = tmp_path / "chisel"
        executable.write_text(
            "#!/usr/bin/env python3\n" + dedent(body).lstrip(), encoding="utf-8"
        )
        executable.chmod(0o700)
        monkeypatch.setenv("GUNTHER_CHISEL_BIN", str(executable))

    return install


def test_tunnel_passes_auth_in_child_env_and_reaps_an_unresponsive_client(
    tmp_path, monkeypatch, fake_chisel
) -> None:
    entered = tmp_path / "entered"
    connect = tmp_path / "connect"
    fingerprint = sha256(f"gunther:{TEST_TOKEN}".encode()).hexdigest()
    excluded = ("OPENAI_API_KEY", "DEEPSEEK_API_KEY", "ANTHROPIC_API_KEY", "LD_PRELOAD")
    for key in excluded:
        monkeypatch.setenv(key, "synthetic-backend-secret")
    monkeypatch.setenv("AUTH", "unrelated-parent-auth")
    monkeypatch.setenv("https_proxy", "https://proxy.example.net")
    fake_chisel(f"""
        import hashlib
        import os
        import signal
        import sys
        import time
        from pathlib import Path

        auth = os.environ['AUTH']
        assert hashlib.sha256(auth.encode()).hexdigest() == {fingerprint!r}
        assert all(key not in os.environ for key in {excluded!r})
        assert os.environ['https_proxy'] == 'https://proxy.example.net'
        assert all(auth.split(':', 1)[1] not in argument for argument in sys.argv)
        assert sys.argv[1:] == [
            'client', '--max-retry-count', '-1', '--max-retry-interval', '60s',
            '--keepalive', '20s',
            {CONTROL_URL!r}, 'R:6100:127.0.0.1:8788',
        ]
        assert not sys.stdin.read()
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
        print('client: Not Connected yet', flush=True)
        Path({str(entered)!r}).write_text(str(os.getpid()))
        while not Path({str(connect)!r}).exists():
            time.sleep(0.01)
        print('2026/12/02 01:00:00 client: Connected (Latency 1ms)', flush=True)
        while True:
            time.sleep(0.01)
    """)
    tunnel = ChiselTunnel()
    with ThreadPoolExecutor() as executor:
        starting = executor.submit(tunnel.start, CONTROL_URL, TEST_TOKEN, 6100, 8788)
        try:
            deadline = time.monotonic() + 4
            while not entered.exists() and time.monotonic() < deadline:
                time.sleep(0.01)
            assert entered.exists()
            assert not tunnel.is_running()
            assert not starting.done()
            connect.touch()
            starting.result(timeout=4)
            assert tunnel.is_running()
            assert os.environ["AUTH"] == "unrelated-parent-auth"
        finally:
            tunnel.stop(timeout=0.1)
    tunnel.stop()
    assert not tunnel.is_running()
    with pytest.raises(ChildProcessError):
        os.waitpid(int(entered.read_text(encoding="utf-8")), os.WNOHANG)


@pytest.mark.parametrize(
    ("log_message", "diagnostic"),
    [
        ("Authentication failed", "authentication failed"),
        ("x509: unknown authority", "TLS"),
        (
            "Connection error: access to 'R:0.0.0.0:6100' denied",
            "The relay rejected the phone port",
        ),
        ("Cannot listen: address already in use", "The relay rejected the phone port"),
        ("Reverse port forwarding is not enabled", "The relay rejected the phone port"),
    ],
)
def test_tunnel_diagnostics_omit_process_output(fake_chisel, caplog, log_message, diagnostic):
    fake_chisel(f"""
        import os
        import time
        print({log_message!r} + ' ' + os.environ['AUTH'], flush=True)
        time.sleep(60)
    """)
    tunnel = ChiselTunnel()
    with pytest.raises(ChiselTunnelError, match=diagnostic) as rejected:
        tunnel.start(CONTROL_URL, TEST_TOKEN, 6100, 8788)
    assert TEST_TOKEN not in str(rejected.value)
    if diagnostic == "The relay rejected the phone port":
        assert str(rejected.value) == (
            "The relay rejected the phone port. Check PHONE_PORT on the relay server."
        )
    assert TEST_TOKEN not in caplog.text
    assert not tunnel.is_running()


@pytest.mark.parametrize(
    ("disconnect_line", "reason"),
    [
        ("Disconnected", "The relay connection dropped. Reconnecting."),
        (
            "Connection error: authentication failed",
            "Relay authentication failed. Check the relay token.",
        ),
    ],
)
def test_tunnel_tracks_disconnect_and_reconnect(tmp_path, fake_chisel, disconnect_line, reason):
    drop = tmp_path / "drop"
    reconnect = tmp_path / "reconnect"
    fake_chisel(f"""
        import time
        from pathlib import Path
        print('client: Connecting to wss://reverse-failed.example.net:443', flush=True)
        print('client: Connected', flush=True)
        while not Path({str(drop)!r}).exists():
            time.sleep(0.01)
        print('client: ' + {disconnect_line!r}, flush=True)
        while not Path({str(reconnect)!r}).exists():
            time.sleep(0.01)
        print('client: Connected (Latency 1ms)', flush=True)
        while True:
            time.sleep(0.01)
    """)
    states = Queue()
    tunnel = ChiselTunnel()
    try:
        tunnel.start(
            CONTROL_URL, TEST_TOKEN, 6100, 8788,
            on_state_change=lambda connected, reason: states.put((connected, reason)),
        )
        assert tunnel.is_running()
        drop.touch()
        assert states.get(timeout=4) == (False, reason)
        assert not tunnel.is_running()
        reconnect.touch()
        assert states.get(timeout=4) == (True, None)
        assert tunnel.is_running()
    finally:
        tunnel.stop()


def test_tunnel_reports_unexpected_exit_after_connecting(tmp_path, fake_chisel) -> None:
    exit_file = tmp_path / "exit"
    fake_chisel(f"""
        import time
        from pathlib import Path
        print('client: Connected', flush=True)
        while not Path({str(exit_file)!r}).exists():
            time.sleep(0.01)
        raise SystemExit(23)
    """)
    stopped = threading.Event()
    errors = []

    def disconnected(reason: str) -> None:
        errors.append(reason)
        stopped.set()

    tunnel = ChiselTunnel()
    try:
        tunnel.start(CONTROL_URL, TEST_TOKEN, 6100, 8788, on_disconnect=disconnected)
        exit_file.touch()
        assert stopped.wait(4)
        assert errors == ["The relay tunnel stopped unexpectedly (exit status 23)"]
        assert not tunnel.is_running()
    finally:
        tunnel.stop()
