"""Thread-safe runtime status for the optional desktop mobile gateway."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, replace
from threading import Lock
from typing import Literal

from gunther.device_auth import WORKSPACE_PROTOCOL_VERSION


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


class MobileGatewayRuntime:
    """Publish gateway readiness without sharing secrets or mutable state."""

    def __init__(self, *, enabled: bool) -> None:
        self._lock = Lock()
        self._refresher: Callable[[], MobileGatewaySnapshot] | None = None
        self._snapshot = MobileGatewaySnapshot(
            enabled=enabled,
            running=False,
            address=None,
            ca_fingerprint=None,
            ca_certificate_pem=None,
            protocol_version=WORKSPACE_PROTOCOL_VERSION,
            error=None,
        )

    def set_refresher(
        self,
        refresher: Callable[[], MobileGatewaySnapshot] | None,
    ) -> None:
        with self._lock:
            self._refresher = refresher

    def refresh(self) -> MobileGatewaySnapshot:
        with self._lock:
            refresher = self._refresher
        if refresher is None:
            return self.snapshot()
        return refresher()

    def restarting(self, *, mode: Literal["lan", "relay"] = "lan") -> None:
        with self._lock:
            self._snapshot = MobileGatewaySnapshot(
                enabled=self._snapshot.enabled,
                running=False,
                address=None,
                ca_fingerprint=None,
                ca_certificate_pem=None,
                protocol_version=WORKSPACE_PROTOCOL_VERSION,
                error=None,
                mode=mode,
            )

    def prepared(
        self,
        *,
        address: str,
        ca_fingerprint: str,
        ca_certificate_pem: str,
        mode: Literal["lan", "relay"] = "lan",
    ) -> None:
        with self._lock:
            self._snapshot = MobileGatewaySnapshot(
                enabled=True,
                running=False,
                address=address,
                ca_fingerprint=ca_fingerprint,
                ca_certificate_pem=ca_certificate_pem,
                protocol_version=WORKSPACE_PROTOCOL_VERSION,
                error=None,
                mode=mode,
            )

    def started(self) -> None:
        with self._lock:
            self._snapshot = replace(self._snapshot, running=True, error=None)

    def stopped(self, error: str | None = None) -> None:
        with self._lock:
            self._snapshot = replace(self._snapshot, running=False, error=error)

    def snapshot(self) -> MobileGatewaySnapshot:
        with self._lock:
            return self._snapshot
