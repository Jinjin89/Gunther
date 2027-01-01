import json
import logging
import os
import socket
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


def test_exclusive_reverse_port_is_distinct_from_the_public_origin():
    live = derive_relay_endpoint(CONTROL_URL, None, "/api")
    explicit = derive_relay_endpoint(
        CONTROL_URL.upper() + ":443/", f"{CONTROL_URL}:{live.remote_port}", ""
    )
    alias = derive_relay_endpoint(CONTROL_URL, "https://phone.example.net", "/api")
    assert live.shares_reverse_port(explicit) and live.public_authority == explicit.public_authority
    assert live.shares_reverse_port(alias) and live.public_authority != alias.public_authority
    another = derive_relay_endpoint("https://other.example.net", None, "")
    assert not live.shares_reverse_port(another)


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


@pytest.fixture(autouse=True)
def isolate_proxy_environment(monkeypatch):
    for key in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY"):
        monkeypatch.delenv(key, raising=False)
        monkeypatch.delenv(key.lower(), raising=False)


@pytest.mark.parametrize("fail", [False, True])
def test_probe_owns_and_closes_its_loopback_target_and_tunnel(monkeypatch, fail):
    monkeypatch.setenv("HTTPS_PROXY", "http://PROXY.example.net/")
    stopped = []
    ports = []

    def start(tunnel, url, token, remote_port, local_port, *, connect_timeout):
        assert (url, token, remote_port, connect_timeout) == (CONTROL_URL, TEST_TOKEN, 8443, 1.25)
        ports.append(local_port)
        with socket.create_connection(("127.0.0.1", local_port), timeout=1):
            if fail:
                raise ChiselTunnelError("The relay server rejected the tunnel handshake.")

    monkeypatch.setattr(ChiselTunnel, "start", start)
    monkeypatch.setattr(ChiselTunnel, "stop", lambda tunnel: stopped.append(tunnel))
    result = relay_tunnel.test_relay_connection(
        CONTROL_URL, TEST_TOKEN, "https://phone.example.net:8443", timeout=1.25
    )
    message = (
        "The relay server rejected the tunnel handshake."
        if fail else "Connected to the relay server."
    )
    assert result == (not fail, message, "proxy (http://proxy.example.net:80)")
    assert len(stopped) == 1
    with pytest.raises(OSError):
        socket.create_connection(("127.0.0.1", ports[0]), timeout=1)


def test_probe_route_obeys_bypass_and_never_exposes_proxy_credentials(monkeypatch):
    monkeypatch.setenv("HTTPS_PROXY", f"http://owner:{TEST_TOKEN}@proxy.example.net:8000")
    ok, message, route = relay_tunnel.test_relay_connection(CONTROL_URL, TEST_TOKEN)
    assert not ok and route == "unknown"
    assert "Authenticated proxies" in message
    assert TEST_TOKEN not in message and "proxy.example.net" not in message
    monkeypatch.setenv("NO_PROXY", "*")
    assert relay_tunnel.describe_proxy_route(CONTROL_URL) == "direct"


@pytest.mark.parametrize(
    ("origin", "exclusions", "bypass"),
    [
        (CONTROL_URL, "*", True),
        (CONTROL_URL, "other.net, RELAY.EXAMPLE.NET", True),
        (CONTROL_URL, ".example.net", True),
        (CONTROL_URL, "example.net:443", True),
        (CONTROL_URL, ".example.net:8443", False),
        (CONTROL_URL + ":8443", "relay.example.net:8443", True),
        (CONTROL_URL, "ample.net", False),
        (CONTROL_URL, "[relay.example.net", False),
        ("https://192.0.2.31", "192.0.2.31", True),
        ("https://192.0.2.31", "192.0.2.0/24", True),
        ("https://192.0.2.31", "192.0.3.0/24", False),
        ("https://[2001:db8::5]", "2001:db8::/32", True),
        ("https://[2001:db8::5]", "[2001:db8::5]:443", True),
    ],
)
def test_relay_proxy_bypass(monkeypatch, origin, exclusions, bypass):
    monkeypatch.setenv("HTTPS_PROXY", "http://proxy.example.net:8080")
    monkeypatch.setenv("NO_PROXY", exclusions)
    expected = None if bypass else "http://proxy.example.net:8080"
    assert relay_tunnel._resolve_chisel_proxy(origin) == expected


