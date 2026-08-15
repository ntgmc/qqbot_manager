from __future__ import annotations

import asyncio
import json
import sqlite3
import time
from collections.abc import Callable
from contextlib import closing
from dataclasses import asdict
from pathlib import Path
from typing import Any, TypeVar

from .models import HomeworkScore, StageScore, SyncStatus


T = TypeVar("T")


class DifficultyDatabase:
    def __init__(self, path: Path):
        self.path = path
        self._write_lock = asyncio.Lock()

    def _connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(self.path)
        connection.row_factory = sqlite3.Row
        return connection

    async def _read(self, operation: Callable[[sqlite3.Connection], T]) -> T:
        def run() -> T:
            with closing(self._connect()) as connection:
                return operation(connection)

        return await asyncio.to_thread(run)

    async def _write(self, operation: Callable[[sqlite3.Connection], T]) -> T:
        async with self._write_lock:
            def run() -> T:
                with closing(self._connect()) as connection:
                    result = operation(connection)
                    connection.commit()
                    return result

            return await asyncio.to_thread(run)

    async def initialize(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)

        def run(connection: sqlite3.Connection) -> None:
            connection.execute("PRAGMA journal_mode=WAL")
            connection.execute("PRAGMA synchronous=NORMAL")
            connection.executescript(
                """
                CREATE TABLE IF NOT EXISTS meta (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS sync_runs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    status TEXT NOT NULL,
                    started_at INTEGER NOT NULL,
                    finished_at INTEGER,
                    summaries INTEGER NOT NULL DEFAULT 0,
                    eligible INTEGER NOT NULL DEFAULT 0,
                    details_fetched INTEGER NOT NULL DEFAULT 0,
                    stages INTEGER NOT NULL DEFAULT 0,
                    error TEXT NOT NULL DEFAULT ''
                );
                CREATE TABLE IF NOT EXISTS detail_cache (
                    homework_id INTEGER PRIMARY KEY,
                    summary_hash TEXT NOT NULL,
                    content_json TEXT NOT NULL,
                    updated_at INTEGER NOT NULL
                );
                CREATE TABLE IF NOT EXISTS homeworks (
                    snapshot_id INTEGER NOT NULL,
                    homework_id INTEGER NOT NULL,
                    stage_id TEXT NOT NULL,
                    mode_mask INTEGER NOT NULL,
                    payload_json TEXT NOT NULL,
                    PRIMARY KEY(snapshot_id, homework_id)
                );
                CREATE INDEX IF NOT EXISTS idx_homeworks_snapshot_stage
                ON homeworks(snapshot_id, stage_id, mode_mask);
                CREATE TABLE IF NOT EXISTS stage_scores (
                    snapshot_id INTEGER NOT NULL,
                    stage_id TEXT NOT NULL,
                    mode TEXT NOT NULL,
                    payload_json TEXT NOT NULL,
                    PRIMARY KEY(snapshot_id, stage_id, mode)
                );
                CREATE INDEX IF NOT EXISTS idx_stage_scores_snapshot_mode
                ON stage_scores(snapshot_id, mode);
                """
            )

        await self._write(run)

    async def start_sync(self) -> int:
        now = int(time.time())

        def run(connection: sqlite3.Connection) -> int:
            cursor = connection.execute(
                "INSERT INTO sync_runs(status, started_at) VALUES ('running', ?)",
                (now,),
            )
            return int(cursor.lastrowid)

        return await self._write(run)

    async def finish_sync(
        self,
        run_id: int,
        *,
        status: str,
        summaries: int = 0,
        eligible: int = 0,
        details_fetched: int = 0,
        stages: int = 0,
        error: str = "",
    ) -> None:
        now = int(time.time())

        def run(connection: sqlite3.Connection) -> None:
            connection.execute(
                """
                UPDATE sync_runs
                SET status = ?, finished_at = ?, summaries = ?, eligible = ?,
                    details_fetched = ?, stages = ?, error = ?
                WHERE id = ?
                """,
                (
                    status,
                    now,
                    summaries,
                    eligible,
                    details_fetched,
                    stages,
                    error[:1000],
                    run_id,
                ),
            )

        await self._write(run)

    async def get_detail_cache(
        self,
        homework_id: int,
        summary_hash: str,
    ) -> dict[str, Any] | None:
        def run(connection: sqlite3.Connection) -> dict[str, Any] | None:
            row = connection.execute(
                """
                SELECT content_json FROM detail_cache
                WHERE homework_id = ? AND summary_hash = ?
                """,
                (homework_id, summary_hash),
            ).fetchone()
            if row is None:
                return None
            try:
                value = json.loads(str(row["content_json"]))
            except json.JSONDecodeError:
                return None
            return value if isinstance(value, dict) else None

        return await self._read(run)

    async def save_detail_cache(
        self,
        homework_id: int,
        summary_hash: str,
        content: dict[str, Any],
    ) -> None:
        content_json = json.dumps(content, ensure_ascii=False, separators=(",", ":"))
        now = int(time.time())

        def run(connection: sqlite3.Connection) -> None:
            connection.execute(
                """
                INSERT INTO detail_cache(homework_id, summary_hash, content_json, updated_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(homework_id) DO UPDATE SET
                    summary_hash = excluded.summary_hash,
                    content_json = excluded.content_json,
                    updated_at = excluded.updated_at
                """,
                (homework_id, summary_hash, content_json, now),
            )

        await self._write(run)

    async def replace_snapshot(
        self,
        snapshot_id: int,
        homeworks: list[HomeworkScore],
        stages: list[StageScore],
    ) -> None:
        homework_rows = [
            (
                snapshot_id,
                score.homework_id,
                score.stage_id,
                score.mode_mask,
                json.dumps(asdict(score), ensure_ascii=False, separators=(",", ":")),
            )
            for score in homeworks
        ]
        stage_rows = [
            (
                snapshot_id,
                score.stage_id,
                score.mode,
                json.dumps(asdict(score), ensure_ascii=False, separators=(",", ":")),
            )
            for score in stages
        ]

        def run(connection: sqlite3.Connection) -> None:
            connection.execute("BEGIN IMMEDIATE")
            try:
                connection.executemany(
                    """
                    INSERT INTO homeworks(
                        snapshot_id, homework_id, stage_id, mode_mask, payload_json
                    ) VALUES (?, ?, ?, ?, ?)
                    """,
                    homework_rows,
                )
                connection.executemany(
                    """
                    INSERT INTO stage_scores(snapshot_id, stage_id, mode, payload_json)
                    VALUES (?, ?, ?, ?)
                    """,
                    stage_rows,
                )
                connection.execute(
                    """
                    INSERT INTO meta(key, value) VALUES ('active_snapshot_id', ?)
                    ON CONFLICT(key) DO UPDATE SET value = excluded.value
                    """,
                    (str(snapshot_id),),
                )
                connection.execute(
                    "DELETE FROM homeworks WHERE snapshot_id != ?",
                    (snapshot_id,),
                )
                connection.execute(
                    "DELETE FROM stage_scores WHERE snapshot_id != ?",
                    (snapshot_id,),
                )
                connection.commit()
            except Exception:
                connection.rollback()
                raise

        await self._write(run)

    async def active_snapshot_id(self) -> int | None:
        def run(connection: sqlite3.Connection) -> int | None:
            row = connection.execute(
                "SELECT value FROM meta WHERE key = 'active_snapshot_id'"
            ).fetchone()
            return int(row["value"]) if row is not None else None

        return await self._read(run)

    async def list_stage_scores(self, mode: str | None = None) -> list[StageScore]:
        snapshot_id = await self.active_snapshot_id()
        if snapshot_id is None:
            return []

        def run(connection: sqlite3.Connection) -> list[StageScore]:
            if mode is None:
                rows = connection.execute(
                    "SELECT payload_json FROM stage_scores WHERE snapshot_id = ?",
                    (snapshot_id,),
                ).fetchall()
            else:
                rows = connection.execute(
                    """
                    SELECT payload_json FROM stage_scores
                    WHERE snapshot_id = ? AND mode = ?
                    """,
                    (snapshot_id, mode),
                ).fetchall()
            return [StageScore(**json.loads(str(row["payload_json"]))) for row in rows]

        return await self._read(run)

    async def get_sync_status(self, *, running: bool) -> SyncStatus:
        active = await self.active_snapshot_id()

        def run(connection: sqlite3.Connection) -> SyncStatus:
            row = connection.execute(
                "SELECT * FROM sync_runs ORDER BY id DESC LIMIT 1"
            ).fetchone()
            if row is None:
                return SyncStatus(
                    running=running,
                    last_status=None,
                    last_started_at=None,
                    last_finished_at=None,
                    summaries=0,
                    eligible=0,
                    details_fetched=0,
                    stages=0,
                    error="",
                    active_snapshot_id=active,
                )
            return SyncStatus(
                running=running,
                last_status=str(row["status"]),
                last_started_at=int(row["started_at"]),
                last_finished_at=(
                    int(row["finished_at"]) if row["finished_at"] is not None else None
                ),
                summaries=int(row["summaries"]),
                eligible=int(row["eligible"]),
                details_fetched=int(row["details_fetched"]),
                stages=int(row["stages"]),
                error=str(row["error"]),
                active_snapshot_id=active,
            )

        return await self._read(run)

    async def is_stale(self, stale_hours: int) -> bool:
        def run(connection: sqlite3.Connection) -> bool:
            row = connection.execute(
                """
                SELECT finished_at FROM sync_runs
                WHERE status = 'success'
                ORDER BY id DESC LIMIT 1
                """
            ).fetchone()
            if row is None or row["finished_at"] is None:
                return True
            return int(row["finished_at"]) < int(time.time()) - stale_hours * 3600

        return await self._read(run)
