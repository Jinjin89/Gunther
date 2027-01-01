"""Frozen desktop entry point for Gunther's private local API."""

from __future__ import annotations

import argparse
import asyncio
import errno
import ipaddress
import logging
import os
import re
import secrets
import socket
import stat
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Awaitable, Callable
from contextlib import suppress
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Literal

import uvicorn

from gunther import app_log
from gunther.config import Settings
from gunther.mobile_gateway_pki import (
    MobileGatewayTlsMaterial,
    ensure_mobile_gateway_pki,
    leaf_needs_renewal,
)
from gunther.mobile_gateway_runtime import (
    GatewayTarget,
    MobileGatewayRuntime,
    MobileGatewaySnapshot,
    RelayTarget,
)
from gunther.pairing_exchange_guard import PairingExchangeGuard
from gunther.relay_tunnel import (
    ChiselTunnel,
    ChiselTunnelError,
    RelayEndpoint,
    derive_relay_endpoint,
    describe_proxy_route,
)
from gunther.service_settings import ServiceSettingsStore

TOKEN_FILE_NAME = "backend-auth-token"
READY_TOKEN_DIR_NAME = "backend-ready"
INSTANCE_LOCK_FILE_NAME = "backend-instance.lock"
# Which process holds the lock, so the app can stop a service left over from a run
# that ended badly (see src-tauri/src/lib.rs, reclaim_leftover_backend).
OWNER_FILE_NAME = "backend-owner.json"
# Once the app is gone, how long the service may take to finish politely, then at all.
POLITE_STOP_SECONDS = 3
# Tauri closes stdin and waits four seconds. Leave time to reap Chisel first.
FORCED_STOP_SECONDS = 3
FORCED_TUNNEL_STOP_SECONDS = 0.5
# API keys and service addresses set in the app's Settings; private like the database.
SERVICE_SETTINGS_FILE_NAME = "service-settings.json"
MOBILE_GATEWAY_PORT = 8788
MOBILE_GATEWAY_PKI_DIR_NAME = "mobile-gateway-pki"
# Older mobile clients pool idle sockets for 30s. Allow WAN slack for the
# response to reach the phone before its own idle timer starts.
MOBILE_GATEWAY_KEEP_ALIVE_SECONDS = 65
# Allow for application and TLS setup, the 12-second relay handshake, and failure cleanup.
MOBILE_GATEWAY_START_SECONDS = 20.0
# Retry promptly after a drop, then limit full gateway rebuilds to once every five minutes.
MOBILE_GATEWAY_RETRY_DELAYS = (5.0, 10.0, 30.0, 60.0, 300.0)
MOBILE_GATEWAY_RENEWAL_INTERVAL = 3600.0
_LAUNCH_NONCE = re.compile(r"^[a-f0-9]{64}$")
_AUTH_TOKEN = re.compile(r"^[A-Za-z0-9_-]{43}$")
logger = logging.getLogger("gunther.desktop_server")


class MobileGatewayNetworkUnavailableError(RuntimeError):
    """Raised when no phone-reachable private interface can be published."""


class DesktopInstanceAlreadyRunningError(RuntimeError):
    """Raised when another helper already owns this private data directory."""


class DesktopInstanceLock:
    """Hold a process-scoped OS lock until the loopback helper shuts down."""

    def __init__(self, descriptor: int) -> None:
        self._descriptor = descriptor

    def close(self) -> None:
        descriptor = self._descriptor
        if descriptor < 0:
            return
        self._descriptor = -1
        try:
            if os.name == "nt":
                import msvcrt

                os.lseek(descriptor, 0, os.SEEK_SET)
                msvcrt.locking(descriptor, msvcrt.LK_UNLCK, 1)
            else:
                import fcntl

                fcntl.flock(descriptor, fcntl.LOCK_UN)
        finally:
            os.close(descriptor)

    def __enter__(self) -> DesktopInstanceLock:
        return self

    def __exit__(self, *_args: object) -> None:
        self.close()


@dataclass(frozen=True, slots=True)
class MobileGatewayInterface:
    name: str
    ipv4_address: str
    is_default_route: bool


@dataclass(frozen=True, slots=True)
class _GatewayBinding:
    host: str
    port: int
    public_address: str
    fingerprint: GatewayTarget
    relay: RelayEndpoint | None = None
    token: str | None = field(default=None, repr=False)
    proxy_route: str = "direct"

    @property
    def mode(self) -> Literal["lan", "relay"]:
        return "relay" if self.relay is not None else "lan"


