"""Address selection and subprocess ownership for the desktop relay."""

from __future__ import annotations

import hashlib
import ipaddress
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import threading
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

import idna

from gunther.mobile_gateway_pki import normalize_public_https_origin
from gunther.service_settings import DEFAULT_RELAY_REMOTE_PORT


@dataclass(frozen=True, slots=True)
class RelayEndpoint:
    control_url: str
    public_address: str
    public_hostname: str
    remote_port: int

    @property
    def reverse_binding(self) -> tuple[str, int]:
        """Chisel reserves the reverse port at the control origin, regardless of public DNS."""
        return self.control_url, self.remote_port

    def shares_reverse_port(self, other: RelayEndpoint) -> bool:
        return self.reverse_binding == other.reverse_binding

    @property
    def public_authority(self) -> str:
        # Both addresses are canonical HTTPS. The API prefix belongs to the listener.
        return urlsplit(self.public_address).netloc

    @staticmethod
    def token_fingerprint(token: str) -> bytes:
        return hashlib.sha256(token.encode("utf-8")).digest()


class ChiselTunnelError(RuntimeError):
    """A relay failure safe to publish in gateway status."""


def _canonical_origin(value: str, label: str) -> str:
    try:
        return normalize_public_https_origin(value, label)
    except ValueError as error:
        raise ChiselTunnelError(str(error)) from None


def derive_relay_endpoint(
    relay_url: str,
    public_url: str | None,
    api_prefix: str,
    default_remote_port: int = DEFAULT_RELAY_REMOTE_PORT,
) -> RelayEndpoint:
    """Derive the phone address and reverse port from the saved HTTPS origins."""
    control_url = _canonical_origin(relay_url, "Relay URL")
    public_origin = (
        _canonical_origin(public_url, "Public phone URL")
        if public_url
        else f"https://{urlsplit(control_url).hostname}:{default_remote_port}"
    )
    public = urlsplit(public_origin)
    assert public.hostname is not None
    prefix = api_prefix.strip("/")
    return RelayEndpoint(
        control_url=control_url,
        public_address=f"{public_origin}/{prefix}/" if prefix else f"{public_origin}/",
        public_hostname=public.hostname,
        remote_port=public.port or default_remote_port,
    )


def find_chisel_binary() -> Path | None:
    binary_name = "chisel.exe" if sys.platform == "win32" else "chisel"
    if getattr(sys, "frozen", False):
        helper_dir = Path(sys.executable).parent
        if sys.platform == "darwin":
            binary_dir = helper_dir
            manifest_dir = helper_dir.parent / "Resources"
        else:
            binary_dir = helper_dir / "_internal"
            manifest_dir = binary_dir
        manifest_path = manifest_dir / "chisel-manifest.json"
        if not manifest_path.exists():
            raise ChiselTunnelError(
                "This build of Gunther does not include the Chisel relay client."
            )
        binary = binary_dir / binary_name
        try:
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            if not isinstance(manifest, dict) or manifest.get("executable") != binary_name:
                raise ValueError
            if binary.is_symlink() or not binary.is_file() or not os.access(binary, os.X_OK):
                raise ValueError
            with binary.open("rb") as stream:
                if hashlib.file_digest(stream, "sha256").hexdigest() != manifest.get("sha256"):
                    raise ValueError
        except (OSError, ValueError):
            raise ChiselTunnelError("Bundled Chisel relay client failed integrity check.") from None
        return binary

    override = os.environ.get("GUNTHER_CHISEL_BIN")
    cache = Path(__file__).resolve().parents[3] / "tools/chisel/.cache" / binary_name
    candidates = (Path(override), cache) if override else (cache,)
    for candidate in candidates:
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return candidate.resolve()
    installed = shutil.which("chisel")
    return Path(installed).resolve() if installed else None


# Chisel prefixes client log messages with its logger name and Go's date and time.
_CLIENT_LOG_PREFIX = re.compile(r"^(?:\d{4}/\d{2}/\d{2} \d{2}:\d{2}:\d{2} )?client: ")
_LOG_CHUNK_BYTES = 16 * 1024
_CHISEL_ENV = (
    "PATH", "HOME", "USER", "SYSTEMROOT", "COMSPEC", "WINDIR", "TMPDIR", "TEMP", "TMP",
    "SSL_CERT_FILE", "SSL_CERT_DIR",
)
_PROXY_PORTS = {"http": 80, "socks": 1080, "socks5": 1080, "socks5h": 1080}
_CLIENT_INFO_PREFIXES = (
    "Connecting to ", "Retrying in ", "Fingerprint ", "Handshaking", "Sending config",
)
_RECONNECTING = "The relay connection dropped. Reconnecting."
_CONNECT_TIMEOUT = "Timed out connecting to the relay"