@pytest.mark.parametrize(
    ("env", "expected"),
    [
        ({"HTTP_PROXY": "http://proxy:8000"}, None),
        ({"https_proxy": "HTTP://Proxy.Example.NET/"}, "http://proxy.example.net:80"),
        ({"ALL_PROXY": "socks5h://[2001:db8::5]:1081/"}, "socks5h://[2001:db8::5]:1081"),
        ({"all_proxy": "socks://localhost"}, "socks://localhost:1080"),
        ({"all_proxy": "socks5://127.0.0.1:9050"}, "socks5://127.0.0.1:9050"),
        ({"https_proxy": "http://proxy:8000", "ALL_PROXY": "socks5://other"}, "http://proxy:8000"),
        ({"HTTPS_PROXY": "http://user:secret@proxy", "no_proxy": ".example.net"}, None),
    ],
)
def test_relay_proxy_selection_and_normalization(monkeypatch, env, expected):
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    assert relay_tunnel._resolve_chisel_proxy(CONTROL_URL) == expected


@pytest.mark.parametrize(
    ("proxy", "diagnostic"),
    [
        ("https://private.invalid:8443", "The configured proxy scheme is not supported"),
        ("socks4://private.invalid:1080", "The configured proxy scheme is not supported"),
        ("socks4a://private.invalid:1080", "The configured proxy scheme is not supported"),
        ("unknown://private.invalid:81", "The configured proxy scheme is not supported"),
        (f"http://user:{TEST_TOKEN}@private.invalid:80", "Authenticated proxies are not supported"),
        ("socks5://user@private.invalid:1080", "Authenticated proxies are not supported"),
        ("http://private.invalid:0", "The configured proxy URL is invalid"),
        ("http://private.invalid:65536", "The configured proxy URL is invalid"),
        ("http://private.invalid:port", "The configured proxy URL is invalid"),
        ("http://[private.invalid", "The configured proxy URL is invalid"),
        ("http://:8080", "The configured proxy URL is invalid"),
        ("private.invalid:8080", "The configured proxy URL is invalid"),
        ("http://private.invalid:80/path", "The configured proxy URL is invalid"),
        (f"http://private.invalid/?key={TEST_TOKEN}", "The configured proxy URL is invalid"),
        ("http://private.invalid/#fragment", "The configured proxy URL is invalid"),
    ],
)
def test_bad_proxy_rejected_before_spawn(monkeypatch, caplog, proxy, diagnostic):
    monkeypatch.setenv("HTTPS_PROXY", proxy)
    monkeypatch.setattr(relay_tunnel, "find_chisel_binary", lambda: Path("chisel"))
    monkeypatch.setattr(
        relay_tunnel.subprocess, "Popen", lambda *_a, **_kw: pytest.fail("unexpected launch")
    )
    with pytest.raises(ChiselTunnelError) as rejected:
        ChiselTunnel().start(CONTROL_URL, TEST_TOKEN, 6100, 8788)
    assert str(rejected.value) == f"{diagnostic} for the relay."
    result = relay_tunnel.test_relay_connection(CONTROL_URL, TEST_TOKEN)
    assert result == (False, str(rejected.value), "unknown")
    assert "private.invalid" not in caplog.text
    assert TEST_TOKEN not in caplog.text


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


