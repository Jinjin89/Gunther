"""Bounded admission control for the unauthenticated pairing exchange."""

from __future__ import annotations

import math
import threading
import time
from collections import OrderedDict, deque
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime


@dataclass(frozen=True, slots=True)
class PairingExchangeRejected(RuntimeError):
    detail: str
    retry_after_seconds: int


def _as_utc(value: datetime) -> datetime:
    return value.replace(tzinfo=UTC) if value.utcoffset() is None else value.astimezone(UTC)


class PairingExchangeGuard:
    """Track open pairing windows and bound exchange attempts and concurrency."""

    def __init__(
        self,
        *,
        max_attempts: int = 12,
        window_seconds: float = 10.0,
        max_concurrent: int = 4,
        max_sources: int = 1024,
    ) -> None:
        if min(max_attempts, max_concurrent, max_sources) < 1 or window_seconds <= 0:
            raise ValueError("Pairing exchange limits must be positive")
        self._max_attempts = max_attempts
        self._window_seconds = window_seconds
        self._max_sources = max_sources
        self._lock = threading.RLock()
        self._windows: dict[str, datetime] = {}
        self._attempts: OrderedDict[str, deque[float]] = OrderedDict()
        self._concurrency = threading.BoundedSemaphore(max_concurrent)

    @contextmanager
    def window_transaction(self) -> Iterator[None]:
        """Serialize database pairing changes with their in-memory window updates."""
        with self._lock:
            yield

    def open_window(self, pairing_id: str, expires_at: datetime) -> None:
        with self._lock:
            self._windows[pairing_id] = _as_utc(expires_at)

    def close_window(self, pairing_id: str) -> None:
        with self._lock:
            self._windows.pop(pairing_id, None)

    def close_all_windows(self) -> None:
        with self._lock:
            self._windows.clear()

    def sync_active_sessions(self, sessions: Iterable[tuple[str, datetime]]) -> None:
        """Replace the windows from a snapshot, reading lazy snapshots under the lock."""
        with self._lock:
            self._windows = {pairing_id: _as_utc(expires_at) for pairing_id, expires_at in sessions}

    def has_open_window(self, now: datetime | None = None) -> bool:
        with self._lock:
            if not self._windows:
                return False
            current_utc = datetime.now(UTC) if now is None else _as_utc(now)
            self._windows = {
                pairing_id: expires_at
                for pairing_id, expires_at in self._windows.items()
                if expires_at > current_utc
            }
            return bool(self._windows)

    @contextmanager
    def acquire(self, source: str) -> Iterator[None]:
        now = time.monotonic()
        retry_after = self._record_attempt(source or "unknown", now)
        if retry_after is not None:
            raise PairingExchangeRejected(
                "Too many pairing attempts from this device",
                retry_after,
            )
        if not self._concurrency.acquire(blocking=False):
            raise PairingExchangeRejected(
                "Too many pairing exchanges are in progress",
                1,
            )
        try:
            yield
        finally:
            self._concurrency.release()

    def _record_attempt(self, source: str, now: float) -> int | None:
        cutoff = now - self._window_seconds
        with self._lock:
            attempts = self._attempts.get(source)
            if attempts is None:
                if len(self._attempts) >= self._max_sources:
                    self._attempts.popitem(last=False)
                attempts = deque()
                self._attempts[source] = attempts
            else:
                self._attempts.move_to_end(source)
            while attempts and attempts[0] <= cutoff:
                attempts.popleft()
            if len(attempts) >= self._max_attempts:
                return max(1, math.ceil(attempts[0] + self._window_seconds - now))
            attempts.append(now)
            return None
