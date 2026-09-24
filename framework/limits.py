from __future__ import annotations

import asyncio
import sqlite3
import time
from collections import defaultdict, deque
from collections.abc import Callable
from pathlib import Path
import threading

from .models import RateLimitPolicy


class InMemoryRateLimiter:
    """Atomic rolling-window limiter for a single process."""

    # ponytail: in-memory buckets and linear window scans; replace with a
    # durable atomic store and counters when restart or high throughput matters.

    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        self._last: dict[tuple[str, str], float] = {}
        self._calls: defaultdict[tuple[str, str], deque[float]] = defaultdict(deque)
        self._lock = asyncio.Lock()

    async def acquire(
        self,
        namespace: str,
        key: str,
        policy: RateLimitPolicy,
    ) -> bool:
        if not policy.enabled:
            return True

        now = self._clock()
        bucket_key = (namespace, key)
        async with self._lock:
            previous = self._last.get(bucket_key)
            if (
                previous is not None
                and now - previous < policy.interval_seconds
            ):
                return False

            calls = self._calls[bucket_key] if policy.windows else None
            max_window = max(
                (window.seconds for window in policy.windows), default=0.0
            )
            if calls is not None and max_window:
                cutoff = now - max_window
                while calls and calls[0] <= cutoff:
                    calls.popleft()

            for window in policy.windows:
                count = sum(
                    call > now - window.seconds
                    for call in calls or ()
                )
                if count >= window.max_calls:
                    return False

            self._last[bucket_key] = now
            if calls is not None:
                calls.append(now)
            return True

    async def clear(self) -> None:
        async with self._lock:
            self._last.clear()
            self._calls.clear()


class SQLiteRateLimiter:
    """Durable rolling-window limiter for one local framework instance."""

    def __init__(
        self,
        path: str | Path,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.path = str(path)
        if self.path != ":memory:":
            Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        self._connection = sqlite3.connect(self.path, check_same_thread=False)
        self._connection.execute(
            """
            CREATE TABLE IF NOT EXISTS framework_rate_calls (
                namespace TEXT NOT NULL,
                rate_key TEXT NOT NULL,
                called_at REAL NOT NULL
            )
            """
        )
        self._connection.execute(
            """
            CREATE INDEX IF NOT EXISTS idx_framework_rate_calls_lookup
            ON framework_rate_calls(namespace, rate_key, called_at)
            """
        )
        self._connection.commit()
        self._db_lock = threading.RLock()
        self._lock = asyncio.Lock()
        self._clock = clock

    async def acquire(
        self,
        namespace: str,
        key: str,
        policy: RateLimitPolicy,
    ) -> bool:
        if not policy.enabled:
            return True
        now = self._clock()
        async with self._lock:
            return await asyncio.to_thread(
                self._acquire,
                namespace,
                key,
                policy,
                now,
            )

    def _acquire(
        self,
        namespace: str,
        key: str,
        policy: RateLimitPolicy,
        now: float,
    ) -> bool:
        retention = max(
            policy.interval_seconds,
            *(window.seconds for window in policy.windows),
        )
        with self._db_lock, self._connection:
            self._connection.execute("BEGIN IMMEDIATE")
            self._connection.execute(
                """
                DELETE FROM framework_rate_calls
                WHERE namespace = ? AND rate_key = ? AND called_at <= ?
                """,
                (namespace, key, now - retention),
            )
            latest = self._connection.execute(
                """
                SELECT MAX(called_at) FROM framework_rate_calls
                WHERE namespace = ? AND rate_key = ?
                """,
                (namespace, key),
            ).fetchone()[0]
            if (
                latest is not None
                and now - float(latest) < policy.interval_seconds
            ):
                return False
            for window in policy.windows:
                count = self._connection.execute(
                    """
                    SELECT COUNT(*) FROM framework_rate_calls
                    WHERE namespace = ? AND rate_key = ? AND called_at > ?
                    """,
                    (namespace, key, now - window.seconds),
                ).fetchone()[0]
                if int(count) >= window.max_calls:
                    return False
            self._connection.execute(
                """
                INSERT INTO framework_rate_calls(namespace, rate_key, called_at)
                VALUES (?, ?, ?)
                """,
                (namespace, key, now),
            )
            return True

    async def clear(self) -> None:
        async with self._lock:
            await asyncio.to_thread(self._clear)

    def _clear(self) -> None:
        with self._db_lock, self._connection:
            self._connection.execute("DELETE FROM framework_rate_calls")

    async def close(self) -> None:
        async with self._lock:
            await asyncio.to_thread(self._close)

    def _close(self) -> None:
        with self._db_lock:
            self._connection.close()