@pytest.mark.parametrize(
    ("proxy_env", "proxy_args"),
    [
        (
            {"https_proxy": "http://Proxy.example.net:8080/"},
            ["--proxy", "http://proxy.example.net:8080"],
        ),
        ({"ALL_PROXY": "socks5://127.0.0.1:1080"}, ["--proxy", "socks5://127.0.0.1:1080"]),
        ({"HTTPS_PROXY": "http://proxy.example.net:8080", "NO_PROXY": "relay.example.net"}, []),
    ],
)
def test_tunnel_passes_auth_in_child_env_and_reaps_an_unresponsive_client(
    tmp_path, monkeypatch, fake_chisel, proxy_env, proxy_args
) -> None:
    entered = tmp_path / "entered"
    connect = tmp_path / "connect"
    fingerprint = sha256(f"gunther:{TEST_TOKEN}".encode()).hexdigest()
    excluded = ("OPENAI_API_KEY", "DEEPSEEK_API_KEY", "ANTHROPIC_API_KEY", "LD_PRELOAD")
    for key in excluded:
        monkeypatch.setenv(key, "synthetic-backend-secret")
    monkeypatch.setenv("AUTH", "unrelated-parent-auth")
    monkeypatch.setenv("HTTP_PROXY", "http://user:unused-secret@proxy.example.net")
    monkeypatch.setenv("http_proxy", "http://proxy.example.net")
    monkeypatch.setenv("no_proxy", "other.example.net")
    for key, value in proxy_env.items():
        monkeypatch.setenv(key, value)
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
        assert all(not key.lower().endswith('_proxy') for key in os.environ)
        assert all(auth.split(':', 1)[1] not in argument for argument in sys.argv)
        assert sys.argv[1:] == [
            'client', '--max-retry-count', '-1', '--max-retry-interval', '60s',
            '--keepalive', '20s', *{proxy_args!r},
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
        ("SSH: no supported methods remain", "authentication failed"),
        ("TLS: failed to verify certificate: x509: unknown authority", "TLS verification failed"),
        ("x509: certificate has expired", "TLS verification failed"),
        ("Connection error: x509: malformed certificate", "TLS verification failed"),
        ("TLS: first record does not look like a TLS handshake", "secure connection"),
        ("remote error: tls: handshake failure", "secure connection"),
        ("remote error:tls: internal error", "secure connection"),
        ("tls: first record has an invalid length", "secure connection"),
        (
            "Connection error: access to 'R:0.0.0.0:6100' denied",
            "The relay rejected the phone port",
        ),
        ("Cannot listen: address already in use", "The relay rejected the phone port"),
        ("listen tcp: bind: permission denied", "The relay rejected the phone port"),
        ("Reverse port forwarding is not enabled", "The relay rejected the phone port"),
    ],
)
def test_tunnel_diagnostics_omit_process_output(fake_chisel, caplog, log_message, diagnostic):
    caplog.set_level(logging.DEBUG)
    fake_chisel(f"""
        import os
        import time
        print({log_message!r} + ' raw-sentinel ' + os.environ['AUTH'], flush=True)
        time.sleep(60)
    """)
    tunnel = ChiselTunnel()
    started = time.monotonic()
    with pytest.raises(ChiselTunnelError, match=diagnostic) as rejected:
        tunnel.start(CONTROL_URL, TEST_TOKEN, 6100, 8788, connect_timeout=8.0)
    assert time.monotonic() - started < 1.0
    assert TEST_TOKEN not in str(rejected.value)
    assert "raw-sentinel" not in str(rejected.value)
    if diagnostic == "The relay rejected the phone port":
        assert str(rejected.value) == (
            "The relay rejected the phone port. Check PHONE_PORT on the relay server."
        )
    assert TEST_TOKEN not in caplog.text
    assert "raw-sentinel" not in caplog.text
    assert not tunnel.is_running()


@pytest.mark.parametrize(
    ("detail", "expected"),
    [
        (
            "proxyconnect tcp: connect: permission denied",
            "Could not connect to the relay through the configured proxy.",
        ),
        ("remote port not allowed", "Could not connect to the relay server."),
        ("dial tcp: connect: permission denied", "Could not connect to the relay server."),
        (
            "proxyconnect tcp: connection refused",
            "Could not connect to the relay through the configured proxy.",
        ),
        (
            "socks connect tcp: network is unreachable",
            "Could not connect to the relay through the configured proxy.",
        ),
        ("lookup relay.invalid: no such host", "Could not resolve the relay server address."),
        ("dial tcp: network is unreachable", "Could not reach the relay server."),
        ("dial tcp: connection refused", "Could not reach the relay server."),
        ("read: connection reset by peer", "Could not reach the relay server."),
        ("dial tcp: i/o timeout", "Timed out connecting to the relay"),
        ("websocket: bad handshake", "The relay server rejected the tunnel handshake."),
        ("unknown transport failure", "Could not connect to the relay server."),
    ],
)
def test_tunnel_keeps_last_transient_diagnostic_on_exit(fake_chisel, caplog, detail, expected):
    caplog.set_level(logging.DEBUG)
    fake_chisel(f"""
        import os
        print("client: Connection error: context deadline exceeded")
        print("2026/12/02 01:00:00 client: Connection error: " + {detail!r}
              + ' http://raw-sentinel.invalid:8888 ' + os.environ['AUTH'], flush=True)
        raise SystemExit(1)
    """)
    tunnel = ChiselTunnel()
    with pytest.raises(ChiselTunnelError) as rejected:
        tunnel.start(CONTROL_URL, TEST_TOKEN, 6100, 8788)
    assert str(rejected.value) == expected
    assert TEST_TOKEN not in caplog.text
    assert "raw-sentinel" not in caplog.text
    assert not tunnel.is_running()


