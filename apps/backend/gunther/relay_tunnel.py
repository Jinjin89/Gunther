"""Address selection and subprocess ownership for the desktop relay."""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import threading
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

from gunther.mobile_gateway_pki import normalize_public_https_origin


@dataclass(frozen=True, slots=True)
class RelayEndpoint:
    control_url: str
    public_address: str
    public_hostname: str
    remote_port: int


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
    default_remote_port: int = 6100,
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
    "SSL_CERT_FILE", "SSL_CERT_DIR", "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY",
    "http_proxy", "https_proxy", "all_proxy", "no_proxy",
)
_RECONNECTING = "The relay connection dropped. Reconnecting."


def _connection_failure(message: str) -> str | None:
    # Retain only fixed messages. Chisel or the relay can echo credentials in its output.
    normalized = message.lower()
    if "authentication failed" in normalized or "unable to authenticate" in normalized:
        return "Relay authentication failed. Check the relay token."
    if "tls:" in normalized or "x509:" in normalized:
        return "Relay TLS verification failed. Check the relay server certificate."
    reverse_denied = "reverse " in normalized and any(
        detail in normalized for detail in ("denied", "not enabled", "disabled", "failed")
    )
    listener_denied = "access to 'r:" in normalized and "denied" in normalized
    bind_failed = any(detail in normalized for detail in (
        "permission denied", "not allowed", "remote port", "address already in use",
        "cannot listen", "cannot bind",
    ))
    if reverse_denied or listener_denied or bind_failed:
        return "The relay rejected the phone port. Check PHONE_PORT on the relay server."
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

    def start(
        self,
        control_url: str,
        token: str,
        remote_port: int,
        local_port: int,
        *,
        on_disconnect: Callable[[str], None] | None = None,
        on_state_change: Callable[[bool, str | None], None] | None = None,
        connect_timeout: float = 8.0,
    ) -> None:
        origin = _canonical_origin(control_url, "Relay URL")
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
                name="gunther-chisel",
                daemon=True,
            ).start()
        except RuntimeError:
            self.stop()
            if process.stdout is not None:
                process.stdout.close()
            raise ChiselTunnelError("Could not supervise the Chisel client") from None

        with self._ready:
            settled = self._ready.wait_for(
                lambda: self._stopping or self._connected or self._failure is not None,
                timeout=connect_timeout,
            )
            if self._stopping:
                reason = "Relay tunnel startup was canceled"
            elif self._connected and process.poll() is None:
                self._started = True
                return
            elif self._failure is not None:
                reason = self._failure
            elif settled:
                reason = "The relay tunnel exited before connecting"
            else:
                reason = "Timed out connecting to the relay"
        self.stop()
        raise ChiselTunnelError(reason)

    def _watch(
        self,
        process: subprocess.Popen[bytes],
        on_disconnect: Callable[[str], None] | None,
        on_state_change: Callable[[bool, str | None], None] | None,
    ) -> None:
        output = process.stdout
        assert output is not None
        with output:
            # Drain the pipe in bounded chunks, including untrusted diagnostics.
            while raw := output.readline(_LOG_CHUNK_BYTES):
                message = _CLIENT_LOG_PREFIX.sub("", raw.decode("utf-8", errors="replace").strip())
                connected = message == "Connected" or message.startswith("Connected (Latency ")
                failure = _connection_failure(message)
                if not connected and failure is None and message != "Disconnected":
                    continue
                with self._ready:
                    previous = self._connected, self._failure
                    self._connected = connected
                    if connected or failure is not None:
                        self._failure = failure
                    changed = previous != (self._connected, self._failure)
                    notify = changed and self._started and not self._stopping
                    reason = None if connected else self._failure or _RECONNECTING
                    self._ready.notify_all()
                if notify and on_state_change is not None:
                    on_state_change(connected, reason)
        code = process.wait()
        with self._ready:
            self._connected = False
            if self._failure is None:
                detail = "stopped unexpectedly" if self._started else "exited before connecting"
                self._failure = f"The relay tunnel {detail} (exit status {code})"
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