def _bypass_proxy(host: str, port: int, exclusions: str) -> bool:
    # Match IP ranges only against literal addresses, without resolving a proxied name locally.
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        address = None
    host = host.lower().removesuffix(".")
    for item in exclusions.lower().split(","):
        entry = item.strip()
        if entry == "*":
            return True
        if entry.startswith("["):
            name, closing, suffix = entry[1:].partition("]")
            if not closing or suffix not in ("", f":{port}"):
                continue
        elif entry.count(":") == 1:
            name, _, target_port = entry.partition(":")
            if target_port != str(port):
                continue
        else:
            name = entry
        if address is not None:
            with suppress(ValueError):
                if address in ipaddress.ip_network(name, strict=False):
                    return True
        else:
            domain = name.removeprefix(".").removesuffix(".")
            if domain and (host == domain or host.endswith("." + domain)):
                return True
    return False


def _proxy_setting(name: str) -> str:
    return os.environ.get(name) or os.environ.get(name.lower(), "")


def _resolve_chisel_proxy(origin: str) -> str | None:
    target = urlsplit(origin)
    assert target.hostname is not None
    if _bypass_proxy(target.hostname, target.port or 443, _proxy_setting("NO_PROXY")):
        return None
    proxy = _proxy_setting("HTTPS_PROXY") or _proxy_setting("ALL_PROXY")
    if not proxy:
        return None

    # Only the normalized authority goes on argv. Never publish a parser error or userinfo.
    try:
        parsed = urlsplit(proxy)
        if parsed.username is not None or parsed.password is not None:
            raise ChiselTunnelError("Authenticated proxies are not supported for the relay.")
        if not parsed.scheme or not parsed.netloc:
            raise ValueError
        if parsed.scheme not in _PROXY_PORTS:
            raise ChiselTunnelError("The configured proxy scheme is not supported for the relay.")
        host = parsed.hostname
        port = parsed.port
        if (
            not host
            or port == 0
            or parsed.netloc.endswith(":")
            or parsed.path not in ("", "/")
            or "?" in proxy
            or "#" in proxy
            or any(char.isspace() or ord(char) < 32 or char == "\x7f" for char in proxy)
        ):
            raise ValueError
        if ":" in host:
            if not parsed.netloc.endswith("]" if port is None else f"]:{port}"):
                raise ValueError
            host = f"[{ipaddress.IPv6Address(host)}]"
        else:
            host = idna.encode(host, uts46=True).decode("ascii")
    except ValueError:
        raise ChiselTunnelError("The configured proxy URL is invalid for the relay.") from None
    return f"{parsed.scheme}://{host}:{port or _PROXY_PORTS[parsed.scheme]}"


def describe_proxy_route(url: str) -> str:
    """Expose only the validated proxy authority that Chisel accepts."""
    proxy = _resolve_chisel_proxy(_canonical_origin(url, "Relay URL"))
    return f"proxy ({proxy})" if proxy else "direct"


def test_relay_connection(
    url: str, token: str, public_url: str | None = None, *, timeout: float = 10.0
) -> tuple[bool, str, str]:
    """Probe the prospective binding using a private listener and a one-shot client."""
    route = "unknown"
    try:
        endpoint = derive_relay_endpoint(url, public_url, "")
        route = describe_proxy_route(endpoint.control_url)
        with socket.create_server(("127.0.0.1", 0)) as listener:
            tunnel = ChiselTunnel()
            try:
                tunnel.start(
                    endpoint.control_url,
                    token,
                    endpoint.remote_port,
                    listener.getsockname()[1],
                    connect_timeout=timeout,
                )
            finally:
                tunnel.stop()
    except ChiselTunnelError as error:
        return False, str(error), route
    except OSError:
        return False, "Could not run the relay connection test.", route
    return True, "Connected to the relay server.", route


@dataclass(frozen=True, slots=True)
class DiagnosticRule:
    patterns: tuple[str, ...]
    message: str
    fail_fast: bool
    proxy_patterns: tuple[str, ...] = ()