def test_tunnel_reports_latest_transient_error_when_connect_window_expires(fake_chisel):
    fake_chisel("""
        import time
        print('client: Connection error: connection refused', flush=True)
        print('client: Connection error: no such host', flush=True)
        time.sleep(60)
    """)
    tunnel = ChiselTunnel()
    with pytest.raises(ChiselTunnelError) as rejected:
        tunnel.start(CONTROL_URL, TEST_TOKEN, 6100, 8788, connect_timeout=0.5)
    assert str(rejected.value) == "Could not resolve the relay server address."
    assert not tunnel.is_running()


@pytest.mark.parametrize(
    "detail",
    [
        "407 Proxy Authentication Required", "Proxy Authentication Required",
        "HTTP/1.0 407", "HTTP/1.1 407", "unexpected HTTP status 407", "status code 407",
    ],
)
def test_proxy_authentication_response_fails_fast(fake_chisel, monkeypatch, caplog, detail):
    monkeypatch.setenv("HTTPS_PROXY", "http://private.invalid:3128")
    caplog.set_level(logging.DEBUG)
    fake_chisel(f"""
        import os
        import time
        print("client: Connection error: " + {detail!r} + ' raw-sentinel ' + os.environ['AUTH'],
              flush=True)
        time.sleep(60)
    """)
    started = time.monotonic()
    with pytest.raises(ChiselTunnelError) as rejected:
        ChiselTunnel().start(CONTROL_URL, TEST_TOKEN, 6100, 8788, connect_timeout=8.0)
    assert time.monotonic() - started < 1.0
    assert str(rejected.value) == (
        "The configured proxy requires authentication, which is not supported for the relay."
    )
    assert TEST_TOKEN not in caplog.text
    assert "raw-sentinel" not in caplog.text
    assert "private.invalid" not in caplog.text


@pytest.mark.parametrize(
    ("bypass", "detail", "expected"),
    [
        (
            False, "connection refused",
            "Could not connect to the relay through the configured proxy.",
        ),
        (False, "no route to host", "Could not connect to the relay through the configured proxy."),
        (True, "connection refused", "Could not reach the relay server."),
        (True, "407 Proxy Authentication Required", "Could not connect to the relay server."),
    ],
)
def test_proxy_diagnostics_follow_the_route_used_at_launch(
    fake_chisel, monkeypatch, caplog, bypass, detail, expected
):
    monkeypatch.setenv("HTTPS_PROXY", "http://private.invalid:3128")
    if bypass:
        monkeypatch.setenv("NO_PROXY", "*")
    fake_chisel(f"""
        import os
        print("client: Connection error: dial tcp 192.0.2.15:3128: connect: " + {detail!r}
              + ' raw-sentinel ' + os.environ['AUTH'], flush=True)
        raise SystemExit(1)
    """)
    with pytest.raises(ChiselTunnelError) as rejected:
        ChiselTunnel().start(CONTROL_URL, TEST_TOKEN, 6100, 8788)
    assert str(rejected.value) == expected
    assert TEST_TOKEN not in caplog.text
    assert "raw-sentinel" not in caplog.text
    assert "192.0.2.15" not in caplog.text


def test_tunnel_reports_exit_status_on_silent_startup_exit(fake_chisel):
    fake_chisel("""
        print("client: Connecting to wss://relay.example.net", flush=True)
        raise SystemExit(1)
    """)
    with pytest.raises(ChiselTunnelError) as rejected:
        ChiselTunnel().start(CONTROL_URL, TEST_TOKEN, 6100, 8788)
    assert str(rejected.value) == "The relay tunnel exited before connecting (exit status 1)"


def test_tunnel_times_out_when_silent_client_is_still_running(fake_chisel):
    fake_chisel("""
        import time
        time.sleep(60)
    """)
    with pytest.raises(ChiselTunnelError) as rejected:
        ChiselTunnel().start(CONTROL_URL, TEST_TOKEN, 6100, 8788, connect_timeout=0.5)
    assert str(rejected.value) == "Timed out connecting to the relay"