class MobileGatewayHandle:
    """Own the isolated gateway thread without coupling it to loopback health."""

    def __init__(self, runtime: MobileGatewayRuntime) -> None:
        self._lock = threading.Lock()
        self._settled = threading.Event()
        self._server: uvicorn.Server | None = None
        self._thread: threading.Thread | None = None
        self._tunnel: ChiselTunnel | None = None
        self._fingerprint: GatewayTarget | None = None
        self._server_not_after: datetime | None = None
        self._connection_error: str | None = None
        self._terminal_error: str | None = None
        self._started = False
        self._stopping = threading.Event()
        self._runtime = runtime

    def prepare(self, binding: _GatewayBinding, tls: MobileGatewayTlsMaterial) -> bool:
        with self._lock:
            if self._stopping.is_set():
                return False
            self._fingerprint = binding.fingerprint
            self._server_not_after = tls.server_not_after
            self._runtime.prepared(
                address=binding.public_address,
                ca_fingerprint=tls.ca_sha256_fingerprint,
                ca_certificate_pem=tls.ca_certificate_pem,
                mode=binding.mode,
                target_key=binding.fingerprint,
                proxy_route=binding.proxy_route,
            )
            return True

    def is_current(self, fingerprint: GatewayTarget) -> bool:
        with self._lock:
            return (
                not self._stopping.is_set()
                and self._started
                and self._fingerprint == fingerprint
                and self._thread is not None
                and self._thread.is_alive()
                and self._terminal_error is None
                and not leaf_needs_renewal(self._server_not_after)
            )

    def attach_thread(self, thread: threading.Thread) -> None:
        with self._lock:
            self._thread = thread

    def attach_server(self, server: uvicorn.Server) -> None:
        with self._lock:
            self._server = server
            if self._stopping.is_set():
                server.should_exit = True

    def attach_tunnel(self, tunnel: ChiselTunnel) -> bool:
        with self._lock:
            if self._stopping.is_set():
                return False
            self._tunnel = tunnel
            return True

    def tunnel_disconnected(self, reason: str) -> None:
        with self._lock:
            if self._stopping.is_set():
                return
            self._terminal_error = reason
            if self._server is not None:
                self._server.should_exit = True
            self._runtime.stopped(reason, terminal=True)

    def tunnel_state_changed(self, connected: bool, reason: str | None) -> None:
        with self._lock:
            if self._stopping.is_set() or self._terminal_error is not None:
                return
            self._connection_error = reason
            if self._started:
                if connected:
                    self._runtime.started()
                else:
                    self._runtime.stopped(reason, retrying=True)

    def is_stopping(self) -> bool:
        return self._stopping.is_set()

    def wait_for_relay_probe(self, relay: RelayEndpoint) -> None:
        self._runtime.wait_for_relay_probe(relay, self._stopping)

    def is_alive(self) -> bool:
        with self._lock:
            thread = self._thread
        return thread is not None and thread.is_alive()

    def mark_started(self) -> None:
        with self._lock:
            if self._stopping.is_set() or self._terminal_error is not None:
                return
            self._started = True
            if self._tunnel is None or self._tunnel.is_running():
                self._runtime.started()
            else:
                self._runtime.stopped(
                    self._connection_error or "The relay is disconnected.", retrying=True
                )
            self._settled.set()

    def mark_finished(self, error: str | None) -> None:
        with self._lock:
            if not self._stopping.is_set():
                self._runtime.stopped(self._terminal_error or error)
            elif self._runtime.snapshot().running:
                self._runtime.stopped()
            self._settled.set()

    def wait_settled(self, timeout: float = MOBILE_GATEWAY_START_SECONDS) -> bool:
        return self._settled.wait(timeout=timeout)

    def stop(self, timeout: float = 5.0) -> None:
        deadline = time.monotonic() + timeout
        with self._lock:
            thread = self._thread
            if self._settled.is_set() and (thread is None or not thread.is_alive()):
                return
            self._stopping.set()
            server = self._server
            tunnel = self._tunnel
        self._runtime.wake_probe_waiters()
        if server is not None:
            server.should_exit = True
        if tunnel is not None:
            tunnel.stop(timeout=min(timeout, POLITE_STOP_SECONDS))
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=max(0, deadline - time.monotonic()))
        with self._lock:
            if thread is not None and thread.is_alive():
                self._runtime.stopped("HTTPS mobile gateway shutdown timed out")
            elif not self._settled.is_set():
                self._runtime.stopped()
            self._settled.set()


