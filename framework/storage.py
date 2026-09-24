from __future__ import annotations

import asyncio
import copy
import json
import sqlite3
import threading
from collections.abc import Mapping
from pathlib import Path
from typing import Any, Protocol


class StateStore(Protocol):
    async def get(self, namespace: str, key: str, default: Any = None) -> Any:
        ...

    async def set(self, namespace: str, key: str, value: Any) -> None:
        ...

    async def delete(self, namespace: str, key: str) -> bool:
        ...

    async def list(self, namespace: str) -> Mapping[str, Any]:
        ...


class MemoryStateStore:
    def __init__(self) -> None:
        self._values: dict[str, dict[str, Any]] = {}
        self._lock = asyncio.Lock()

    async def get(self, namespace: str, key: str, default: Any = None) -> Any:
        async with self._lock:
            return copy.deepcopy(
                self._values.get(namespace, {}).get(key, default)
            )

    async def set(self, namespace: str, key: str, value: Any) -> None:
        async with self._lock:
            self._values.setdefault(namespace, {})[key] = copy.deepcopy(value)

    async def delete(self, namespace: str, key: str) -> bool:
        async with self._lock:
            values = self._values.get(namespace)
            if values is None or key not in values:
                return False
            del values[key]
            if not values:
                self._values.pop(namespace, None)
            return True

    async def list(self, namespace: str) -> Mapping[str, Any]:
        async with self._lock:
            return copy.deepcopy(self._values.get(namespace, {}))


class SQLiteStateStore:
    """JSON-backed namespaced state store for one local framework instance."""

    def __init__(self, path: str | Path) -> None:
        self.path = str(path)
        if self.path != ":memory:":
            Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        self._connection = sqlite3.connect(
            self.path,
            check_same_thread=False,
        )
        self._connection.execute(
            """
            CREATE TABLE IF NOT EXISTS framework_state (
                namespace TEXT NOT NULL,
                key TEXT NOT NULL,
                value TEXT NOT NULL,
                PRIMARY KEY(namespace, key)
            )
            """
        )
        self._connection.commit()
        self._lock = threading.RLock()

    async def get(self, namespace: str, key: str, default: Any = None) -> Any:
        return await asyncio.to_thread(self._get, namespace, key, default)

    def _get(self, namespace: str, key: str, default: Any) -> Any:
        with self._lock:
            row = self._connection.execute(
                "SELECT value FROM framework_state WHERE namespace = ? AND key = ?",
                (namespace, key),
            ).fetchone()
        return default if row is None else json.loads(str(row[0]))

    async def set(self, namespace: str, key: str, value: Any) -> None:
        encoded = json.dumps(value, ensure_ascii=False)
        await asyncio.to_thread(self._set, namespace, key, encoded)

    def _set(self, namespace: str, key: str, encoded: str) -> None:
        with self._lock, self._connection:
            self._connection.execute(
                """
                INSERT INTO framework_state(namespace, key, value)
                VALUES (?, ?, ?)
                ON CONFLICT(namespace, key) DO UPDATE SET value = excluded.value
                """,
                (namespace, key, encoded),
            )

    async def delete(self, namespace: str, key: str) -> bool:
        return await asyncio.to_thread(self._delete, namespace, key)

    def _delete(self, namespace: str, key: str) -> bool:
        with self._lock, self._connection:
            cursor = self._connection.execute(
                "DELETE FROM framework_state WHERE namespace = ? AND key = ?",
                (namespace, key),
            )
            return cursor.rowcount > 0

    async def list(self, namespace: str) -> Mapping[str, Any]:
        return await asyncio.to_thread(self._list, namespace)

    def _list(self, namespace: str) -> Mapping[str, Any]:
        with self._lock:
            rows = self._connection.execute(
                "SELECT key, value FROM framework_state WHERE namespace = ? ORDER BY key",
                (namespace,),
            ).fetchall()
        return {str(key): json.loads(str(value)) for key, value in rows}

    async def close(self) -> None:
        await asyncio.to_thread(self._close)

    def _close(self) -> None:
        with self._lock:
            self._connection.close()