# A proxied dial reaches the proxy first, so a refused socket identifies that hop.
_DIAL_FAILURES = (
    "connection refused", "network is unreachable", "no route to host", "host is unreachable",
)
_LOOKUP_FAILURES = (
    r"\bdial tcp[46]?: lookup ", "no such host", "server misbehaving",
    "temporary failure in name resolution",
)
_PROXY_UNREACHABLE = "Could not connect to the relay through the configured proxy."
# The first matching Chisel diagnostic wins. Only fixed messages may leave the watcher.
_DIAGNOSTIC_RULES = (
    # Diagnose a lookup before interpreting any text in the endpoint name.
    DiagnosticRule(
        (),
        _PROXY_UNREACHABLE,
        fail_fast=False,
        proxy_patterns=_LOOKUP_FAILURES,
    ),
    DiagnosticRule(
        _LOOKUP_FAILURES,
        "Could not resolve the relay server address.",
        fail_fast=False,
    ),
    # Certificate and protocol errors can include proxy context or a transport symptom.
    DiagnosticRule(
        (
            r"(?:^|:\s*)x509:\s+\S", "failed to verify certificate", "unknown authority",
            "certificate has expired",
            "certificate is valid for", "certificate is not valid",
        ),
        "Relay TLS verification failed. Check the relay server certificate.",
        fail_fast=True,
    ),
    DiagnosticRule(
        (
            "first record does not look like a tls handshake", "handshake failure",
            "no supported versions", "http response to https client", r"remote error:\s*tls:",
            # A TLS error introduces a protocol detail, unlike the colon after an endpoint.
            r"(?<!\S)tls:\s+(?:oversized|bad|failed|handshake|first record|internal|alert|"
            r"protocol|unexpected|unrecognized|record|no certificates|unknown)",
        ),
        "Could not make a secure connection to the relay. Check the relay URL and server.",
        fail_fast=True,
    ),
    DiagnosticRule(
        (),
        "The configured proxy requires authentication, which is not supported for the relay.",
        fail_fast=True,
        proxy_patterns=(
            r"\b407\s+proxy\b", "proxy authentication required",
            r"\b(?:status(?: code)?|http/1\.[01])\s+407(?=\s|$)",
        ),
    ),
    DiagnosticRule(
        ("proxyconnect", "socks connect", "proxy error"),
        _PROXY_UNREACHABLE,
        fail_fast=False,
        proxy_patterns=_DIAL_FAILURES,
    ),
    DiagnosticRule(
        (
            *_DIAL_FAILURES, "connection reset", "broken pipe", "unexpected eof", r"\beof\b",
        ),
        "Could not reach the relay server.",
        fail_fast=False,
    ),
    DiagnosticRule(
        (
            "authentication failed", "unable to authenticate", "invalid authentication",
            "no supported methods remain",
        ),
        "Relay authentication failed. Check the relay token.",
        fail_fast=True,
    ),
    DiagnosticRule(
        (
            r"reverse .*(?:denied|not enabled|disabled|failed)", r"access to 'r:.*denied",
            "server cannot listen on", "cannot listen", "cannot bind", "address already in use",
            "bind: permission denied",
        ),
        "The relay rejected the phone port. Check PHONE_PORT on the relay server.",
        fail_fast=True,
    ),
    DiagnosticRule(
        ("i/o timeout", "context deadline exceeded", r"client\.timeout exceeded"),
        _CONNECT_TIMEOUT,
        fail_fast=False,
    ),
    DiagnosticRule(
        ("bad handshake", "unexpected http status", "unexpected response status"),
        "The relay server rejected the tunnel handshake.",
        fail_fast=False,
    ),
    DiagnosticRule(
        ("^connection error:",),
        "Could not connect to the relay server.",
        fail_fast=False,
    ),
)


def _connection_failure(message: str, *, using_proxy: bool = False) -> DiagnosticRule | None:
    normalized = message.lower()
    for rule in _DIAGNOSTIC_RULES:
        patterns = rule.patterns + rule.proxy_patterns if using_proxy else rule.patterns
        if any(re.search(pattern, normalized) for pattern in patterns):
            return rule
    return None