class MobileGatewayController:
    """Own the mobile gateway while its network, relay settings, or certificate change."""

    def __init__(
        self,
        data_dir: Path,
        settings: Settings,
        runtime: MobileGatewayRuntime,
        port: int,
        service_settings: ServiceSettingsStore | None = None,
        pairing_exchange_guard: PairingExchangeGuard | None = None,
        *,
        retry_delays: tuple[float, ...] = MOBILE_GATEWAY_RETRY_DELAYS,
        renewal_interval: float = MOBILE_GATEWAY_RENEWAL_INTERVAL,
    ) -> None:
        self._data_dir = data_dir
        self._settings = settings
        self._runtime = runtime
        self._port = port
        self._service_settings = service_settings
        self._pairing_exchange_guard = pairing_exchange_guard
        self._lock = threading.Lock()
        # Shutdown must reach the active child even while refresh waits for startup.
        self._handle_lock = threading.Lock()
        self._handle: MobileGatewayHandle | None = None
        self._stop_requested = threading.Event()
        # Runtime transitions can happen between polls, including during extended backoff.
        self._wake = threading.Event()
        self._maintenance: threading.Thread | None = None
        self._retry_delays = retry_delays
        self._renewal_interval = renewal_interval
        self._runtime.set_refresher(self.refresh, wake=self._wake)

    def start(self) -> None:
        with self._lock:
            if self._stop_requested.is_set() or not self._runtime.snapshot().enabled:
                return
            self._runtime.set_maintenance(True)
            if self._handle is None:
                self._start_locked()
            with self._handle_lock:
                if self._maintenance is None and not self._stop_requested.is_set():
                    self._maintenance = threading.Thread(
                        target=self._maintain, name="gunther-gateway-maintenance", daemon=True
                    )
                    self._maintenance.start()

    def _start_locked(self, binding: _GatewayBinding | None = None) -> MobileGatewayHandle | None:
        with self._handle_lock:
            if self._stop_requested.is_set():
                return None
            self._handle = _start_mobile_gateway(
                self._data_dir,
                self._settings,
                self._runtime,
                self._port,
                self._service_settings,
                binding=binding,
                pairing_exchange_guard=self._pairing_exchange_guard,
            )
            return self._handle

    def _maintain(self) -> None:
        attempt = 0
        renew_at = time.monotonic() + self._renewal_interval
        while not self._stop_requested.is_set():
            running = self._runtime.snapshot().running
            if running:
                attempt = 0
                # Observe an unexpected stop promptly without checking the leaf each time.
                delay = min(self._retry_delays[0], max(0, renew_at - time.monotonic()))
            else:
                delay = self._retry_delays[min(attempt, len(self._retry_delays) - 1)]
                self._runtime.schedule_retry(attempt + 1, delay)
            reset = self._wake.wait(delay)
            if not running:
                self._runtime.clear_retry()
            if self._stop_requested.is_set():
                return
            if reset:
                self._wake.clear()
                attempt = 0
                renew_at = time.monotonic() + self._renewal_interval
                continue
            if self._runtime.snapshot().running and time.monotonic() < renew_at:
                continue
            try:
                running = self.refresh().running
            except Exception as error:
                if self._stop_requested.is_set():
                    return
                failure = _gateway_error_message(error, self._port)
                self._runtime.stopped(
                    failure, log_template="HTTPS mobile gateway refresh failed: %s"
                )
                running = False
            if not running:
                attempt += 1

    def refresh(self) -> MobileGatewaySnapshot:
        with self._lock:
            if self._stop_requested.is_set() or not self._runtime.snapshot().enabled:
                return self._runtime.snapshot()
            if self._handle is not None:
                self._handle.wait_settled()
            if self._stop_requested.is_set():
                return self._runtime.snapshot()
            try:
                binding = _select_gateway_binding(
                    self._settings, self._port, self._service_settings
                )
            except (MobileGatewayNetworkUnavailableError, ChiselTunnelError) as error:
                if self._stop_current_locked() and not self._stop_requested.is_set():
                    _restart_after_selection_error(self._runtime, error)
                    self._runtime.stopped(str(error))
                return self._runtime.snapshot()

            if self._handle is not None and self._handle.is_current(binding.fingerprint):
                # A failed refresh can withdraw readiness while the listener remains healthy.
                self._handle.mark_started()
            elif self._stop_current_locked():
                handle = self._start_locked(binding)
                if handle is not None:
                    handle.wait_settled()

            return self._runtime.snapshot()

    def stop(self, timeout: float = 5.0) -> None:
        deadline = time.monotonic() + timeout
        handle, maintenance = self._request_stop()
        self._runtime.set_refresher(None)
        if handle is not None:
            handle.stop(timeout=timeout)
        if maintenance is not None and maintenance is not threading.current_thread():
            maintenance.join(timeout=max(0, deadline - time.monotonic()))
        if handle is None or not handle.is_alive():
            self._runtime.stopped()

    def force_stop(self) -> None:
        handle, _ = self._request_stop()
        if handle is not None:
            handle.stop(timeout=FORCED_TUNNEL_STOP_SECONDS)

    def _request_stop(self) -> tuple[MobileGatewayHandle | None, threading.Thread | None]:
        with self._handle_lock:
            self._stop_requested.set()
            self._runtime.set_maintenance(False)
            self._wake.set()
            return self._handle, self._maintenance

    def _stop_current_locked(self, timeout: float = 5.0) -> bool:
        handle = self._handle
        if handle is None:
            return True
        handle.stop(timeout=timeout)
        if handle.is_alive():
            return False
        with self._handle_lock:
            self._handle = None
        return True


def _private_open_flags(flags: int) -> int:
    return flags | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)


def _ensure_private_directory(path: Path) -> None:
    """Create a private directory and refuse a symlink at the managed path."""

    try:
        path.mkdir(parents=True, mode=0o700, exist_ok=True)
    except FileExistsError as error:
        raise RuntimeError(f"Private data path is not a directory: {path.name}") from error
    metadata = path.lstat()
    if stat.S_ISLNK(metadata.st_mode) or not stat.S_ISDIR(metadata.st_mode):
        raise RuntimeError(f"Private data path is not a real directory: {path.name}")
    if os.name != "nt":
        os.chmod(path, 0o700, follow_symlinks=False)


def _secure_data_tree(data_dir: Path) -> int:
    """Harden sidecar data without traversing or accepting symlinks; return the entries seen.

    An entry that disappears while this runs (a temporary file renamed into place, say)
    is simply gone: it no longer needs hardening, and must not stop the service.
    """

    _ensure_private_directory(data_dir)
    seen = 0
    for root, directory_names, file_names in os.walk(data_dir, followlinks=False):
        root_path = Path(root)
        try:
            root_metadata = root_path.lstat()
        except FileNotFoundError:
            continue
        if stat.S_ISLNK(root_metadata.st_mode) or not stat.S_ISDIR(root_metadata.st_mode):
            raise RuntimeError("Gunther's private data tree contains a symlink")
        if os.name != "nt":
            with suppress(FileNotFoundError):
                os.chmod(root_path, 0o700, follow_symlinks=False)
        for name in (*directory_names, *file_names):
            candidate = root_path / name
            try:
                metadata = candidate.lstat()
            except FileNotFoundError:
                continue
            seen += 1
            if stat.S_ISLNK(metadata.st_mode):
                raise RuntimeError(
                    f"Gunther's private data tree contains a symlink: {candidate.name}"
                )
            is_directory = stat.S_ISDIR(metadata.st_mode)
            if not (is_directory or stat.S_ISREG(metadata.st_mode)):
                raise RuntimeError(
                    f"Gunther's private data tree contains an unsupported entry: {candidate.name}"
                )
            if os.name != "nt":
                with suppress(FileNotFoundError):
                    os.chmod(
                        candidate,
                        0o700
                        if is_directory
                        else (0o600 if metadata.st_mode & stat.S_IWUSR else 0o400),
                        follow_symlinks=False,
                    )
    return seen


# Libraries live in the home folder by default: visible, easy to back up, and
# outside Documents, which iCloud may sync while a recording is still growing.
DEFAULT_LIBRARY_ROOT = Path.home() / "Gunther"


