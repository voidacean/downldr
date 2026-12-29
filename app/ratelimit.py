"""Small in-memory sliding-window rate limiter for public-facing abuse control."""

from __future__ import annotations

import threading
import time
from collections import deque


class SlidingWindowRateLimiter:
    def __init__(self, *, limit: int, window_seconds: int) -> None:
        self._limit = max(1, limit)
        self._window = float(max(1, window_seconds))
        self._hits: dict[str, deque[float]] = {}
        self._lock = threading.Lock()
        self._last_sweep = time.monotonic()

    def allow(self, key: str) -> tuple[bool, int]:
        """Record an attempt for ``key``.

        Returns ``(allowed, retry_after_seconds)``. Rejected attempts are not
        counted, so retrying after the window has room succeeds immediately.
        """
        now = time.monotonic()
        cutoff = now - self._window

        with self._lock:
            self._sweep(now, cutoff)

            bucket = self._hits.get(key)
            if bucket is None:
                bucket = deque()
                self._hits[key] = bucket

            while bucket and bucket[0] <= cutoff:
                bucket.popleft()

            if len(bucket) >= self._limit:
                retry_after = max(1, int(self._window - (now - bucket[0])) + 1)
                return False, retry_after

            bucket.append(now)
            return True, 0

    def _sweep(self, now: float, cutoff: float) -> None:
        if now - self._last_sweep < self._window:
            return
        self._last_sweep = now
        stale_keys = []
        for key, bucket in self._hits.items():
            while bucket and bucket[0] <= cutoff:
                bucket.popleft()
            if not bucket:
                stale_keys.append(key)
        for key in stale_keys:
            del self._hits[key]
