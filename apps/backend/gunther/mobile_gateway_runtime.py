"""Thread-safe runtime status for the optional desktop mobile gateway."""

from __future__ import annotations

import logging
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from threading import Condition, Event, Lock
from typing import TYPE_CHECKING, Literal

from gunther.device_auth import WORKSPACE_PROTOCOL_VERSION

if TYPE_CHECKING:
    from gunther.relay_tunnel import RelayEndpoint

logger = logging.getLogger("gunther.desktop_server")

GatewayPhase = Literal["disabled", "starting", "running", "retrying", "error"]


@dataclass(frozen=True, slots=True, repr=False)
class RelayTarget:
    """Private binding key shared by listener renewal and connection testing."""

    endpoint: RelayEndpoint
    token_fingerprint: bytes
    proxy_route: str


GatewayTarget = tuple[str, ...] | RelayTarget


@dataclass(frozen=True, slots=True)
class MobileGatewaySnapshot:
    enabled: bool
    running: bool
    address: str | None
    ca_fingerprint: str | None
    ca_certificate_pem: str | None
    protocol_version: int
    error: str | None
    mode: Literal["lan", "relay"] = "lan"
    phase: GatewayPhase = "disabled"
    attempt: int = 0
    next_retry_at: str | None = None
    proxy_route: str = "direct"