def _desktop_settings(
    data_dir: Path,
    auth_token: str,
    *,
    config_dir: Path | None = None,
    library_root: Path | None = None,
) -> Settings:
    """The sidecar's settings; LIBRARY_ROOT in the data folder's .env overrides the default."""

    base = {
        "_env_file": (config_dir or data_dir) / ".env",
        "database_url": f"sqlite+pysqlite:///{data_dir / 'gunther.sqlite'}",
        # Originals kept here by earlier versions move into the library root once.
        "previous_assets_dir": data_dir / "assets",
        "previous_recordings_dir": data_dir / "recordings",
        # Spoken answers are a cache: kept with the app's data, not next to the bundled code.
        "speech_dir": data_dir / "speech",
        "auth_token": auth_token,
        "service_settings_file": (config_dir or data_dir) / SERVICE_SETTINGS_FILE_NAME,
    }
    if library_root is not None:
        return Settings(
            **base,
            library_root=library_root,
            assets_dir=data_dir / "assets",
            recordings_dir=data_dir / "recordings",
        )
    settings = Settings(**base)
    configured = settings.library_root
    # The private data folder refuses symlinks, and library aliases are symlinks.
    inside_data = configured is not None and configured.is_relative_to(data_dir.resolve())
    if configured is None or inside_data:
        if inside_data:
            logging.getLogger(__name__).warning(
                "LIBRARY_ROOT cannot be inside Gunther's data folder; using ~/Gunther"
            )
        settings = Settings(**base, library_root=DEFAULT_LIBRARY_ROOT)
    return settings