def test_tunnel_ignores_diagnostic_text_in_chisel_startup_notices(fake_chisel, monkeypatch, caplog):
    monkeypatch.setenv("HTTPS_PROXY", "http://office-tls:3128")
    caplog.set_level(logging.DEBUG)
    fake_chisel("""
        import time
        print('client: Connecting to wss://relay.example:443 via http://office-tls:3128')
        print('client: Retrying in 100ms after authentication failed')
        print('client: Fingerprint x509: unknown authority')
        print('client: Handshaking with wss://office-tls:443')
        print('client: Sending config to wss://office-tls:443')
        print('client: Connected', flush=True)
        time.sleep(60)
    """)
    tunnel = ChiselTunnel()
    try:
        tunnel.start(CONTROL_URL, TEST_TOKEN, 6100, 8788, connect_timeout=2.0)
        assert tunnel.is_running()
        assert "office-tls" not in caplog.text
    finally:
        tunnel.stop()


@pytest.mark.parametrize(
    ("using_proxy", "detail", "expected"),
    [
        (
            True,
            "proxyconnect tcp: tls: failed to verify certificate: "
            "x509: certificate signed by unknown authority",
            "Relay TLS verification failed. Check the relay server certificate.",
        ),
        (
            False,
            "x509: certificate is valid for other.example, not eof.example",
            "Relay TLS verification failed. Check the relay server certificate.",
        ),
        (
            True,
            "socks connect tcp: remote error: tls: internal error",
            "Could not make a secure connection to the relay. Check the relay URL and server.",
        ),
        (
            False,
            "tls: unexpected EOF",
            "Could not make a secure connection to the relay. Check the relay URL and server.",
        ),
    ],
)
def test_explicit_tls_failures_take_precedence_over_transport_fragments(
    using_proxy, detail, expected
):
    rule = relay_tunnel._connection_failure(f"Connection error: {detail}", using_proxy=using_proxy)
    assert rule is not None and rule.fail_fast
    assert rule.message == expected


@pytest.mark.parametrize("using_proxy", [True, False], ids=["proxy", "direct"])
@pytest.mark.parametrize(
    "host", ["office-tls", "office-proxy", "office-x509", "407.example", "eof.example"]
)
@pytest.mark.parametrize(
    "lookup_error", ["no such host", "temporary failure in name resolution", "server misbehaving"]
)
def test_lookup_error_allows_startup_to_recover(
    fake_chisel, monkeypatch, caplog, using_proxy, host, lookup_error
):
    if using_proxy:
        monkeypatch.setenv("HTTPS_PROXY", f"http://{host}:3128")
    caplog.set_level(logging.DEBUG)
    line = f"Connection error: dial tcp: lookup {host}: {lookup_error}"
    rule = relay_tunnel._connection_failure(line, using_proxy=using_proxy)
    assert rule is not None and not rule.fail_fast
    assert rule.message == (
        "Could not connect to the relay through the configured proxy."
        if using_proxy else "Could not resolve the relay server address."
    )

    fake_chisel(f"""
        import time
        print("client: " + {line!r}, flush=True)
        time.sleep(0.1)
        print("client: Connected", flush=True)
        time.sleep(60)
    """)
    tunnel = ChiselTunnel()
    try:
        tunnel.start(CONTROL_URL, TEST_TOKEN, 6100, 8788, connect_timeout=2.0)
        assert tunnel.is_running()
        assert host not in caplog.text
    finally:
        tunnel.stop()


@pytest.mark.parametrize("host", ["office-tls", "office-x509", "407.example"])
def test_dial_endpoints_do_not_imply_tls_or_proxy_authentication_failure(host):
    dial = relay_tunnel._connection_failure(f"dial tcp {host}:443: i/o timeout", using_proxy=True)
    assert dial is not None and not dial.fail_fast
    assert dial.message == "Timed out connecting to the relay"


def test_tunnel_allows_transient_errors_to_recover_during_startup(fake_chisel):
    fake_chisel("""
        import time
        print("client: Connection error: connection refused", flush=True)
        time.sleep(0.1)
        print("client: Connected", flush=True)
        time.sleep(60)
    """)
    tunnel = ChiselTunnel()
    try:
        tunnel.start(CONTROL_URL, TEST_TOKEN, 6100, 8788, connect_timeout=2.0)
        assert tunnel.is_running()
    finally:
        tunnel.stop()


@pytest.mark.parametrize(
    ("disconnect_line", "reason"),
    [
        ("Disconnected", "The relay connection dropped. Reconnecting."),
        ("Connection error: no such host", "Could not resolve the relay server address."),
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
        assert states.empty()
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