class MobileGatewayRuntime:
    """Publish gateway readiness without sharing secrets or mutable state."""

    def __init__(self, *, enabled: bool) -> None:
        self._lock = Lock()
        self._probe_finished = Condition(self._lock)
        self._probes: set[tuple[str, int]] = set()
        self._refresher: Callable[[], MobileGatewaySnapshot] | None = None
        self._wake: Event | None = None
        self._retry: tuple[int, str] | None = None
        self._target_key: GatewayTarget | None = None
        self._maintenance_active = False
        self._logged_failure: tuple[str, str] | None = None
        self._snapshot = MobileGatewaySnapshot(
            enabled=enabled,
            running=False,
            address=None,
            ca_fingerprint=None,
            ca_certificate_pem=None,
            protocol_version=WORKSPACE_PROTOCOL_VERSION,
            error=None,
            phase="starting" if enabled else "disabled",
        )

    def set_refresher(
        self,
        refresher: Callable[[], MobileGatewaySnapshot] | None,
        *,
        wake: Event | None = None,
    ) -> None:
        with self._lock:
            self._refresher = refresher
            self._wake = wake

    def refresh(self) -> MobileGatewaySnapshot:
        with self._lock:
            refresher = self._refresher
        if refresher is None:
            return self.snapshot()
        return refresher()

    @contextmanager
    def reserve_relay_probe(
        self, endpoint: RelayEndpoint, token: str
    ) -> Iterator[tuple[bool, str, str] | None]:
        """Return an immediate result or hold the reverse port until the client exits."""
        binding = endpoint.reverse_binding
        with self._lock:
            active = self._target_key
            status = self._effective_snapshot_locked()
            result = None
            if (
                isinstance(active, RelayTarget)
                and status.mode == "relay"
                and active.endpoint.shares_reverse_port(endpoint)
            ):
                if (
                    status.running
                    and active.endpoint.public_authority == endpoint.public_authority
                    and active.token_fingerprint == endpoint.token_fingerprint(token)
                ):
                    result = True, "Already connected to this relay server.", status.proxy_route
                elif status.running or status.phase in ("starting", "retrying"):
                    result = (
                        False,
                        "This relay port is currently in use by the active tunnel. "
                        "Disconnect or save to switch credentials.",
                        status.proxy_route,
                    )
            if result is None:
                if binding in self._probes:
                    result = (
                        False, "A connection test for this relay port is already in progress.",
                        "unknown",
                    )
                else:
                    self._probes.add(binding)
        try:
            yield result
        finally:
            if result is None:
                with self._probe_finished:
                    self._probes.remove(binding)
                    self._probe_finished.notify_all()

    def wait_for_relay_probe(self, endpoint: RelayEndpoint, stopping: Event) -> None:
        """A starting listener already excludes new probes. Drain any earlier one."""
        with self._probe_finished:
            self._probe_finished.wait_for(
                lambda: endpoint.reverse_binding not in self._probes or stopping.is_set()
            )

    def wake_probe_waiters(self) -> None:
        with self._probe_finished:
            self._probe_finished.notify_all()

    def _retry_error(
        self, mode: Literal["lan", "relay"], address: str | None, target_key: GatewayTarget | None
    ) -> str | None:
        # A selection failure has no target. The first concrete binding starts its own retry cycle.
        if target_key is None and address is not None:
            target_key = (mode, address)
        if self._target_key != target_key:
            self._target_key = target_key
            self._retry = None
            if self._wake is not None:
                self._wake.set()
            return None
        if self._snapshot.running or self._snapshot.mode != mode:
            return None
        return self._snapshot.error

    def restarting(
        self,
        *,
        mode: Literal["lan", "relay"] = "lan",
        address: str | None = None,
        target_key: GatewayTarget | None = None,
        proxy_route: str = "direct",
    ) -> None:
        with self._lock:
            self._snapshot = replace(
                self._snapshot,
                running=False,
                address=None,
                ca_fingerprint=None,
                ca_certificate_pem=None,
                error=self._retry_error(mode, address, target_key),
                mode=mode,
                phase="starting" if self._snapshot.enabled else "disabled",
                proxy_route=proxy_route,
            )

    def prepared(
        self,
        *,
        address: str,
        ca_fingerprint: str,
        ca_certificate_pem: str,
        mode: Literal["lan", "relay"] = "lan",
        target_key: GatewayTarget | None = None,
        proxy_route: str = "direct",
    ) -> None:
        with self._lock:
            self._snapshot = replace(
                self._snapshot,
                enabled=True,
                running=False,
                address=address,
                ca_fingerprint=ca_fingerprint,
                ca_certificate_pem=ca_certificate_pem,
                error=self._retry_error(mode, address, target_key),
                mode=mode,
                phase="starting",
                proxy_route=proxy_route,
            )

    def started(self) -> None:
        with self._lock:
            if not self._snapshot.enabled:
                return
            self._retry = None
            if not self._snapshot.running:
                self._snapshot = replace(self._snapshot, running=True, error=None, phase="running")
                self._logged_failure = None
                logger.info("HTTPS mobile gateway listening in %s mode", self._snapshot.mode)
            # A successful refresh also renews the check interval for a healthy listener.
            if self._wake is not None:
                self._wake.set()

    def stopped(
        self,
        error: str | None = None,
        *,
        log_template: str = "HTTPS mobile gateway stopped: %s",
        terminal: bool = False,
        retrying: bool = False,
    ) -> None:
        with self._lock:
            was_running = self._snapshot.running
            phase: GatewayPhase = "retrying" if retrying else "error"
            self._snapshot = replace(
                self._snapshot, running=False, error=error,
                phase=phase if self._snapshot.enabled else "disabled",
            )
            # Ordinary connection losses remain eligible for Chisel's own retries.
            if terminal and self._wake is not None:
                self._wake.set()
            if error is None:
                self._logged_failure = None
                return
            failure = self._snapshot.mode, error
            if was_running or failure != self._logged_failure:
                self._logged_failure = failure
                logger.warning(log_template, error)

    def set_maintenance(self, active: bool) -> None:
        with self._lock:
            self._maintenance_active = active
            if not active:
                self._retry = None

    def schedule_retry(self, attempt: int, delay_seconds: float) -> None:
        with self._lock:
            if not self._snapshot.enabled or self._snapshot.running:
                return
            retry_at = datetime.now(UTC) + timedelta(seconds=delay_seconds)
            self._retry = attempt, retry_at.isoformat()

    def clear_retry(self) -> None:
        with self._lock:
            self._retry = None

    def snapshot(self) -> MobileGatewaySnapshot:
        with self._lock:
            return self._effective_snapshot_locked()

    def _effective_snapshot_locked(self) -> MobileGatewaySnapshot:
        status = self._snapshot
        if status.phase not in ("error", "retrying"):
            return status
        # The maintenance loop owns recovery even between a timer expiring
        # and the next listener starting. Chisel also reconnects on its own.
        if self._retry is not None:
            attempt, next_retry_at = self._retry
            return replace(
                status, phase="retrying", attempt=attempt, next_retry_at=next_retry_at
            )
        if self._maintenance_active and status.phase == "error":
            return replace(status, phase="retrying")
        return status