def _acquire_instance_lock(data_dir: Path) -> DesktopInstanceLock:
    lock_path = data_dir / INSTANCE_LOCK_FILE_NAME
    descriptor = os.open(
        lock_path,
        _private_open_flags(os.O_RDWR | os.O_CREAT),
        0o600,
    )
    try:
        if os.name != "nt":
            os.fchmod(descriptor, 0o600)
        if os.name == "nt":
            import msvcrt

            if os.fstat(descriptor).st_size == 0:
                os.write(descriptor, b"\0")
                os.fsync(descriptor)
            os.lseek(descriptor, 0, os.SEEK_SET)
            msvcrt.locking(descriptor, msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError as error:
        os.close(descriptor)
        if error.errno in {errno.EACCES, errno.EAGAIN, errno.EDEADLK}:
            raise DesktopInstanceAlreadyRunningError(
                "Gunther's local knowledge service is already running"
            ) from error
        raise
    return DesktopInstanceLock(descriptor)


def _validate_launch_nonce(launch_nonce: str) -> str:
    if _LAUNCH_NONCE.fullmatch(launch_nonce) is None:
        raise ValueError("launch nonce must contain exactly 64 lowercase hexadecimal characters")
    return launch_nonce


def _ready_token_path(data_dir: Path, launch_nonce: str) -> Path:
    filename = f"{TOKEN_FILE_NAME}.{_validate_launch_nonce(launch_nonce)}"
    return data_dir / READY_TOKEN_DIR_NAME / filename


def _write_launch_token(
    data_dir: Path, launch_nonce: str, token: str | None = None, port: int | None = None
) -> str:
    """Publish this launch's secret and port without sharing or replacing a path."""

    ready_dir = data_dir / READY_TOKEN_DIR_NAME
    _ensure_private_directory(ready_dir)
    launch_token = token or secrets.token_urlsafe(32)
    if _AUTH_TOKEN.fullmatch(launch_token) is None:
        raise ValueError("launch token must be a 256-bit URL-safe secret")
    destination = _ready_token_path(data_dir, launch_nonce)
    descriptor = os.open(
        destination,
        _private_open_flags(os.O_WRONLY | os.O_CREAT | os.O_EXCL),
        0o600,
    )
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
            stream.write(f"{launch_nonce}\n{launch_token}\n")
            if port is not None:
                stream.write(f"{port}\n")
            stream.flush()
            os.fsync(stream.fileno())
        if os.name != "nt":
            os.chmod(destination, 0o600, follow_symlinks=False)
        directory_descriptor = os.open(
            ready_dir,
            _private_open_flags(os.O_RDONLY | getattr(os, "O_DIRECTORY", 0)),
        )
        try:
            os.fsync(directory_descriptor)
        finally:
            os.close(directory_descriptor)
    except Exception:
        destination.unlink(missing_ok=True)
        raise
    return launch_token


def _bind_loopback_socket(port: int) -> socket.socket:
    if not 0 <= port <= 65535:
        raise ValueError("loopback port must be between 0 and 65535")
    listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        if os.name == "nt":
            # Windows' SO_REUSEADDR would let another program take the port; this refuses it.
            listener.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        else:
            # Connections of the service that just quit linger in TIME_WAIT for up to a
            # minute and would refuse the port to Gunther opened again right away. A
            # program still listening on it is refused all the same.
            listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        listener.bind(("127.0.0.1", port))
        # Queue connections before publishing readiness. Requests arriving in
        # the tiny gap before Server.run() are held by the kernel, not refused.
        listener.listen(socket.SOMAXCONN)
        listener.set_inheritable(False)
    except Exception:
        listener.close()
        raise
    return listener


def _bind_loopback_socket_or_any(port: int) -> socket.socket:
    """``port``, or any free port when another program uses it; that program is left alone."""

    try:
        return _bind_loopback_socket(port)
    except OSError as error:
        if error.errno != errno.EADDRINUSE:
            raise
        listener = _bind_loopback_socket(0)
        logger.warning(
            "Port %s is used by another program; listening on %s instead",
            port,
            listener.getsockname()[1],
        )
        return listener


def _write_owner(data_dir: Path) -> Path:
    """Say which process holds the data folder, for the app to find a leftover service."""

    path = data_dir / OWNER_FILE_NAME
    temporary = data_dir / f".{OWNER_FILE_NAME}.{os.getpid()}"
    descriptor = os.open(
        temporary, _private_open_flags(os.O_WRONLY | os.O_CREAT | os.O_TRUNC), 0o600
    )
    with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
        stream.write(f'{{"pid": {os.getpid()}}}\n')
    os.replace(temporary, path)
    return path


def _local_mdns_hostname() -> str:
    hostname = socket.gethostname().strip().rstrip(".").lower()
    if hostname.endswith(".local"):
        hostname = hostname[: -len(".local")]
    hostname = hostname.split(".", 1)[0]
    label = re.sub(r"[^a-z0-9-]+", "-", hostname).strip("-")[:63]
    label = label.strip("-") or "gunther"
    return f"{label}.local"


_PHYSICAL_MAC_INTERFACE = re.compile(r"^en[0-9]+$")
_RFC1918_NETWORKS = tuple(
    ipaddress.ip_network(cidr) for cidr in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16")
)
_IFCONFIG_MAX_OUTPUT_BYTES = 256 * 1024
_ROUTE_MAX_OUTPUT_BYTES = 16 * 1024


def _is_private_lan_ipv4(value: str) -> bool:
    try:
        address = ipaddress.IPv4Address(value)
    except ipaddress.AddressValueError:
        return False
    return any(address in network for network in _RFC1918_NETWORKS)


def _run_bounded_readonly_command(
    arguments: list[str],
    *,
    max_output_bytes: int,
) -> str | None:
    with tempfile.TemporaryFile() as captured_output:
        try:
            result = subprocess.run(
                arguments,
                check=False,
                stderr=subprocess.DEVNULL,
                stdout=captured_output,
                timeout=2,
            )
        except (OSError, subprocess.TimeoutExpired):
            return None
        output_size = captured_output.tell()
        if result.returncode != 0 or output_size > max_output_bytes:
            return None
        captured_output.seek(0)
        output = captured_output.read(max_output_bytes + 1)
    try:
        return output.decode("utf-8")
    except UnicodeDecodeError:
        return None


def _default_route_interface() -> str | None:
    if sys.platform != "darwin":
        return None
    output = _run_bounded_readonly_command(
        ["/sbin/route", "-n", "get", "default"],
        max_output_bytes=_ROUTE_MAX_OUTPUT_BYTES,
    )
    if output is None:
        return None
    match = re.search(r"^\s*interface:\s*(\S+)\s*$", output, re.MULTILINE)
    return match.group(1) if match is not None else None


def _parse_physical_interface_addresses(output: str) -> dict[str, str]:
    blocks: dict[str, list[str]] = {}
    current_name: str | None = None
    for line in output.splitlines():
        header = re.match(r"^([^\s:]+):\s+flags=", line)
        if header is not None:
            current_name = header.group(1)
            blocks[current_name] = [line]
        elif current_name is not None:
            blocks[current_name].append(line)

    addresses: dict[str, str] = {}
    for name, lines in blocks.items():
        if _PHYSICAL_MAC_INTERFACE.fullmatch(name) is None:
            continue
        block = "\n".join(lines)
        if re.search(r"^\s*status:\s+active\s*$", block, re.MULTILINE) is None:
            continue
        candidates = {
            match.group(1)
            for match in re.finditer(r"^\s*inet\s+(\S+)", block, re.MULTILINE)
            if _is_private_lan_ipv4(match.group(1))
        }
        if len(candidates) == 1:
            addresses[name] = candidates.pop()
    return addresses


def _private_lan_interfaces() -> tuple[MobileGatewayInterface, ...]:
    if sys.platform != "darwin":
        return ()
    output = _run_bounded_readonly_command(
        ["/sbin/ifconfig", "-a"],
        max_output_bytes=_IFCONFIG_MAX_OUTPUT_BYTES,
    )
    if output is None:
        return ()
    default_route = _default_route_interface()
    return tuple(
        MobileGatewayInterface(
            name=name,
            ipv4_address=address,
            is_default_route=name == default_route,
        )
        for name, address in _parse_physical_interface_addresses(output).items()
    )


def _select_private_lan_interface(
    candidates: tuple[MobileGatewayInterface, ...],
) -> MobileGatewayInterface:
    eligible = tuple(
        candidate
        for candidate in candidates
        if _PHYSICAL_MAC_INTERFACE.fullmatch(candidate.name) is not None
        and _is_private_lan_ipv4(candidate.ipv4_address)
    )
    default_candidates = tuple(candidate for candidate in eligible if candidate.is_default_route)
    if len(default_candidates) == 1:
        return default_candidates[0]
    if len(default_candidates) > 1 or len(eligible) != 1:
        raise MobileGatewayNetworkUnavailableError(
            "HTTPS mobile gateway could not reliably choose one physical private IPv4 LAN interface"
        )
    return eligible[0]


def _discover_mobile_gateway_interface() -> MobileGatewayInterface:
    return _select_private_lan_interface(_private_lan_interfaces())


def _gateway_public_address(
    private_ipv4_address: str,
    port: int,
    api_prefix: str,
) -> str:
    if not _is_private_lan_ipv4(private_ipv4_address):
        raise MobileGatewayNetworkUnavailableError(
            "HTTPS mobile gateway could not find a private IPv4 LAN address"
        )
    prefix = api_prefix.rstrip("/")
    return f"https://{private_ipv4_address}:{port}{prefix}/"


def _bind_gateway_socket(private_ipv4_address: str, port: int) -> socket.socket:
    if not _is_private_lan_ipv4(private_ipv4_address):
        raise MobileGatewayNetworkUnavailableError(
            "HTTPS mobile gateway refused to bind a non-private interface"
        )
    listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    try:
        listener.bind((private_ipv4_address, port))
        # Queue connections before publishing readiness so the phone never sees
        # ECONNREFUSED in the gap before Server.run() begins accepting sockets.
        listener.listen(socket.SOMAXCONN)
        listener.set_inheritable(False)
    except Exception:
        listener.close()
        raise
    return listener


def _gateway_error_message(error: BaseException, port: int) -> str:
    if isinstance(error, (MobileGatewayNetworkUnavailableError, ChiselTunnelError)):
        return str(error)
    if isinstance(error, OSError):
        detail = (
            os.strerror(error.errno) if error.errno is not None else "the address is unavailable"
        )
        return f"HTTPS mobile gateway could not bind port {port}: {detail}"
    return f"HTTPS mobile gateway could not start: {type(error).__name__}"


def _restart_after_selection_error(runtime: MobileGatewayRuntime, error: BaseException) -> None:
    # LAN always connects directly. A rejected relay binding has no resolved route.
    relay = isinstance(error, ChiselTunnelError)
    runtime.restarting(
        mode="relay" if relay else "lan",
        proxy_route="unknown" if relay else "direct",
    )


def _select_gateway_binding(
    settings: Settings,
    lan_port: int,
    service_settings: ServiceSettingsStore | None,
) -> _GatewayBinding:
    relay = None
    if service_settings is not None:
        relay_error = service_settings.relay_error()
        if relay_error is not None:
            raise ChiselTunnelError(relay_error)
        relay = service_settings.relay()
    if relay is None:
        interface = _discover_mobile_gateway_interface()
        host = interface.ipv4_address
        public_address = _gateway_public_address(host, lan_port, settings.api_prefix)
        return _GatewayBinding(
            host=host,
            port=lan_port,
            public_address=public_address,
            fingerprint=("lan", public_address),
        )

    url, token = relay["url"], relay["token"]
    if not url or not token:
        raise ChiselTunnelError("Enter a relay server address and token in Settings.")
    endpoint = derive_relay_endpoint(url, relay["publicUrl"], settings.api_prefix)
    proxy_route = describe_proxy_route(endpoint.control_url)
    return _GatewayBinding(
        host="127.0.0.1",
        port=MOBILE_GATEWAY_PORT,
        public_address=endpoint.public_address,
        fingerprint=RelayTarget(endpoint, endpoint.token_fingerprint(token), proxy_route),
        relay=endpoint,
        token=token,
        proxy_route=proxy_route,
    )


class _GatewayUvicornServer(uvicorn.Server):
    def __init__(self, config: uvicorn.Config, on_started: Callable[[], Awaitable[None]]) -> None:
        super().__init__(config)
        self._on_started = on_started
        self.startup_error: Exception | None = None

    async def startup(self, sockets: list[socket.socket] | None = None) -> None:
        await super().startup(sockets=sockets)
        if self.started and not self.should_exit:
            try:
                await self._on_started()
            except Exception as error:
                self.startup_error = error
                self.should_exit = True


def _run_mobile_gateway(
    data_dir: Path,
    settings: Settings,
    runtime: MobileGatewayRuntime,
    handle: MobileGatewayHandle,
    port: int,
    service_settings: ServiceSettingsStore | None = None,
    *,
    binding: _GatewayBinding | None = None,
    pairing_exchange_guard: PairingExchangeGuard | None = None,
) -> None:
    listener: socket.socket | None = None
    tunnel: ChiselTunnel | None = None
    gateway_app = None
    failure: str | None = None
    try:
        binding = binding or _select_gateway_binding(settings, port, service_settings)
        relay = binding.relay
        port = binding.port
        if handle.is_stopping():
            return
        runtime.restarting(
            mode=binding.mode, target_key=binding.fingerprint, proxy_route=binding.proxy_route
        )
        if relay is not None:
            # Publishing "starting" first closes admission to new probes on
            # this binding. Startup, Save and maintenance all enter here.
            handle.wait_for_relay_probe(relay)
            if handle.is_stopping():
                return
        listener = (
            _bind_loopback_socket(port) if relay else _bind_gateway_socket(binding.host, port)
        )
        tls = ensure_mobile_gateway_pki(
            data_dir / MOBILE_GATEWAY_PKI_DIR_NAME,
            hostname=None if relay else _local_mdns_hostname(),
            private_ip_addresses=() if relay else (binding.host,),
            extra_dns_names=(relay.public_hostname,) if relay else (),
        )
        if not handle.prepare(binding, tls):
            return

        # Import lazily so the frozen entry point creates no development app.
        from gunther.main import create_app

        gateway_app = create_app(
            settings,
            allow_sidecar_auth=False,
            mobile_gateway=runtime,
            service_settings=service_settings,
            pairing_exchange_guard=pairing_exchange_guard,
            background_tasks=False,
        )
        config = uvicorn.Config(
            app_log.RequestLog(gateway_app),
            host=binding.host,
            port=port,
            lifespan="on",
            timeout_graceful_shutdown=POLITE_STOP_SECONDS,
            timeout_keep_alive=MOBILE_GATEWAY_KEEP_ALIVE_SECONDS,
            # Lines go to the app's log files (see app_log), not uvicorn's own handlers.
            log_config=None,
            log_level="warning",  # INFO logs WebSocket queries, including recording context.
            access_log=False,
            proxy_headers=False,
            server_header=False,
            ssl_context_factory=lambda _config, _default: tls.create_server_ssl_context(),
        )

        async def on_started() -> None:
            nonlocal tunnel
            if relay is not None:
                assert binding.token is not None
                tunnel = ChiselTunnel()
                if not handle.attach_tunnel(tunnel):
                    return
                await asyncio.to_thread(
                    tunnel.start,
                    relay.control_url,
                    binding.token,
                    relay.remote_port,
                    port,
                    on_disconnect=handle.tunnel_disconnected,
                    on_state_change=handle.tunnel_state_changed,
                )
            handle.mark_started()

        server = _GatewayUvicornServer(config, on_started)
        handle.attach_server(server)
        server.run(sockets=[listener])
        if server.startup_error is not None:
            raise server.startup_error
        failure = "HTTPS mobile gateway stopped unexpectedly"
    except BaseException as error:
        failure = _gateway_error_message(error, port)
        if binding is None and not handle.is_stopping():
            _restart_after_selection_error(runtime, error)
    finally:
        try:
            if tunnel is not None:
                tunnel.stop()
        finally:
            try:
                if gateway_app is not None:
                    gateway_app.state.dispose_resources()
            finally:
                if listener is not None:
                    listener.close()
                handle.mark_finished(failure)


def _start_mobile_gateway(
    data_dir: Path,
    settings: Settings,
    runtime: MobileGatewayRuntime,
    port: int,
    service_settings: ServiceSettingsStore | None = None,
    *,
    binding: _GatewayBinding | None = None,
    pairing_exchange_guard: PairingExchangeGuard | None = None,
) -> MobileGatewayHandle:
    handle = MobileGatewayHandle(runtime)
    thread = threading.Thread(
        target=_run_mobile_gateway,
        args=(data_dir, settings, runtime, handle, port, service_settings),
        kwargs={"binding": binding, "pairing_exchange_guard": pairing_exchange_guard},
        name="gunther-mobile-gateway",
        daemon=True,
    )
    handle.attach_thread(thread)
    thread.start()
    return handle


def _stop_when_app_is_gone(
    server: uvicorn.Server,
    *,
    parent_pid: int,
    stdin_fd: int | None = 0,
    poll_seconds: float = 2.0,
    forced_after: float = FORCED_STOP_SECONDS,
    exit_now: Callable[[int], None] = os._exit,
    on_force_stop: Callable[[], None] | None = None,
) -> None:
    """Stop once the app that started this service is gone, however it ended.

    The app holds our stdin open, so end of file means it exited, even by crashing or
    being force-quit. Being handed to another parent says the same, should stdin ever
    stay open. The service then gets a few seconds to finish politely; work still
    running after ``forced_after`` (a long import, a model call) is cut off, since
    every job is kept in the database and resumes on the next start.
    """

    gone = threading.Event()
    stop_lock = threading.Lock()

    def stop(reason: str) -> None:
        with stop_lock:
            if gone.is_set():
                return
            gone.set()
        server.should_exit = True

        def deadline() -> None:
            time.sleep(forced_after)
            try:
                if on_force_stop is not None:
                    on_force_stop()
            finally:
                exit_now(0)

        threading.Thread(target=deadline, name="gunther-forced-stop", daemon=True).start()
        logger.info("%s; shutting down", reason)

    def watch_stdin(descriptor: int) -> None:
        with suppress(OSError):
            while os.read(descriptor, 4096):
                pass
        stop("The app has closed")

    def watch_parent() -> None:
        while not gone.wait(poll_seconds):
            if os.getppid() != parent_pid:
                stop("The app that started the service is gone")

    if stdin_fd is not None:
        threading.Thread(
            target=watch_stdin, args=(stdin_fd,), name="gunther-parent-watch", daemon=True
        ).start()
    # On Windows a process keeps its parent's id after the parent exits; stdin tells.
    if os.name != "nt":
        threading.Thread(target=watch_parent, name="gunther-parent-poll", daemon=True).start()


def main() -> None:
    parser = argparse.ArgumentParser(description="Gunther desktop knowledge service")
    parser.add_argument("--data-dir", type=Path, required=True)
    parser.add_argument("--config-dir", type=Path)
    parser.add_argument("--library-root", type=Path)
    parser.add_argument("--legacy-data-dir", type=Path)
    # Not 8787, so a development backend never blocks the installed app.
    parser.add_argument("--port", type=int, default=28787)
    parser.add_argument("--launch-nonce", required=True)
    parser.add_argument("--mobile-gateway-port", type=int, default=MOBILE_GATEWAY_PORT)
    parser.add_argument("--disable-mobile-gateway", action="store_true")
    parser.add_argument("--exit-when-stdin-closes", action="store_true")
    # Use another free port when a program other than Gunther holds --port.
    parser.add_argument("--any-port-if-taken", action="store_true")
    # The app's log folder (see app_log); without one, lines go to stderr.
    parser.add_argument("--log-dir", type=Path)
    args = parser.parse_args()

    # SQLite, uploaded originals, recordings, OCR output, PKI, and token files
    # all inherit private POSIX modes. Windows uses its native ACL model.
    if os.name != "nt":
        os.umask(0o077)
    app_log.configure(args.log_dir)
    try:
        _serve(args)
    except Exception as error:  # noqa: BLE001 - said once, plainly, for the app to show
        # The app reads this line to tell the reader why the service stopped.
        logger.critical(
            "Gunther's knowledge service stopped: %s",
            _stop_reason(error, args.port),
            exc_info=True,
        )
        raise SystemExit(1) from None
    logger.info("Gunther's knowledge service has shut down")


def _stop_reason(error: Exception, port: int) -> str:
    if isinstance(error, DesktopInstanceAlreadyRunningError):
        return "another Gunther knowledge service is still running for this data folder"
    if isinstance(error, OSError) and error.errno == errno.EADDRINUSE:
        return f"port {port} is already in use by another program"
    return f"{type(error).__name__}: {error}"


def _serve(args: argparse.Namespace) -> None:
    started = time.perf_counter()

    def since_start() -> str:
        return f"{(time.perf_counter() - started) * 1000:.0f} ms"

    logger.info(
        "Starting Gunther's knowledge service (process %s, Python %s, %s; frozen: %s)",
        os.getpid(),
        sys.version.split()[0],
        sys.platform,
        bool(getattr(sys, "frozen", False)),
    )
    # Avoid constructing the development app while PyInstaller imports this
    # module. The desktop server owns its settings and creates exactly one app.
    os.environ["GUNTHER_DESKTOP_SIDECAR"] = "1"

    launch_nonce = _validate_launch_nonce(args.launch_nonce)
    # Do not resolve the final path: doing so would follow a data-dir symlink.
    data_dir = args.data_dir.expanduser().absolute()
    _ensure_private_directory(data_dir)
    logger.info("Data folder %s; port %s", data_dir, args.port)
    listener: socket.socket | None = None
    ready_token_path: Path | None = None
    owner_path: Path | None = None
    gateway = None
    # The lock is let go last, after the port and the ready token: a service started
    # while this one shuts down waits for the lock, instead of finding them still in use.
    with _acquire_instance_lock(data_dir):
        try:
            config_dir = getattr(args, "config_dir", None)
            library_root = getattr(args, "library_root", None)
            if config_dir is not None:
                from gunther.workspace_storage import prepare_workspace_storage

                config_dir = config_dir.expanduser().absolute()
                _secure_data_tree(data_dir)
                _secure_data_tree(config_dir)
                if library_root is None:
                    raise RuntimeError("A desktop configuration directory requires a library root")
                library_root = library_root.expanduser().absolute()
                prepare_workspace_storage(
                    data_dir,
                    config_dir,
                    library_root,
                    getattr(args, "legacy_data_dir", None),
                )
            # A second instance or occupied port must fail before credentials
            # are published. The prebound socket is passed directly to Uvicorn.
            listener = (
                _bind_loopback_socket_or_any(args.port)
                if args.any_port_if_taken
                else _bind_loopback_socket(args.port)
            )
            port = listener.getsockname()[1]
            owner_path = _write_owner(data_dir)
            logger.info("Holding the data folder and port %s (%s)", port, since_start())
            entries = _secure_data_tree(data_dir)
            logger.info("Checked %s entries in the data folder (%s)", entries, since_start())
            for private_dir in (data_dir / "assets", data_dir / "recordings"):
                _ensure_private_directory(private_dir)

            auth_token = secrets.token_urlsafe(32)
            settings = _desktop_settings(
                data_dir,
                auth_token,
                config_dir=config_dir,
                library_root=library_root,
            )
            logger.info("Library folder %s", settings.library_root)
            gateway_runtime = MobileGatewayRuntime(enabled=not args.disable_mobile_gateway)
            # One store for both apps, so a change saved in Settings reaches the phone too.
            service_settings = ServiceSettingsStore(settings.service_settings_file)
            pairing_exchange_guard = PairingExchangeGuard()
            from gunther.main import create_app

            sidecar_app = create_app(
                settings,
                mobile_gateway=gateway_runtime,
                service_settings=service_settings,
                pairing_exchange_guard=pairing_exchange_guard,
            )
            if config_dir is not None:
                from gunther.workspace_storage import backup_workspace_database

                backup_workspace_database(data_dir)
                if sidecar_app.state.library_folders is not None:
                    sidecar_app.state.library_folders.after_sync = (
                        lambda: backup_workspace_database(data_dir)
                    )
            logger.info("The service is set up (%s)", since_start())
            config = uvicorn.Config(
                app_log.RequestLog(sidecar_app),
                host="127.0.0.1",
                port=port,
                timeout_graceful_shutdown=POLITE_STOP_SECONDS,
                # Lines go to the app's log files (see app_log), not uvicorn's own handlers.
                log_config=None,
                log_level="warning",  # INFO logs WebSocket queries, including recording context.
                access_log=False,
                proxy_headers=False,
                server_header=False,
            )
            config.load()
            _secure_data_tree(data_dir)

            if not args.disable_mobile_gateway:
                gateway = MobileGatewayController(
                    data_dir,
                    settings,
                    gateway_runtime,
                    args.mobile_gateway_port,
                    service_settings=service_settings,
                    pairing_exchange_guard=pairing_exchange_guard,
                )
            server = uvicorn.Server(config)
            if args.exit_when_stdin_closes:
                _stop_when_app_is_gone(
                    server,
                    parent_pid=os.getppid(),
                    on_force_stop=gateway.force_stop if gateway is not None else None,
                )
            # Publish only after the listener, app, database, and parent watch are set up.
            _write_launch_token(data_dir, launch_nonce, auth_token, port)
            ready_token_path = _ready_token_path(data_dir, launch_nonce)
            logger.info("Ready for the app (%s)", since_start())
            if gateway is not None and not server.should_exit:
                gateway.start()
            with suppress(KeyboardInterrupt):
                server.run(sockets=[listener])
        finally:
            if gateway is not None:
                try:
                    gateway.stop()
                except KeyboardInterrupt:
                    # The re-raised SIGINT can arrive while join() is waiting for
                    # the gateway thread. A non-blocking second stop still marks
                    # the runtime stopped and lets normal desktop shutdown finish.
                    gateway.stop(timeout=0)
            if listener is not None:
                listener.close()
            if ready_token_path is not None:
                ready_token_path.unlink(missing_ok=True)
            if owner_path is not None:
                owner_path.unlink(missing_ok=True)


if __name__ == "__main__":
    if sys.argv[1:2] == ["--slide-render-smoke"]:
        from gunther.slide_render_cli import main as render_smoke

        render_smoke(sys.argv[2:])
    elif sys.argv[1:2] == ["--studio-smoke"]:
        from gunther.studio.smoke import main as studio_smoke

        sys.exit(studio_smoke(sys.argv[2:]))
    else:
        main()