class ChiselTunnel:
    """Supervise one subprocess for the lifetime of a gateway binding."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._ready = threading.Condition(self._lock)
        self._process: subprocess.Popen[bytes] | None = None
        self._connected = False
        self._started = False
        self._stopping = False
        self._failure: str | None = None
        self._last_error: str | None = None

    def start(
        self,
        control_url: str,
        token: str,
        remote_port: int,
        local_port: int,
        *,
        on_disconnect: Callable[[str], None] | None = None,
        on_state_change: Callable[[bool, str | None], None] | None = None,
        connect_timeout: float = 12.0,
    ) -> None:
        origin = _canonical_origin(control_url, "Relay URL")
        proxy = _resolve_chisel_proxy(origin)
        binary = find_chisel_binary()
        if binary is None:
            raise ChiselTunnelError("Install Chisel on the desktop to use a relay.")

        with self._lock:
            if self._stopping:
                raise ChiselTunnelError("Relay tunnel startup was canceled")
            if self._process is not None:
                raise ChiselTunnelError("The relay tunnel has already started")
            env = {key: os.environ[key] for key in _CHISEL_ENV if key in os.environ}
            env["AUTH"] = f"gunther:{token}"
            try:
                process = subprocess.Popen(
                    [
                        str(binary),
                        "client",
                        "--max-retry-count",
                        "-1",
                        "--max-retry-interval",
                        "60s",
                        "--keepalive",
                        "20s",
                        *(["--proxy", proxy] if proxy else []),
                        origin,
                        f"R:{remote_port}:127.0.0.1:{local_port}",
                    ],
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT,
                    env=env,
                )
            except (OSError, ValueError):
                raise ChiselTunnelError("Could not launch the Chisel client") from None
            self._process = process
        try:
            threading.Thread(
                target=self._watch,
                args=(process, on_disconnect, on_state_change),
                kwargs={"using_proxy": proxy is not None},
                name="gunther-chisel",
                daemon=True,
            ).start()
        except RuntimeError:
            self.stop()
            if process.stdout is not None:
                process.stdout.close()
            raise ChiselTunnelError("Could not supervise the Chisel client") from None

        with self._ready:
            self._ready.wait_for(
                lambda: self._stopping or self._connected or self._failure is not None,
                timeout=connect_timeout,
            )
            if self._stopping:
                reason = "Relay tunnel startup was canceled"
            elif self._connected and process.poll() is None:
                self._started = True
                return
            else:
                reason = self._failure or self._last_error or _CONNECT_TIMEOUT
        self.stop()
        raise ChiselTunnelError(reason)

    def _watch(
        self,
        process: subprocess.Popen[bytes],
        on_disconnect: Callable[[str], None] | None,
        on_state_change: Callable[[bool, str | None], None] | None,
        *,
        using_proxy: bool,
    ) -> None:
        output = process.stdout
        assert output is not None
        with output:
            # Drain the pipe in bounded chunks, including untrusted diagnostics.
            while raw := output.readline(_LOG_CHUNK_BYTES):
                message = _CLIENT_LOG_PREFIX.sub("", raw.decode("utf-8", errors="replace").strip())
                # Startup and retry notices can contain arbitrary endpoint names.
                if message.startswith(_CLIENT_INFO_PREFIXES):
                    continue
                connected = message == "Connected" or message.startswith("Connected (Latency ")
                rule = _connection_failure(message, using_proxy=using_proxy)
                if not connected and rule is None and message != "Disconnected":
                    continue
                with self._ready:
                    # A startup rejection is final. Once started, Chisel may reconnect.
                    if self._stopping or (not self._started and self._failure is not None):
                        continue
                    previous = self._connected, self._failure or self._last_error
                    self._connected = connected
                    if connected:
                        self._failure = self._last_error = None
                    elif rule is not None:
                        self._failure = rule.message if rule.fail_fast else None
                        self._last_error = None if rule.fail_fast else rule.message
                    detail = self._failure or self._last_error
                    notify = self._started and previous != (connected, detail)
                    reason = None if connected else detail or _RECONNECTING
                    if connected or self._failure is not None:
                        self._ready.notify_all()
                if notify and on_state_change is not None:
                    on_state_change(connected, reason)
        code = process.wait()
        with self._ready:
            self._connected = False
            self._failure = self._failure or self._last_error
            if self._failure is None:
                if self._started:
                    self._failure = f"The relay tunnel stopped unexpectedly (exit status {code})"
                elif self._stopping:
                    self._failure = _CONNECT_TIMEOUT
                else:
                    self._failure = (
                        f"The relay tunnel exited before connecting (exit status {code})"
                    )
            reason = self._failure
            disconnected = self._started and not self._stopping
            self._ready.notify_all()
        if disconnected and on_disconnect is not None:
            on_disconnect(reason)

    def stop(self, timeout: float = 5.0) -> None:
        with self._ready:
            self._stopping = True
            self._ready.notify_all()
            process = self._process
        if process is None:
            return
        if process.poll() is None:
            with suppress(ProcessLookupError):
                process.terminate()
        try:
            process.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            with suppress(ProcessLookupError):
                process.kill()
            process.wait()

    def is_running(self) -> bool:
        with self._lock:
            return (
                self._started
                and self._connected
                and not self._stopping
                and self._process is not None
                and self._process.poll() is None
            )
