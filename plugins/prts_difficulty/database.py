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

from .models import SCORING_VERSION, HomeworkScore, OperatorObservation, StageScore, SyncStatus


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
                    phase TEXT NOT NULL DEFAULT 'starting',
                    started_at INTEGER NOT NULL,
                    finished_at INTEGER,
                    updated_at INTEGER NOT NULL DEFAULT 0,
                    summaries INTEGER NOT NULL DEFAULT 0,
                    summary_pages INTEGER NOT NULL DEFAULT 0,
                    summary_total INTEGER NOT NULL DEFAULT 0,
                    eligible INTEGER NOT NULL DEFAULT 0,
                    details_processed INTEGER NOT NULL DEFAULT 0,
                    details_total INTEGER NOT NULL DEFAULT 0,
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
                CREATE TABLE IF NOT EXISTS homework_operators (
                    snapshot_id INTEGER NOT NULL,
                    homework_id INTEGER NOT NULL,
                    stage_id TEXT NOT NULL,
                    mode_mask INTEGER NOT NULL,
                    operator_name TEXT NOT NULL,
                    payload_json TEXT NOT NULL,
                    PRIMARY KEY(snapshot_id, homework_id, operator_name)
                );
                CREATE INDEX IF NOT EXISTS idx_homework_operators_snapshot_stage
                ON homework_operators(snapshot_id, stage_id, mode_mask);
                CREATE INDEX IF NOT EXISTS idx_homework_operators_snapshot_name
                ON homework_operators(snapshot_id, operator_name);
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
            columns = {
                str(row["name"])
                for row in connection.execute("PRAGMA table_info(sync_runs)")
            }
            migrations = {
                "phase": "TEXT NOT NULL DEFAULT 'starting'",
                "updated_at": "INTEGER NOT NULL DEFAULT 0",
                "summary_pages": "INTEGER NOT NULL DEFAULT 0",
                "summary_total": "INTEGER NOT NULL DEFAULT 0",
                "details_processed": "INTEGER NOT NULL DEFAULT 0",
                "details_total": "INTEGER NOT NULL DEFAULT 0",
            }
            for column, definition in migrations.items():
                if column not in columns:
                    connection.execute(
                        f"ALTER TABLE sync_runs ADD COLUMN {column} {definition}"
                    )

        await self._write(run)

    async def clear_cache(self) -> int:
        if not self.path.is_file():
            return 0

        def disk_size() -> int:
            return sum(
                path.stat().st_size
                for path in (self.path, Path(f"{self.path}-wal"))
                if path.is_file()
            )

        def run(connection: sqlite3.Connection) -> int:
            before = disk_size()
            for table in (
                "detail_cache", "homeworks", "homework_operators",
                "stage_scores", "meta", "sync_runs",
            ):
                connection.execute(f"DELETE FROM {table}")
            connection.commit()
            connection.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            connection.execute("VACUUM")
            connection.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            return max(0, before - disk_size())

        return await self._write(run)

    async def start_sync(self) -> int:
        now = int(time.time())

        def run(connection: sqlite3.Connection) -> int:
            cursor = connection.execute(
                """
                INSERT INTO sync_runs(status, phase, started_at, updated_at)
                VALUES ('running', 'starting', ?, ?)
                """,
                (now, now),
            )
            return int(cursor.lastrowid)

        return await self._write(run)

    async def update_sync_progress(
        self,
        run_id: int,
        *,
        phase: str | None = None,
        summaries: int | None = None,
        summary_pages: int | None = None,
        summary_total: int | None = None,
        eligible: int | None = None,
        details_processed: int | None = None,
        details_total: int | None = None,
        details_fetched: int | None = None,
        stages: int | None = None,
    ) -> None:
        now = int(time.time())

        def run(connection: sqlite3.Connection) -> None:
            connection.execute(
                """
                UPDATE sync_runs
                SET phase = COALESCE(?, phase),
                    summaries = COALESCE(?, summaries),
                    summary_pages = COALESCE(?, summary_pages),
                    summary_total = COALESCE(?, summary_total),
                    eligible = COALESCE(?, eligible),
                    details_processed = COALESCE(?, details_processed),
                    details_total = COALESCE(?, details_total),
                    details_fetched = COALESCE(?, details_fetched),
                    stages = COALESCE(?, stages),
                    updated_at = ?
                WHERE id = ?
                """,
                (
                    phase,
                    summaries,
                    summary_pages,
                    summary_total,
                    eligible,
                    details_processed,
                    details_total,
                    details_fetched,
                    stages,
                    now,
                    run_id,
                ),
            )

        await self._write(run)

    async def finish_sync(
        self,
        run_id: int,
        *,
        status: str,
        summaries: int = 0,
        summary_pages: int = 0,
        summary_total: int = 0,
        eligible: int = 0,
        details_processed: int = 0,
        details_total: int = 0,
        details_fetched: int = 0,
        stages: int = 0,
        error: str = "",
    ) -> None:
        now = int(time.time())

        def run(connection: sqlite3.Connection) -> None:
            connection.execute(
                """
                UPDATE sync_runs
                SET status = ?, phase = ?, finished_at = ?, updated_at = ?,
                    summaries = ?, summary_pages = ?, summary_total = ?,
                    eligible = ?, details_processed = ?, details_total = ?,
                    details_fetched = ?, stages = ?, error = ?
                WHERE id = ?
                """,
                (
                    status,
                    status,
                    now,
                    now,
                    summaries,
                    summary_pages,
                    summary_total,
                    eligible,
                    details_processed,
                    details_total,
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
        if any(row.scoring_version != SCORING_VERSION for row in (*homeworks, *stages)):
            raise ValueError("评分快照模型版本不匹配")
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
        operator_rows = [
            (
                snapshot_id,
                score.homework_id,
                score.stage_id,
                score.mode_mask,
                observation.name,
                json.dumps(
                    {
                        "name": observation.name,
                        "operator_id": observation.operator_id,
                        "rarity": observation.rarity,
                        "occurrence_weight": observation.occurrence_weight,
                        "fixed": observation.fixed,
                        "known": observation.known,
                        "rarity_score": observation.rarity_score,
                        "training_score": observation.training_score,
                        "source_type": observation.source_type,
                        "training_specified": observation.training_specified,
                        "availability_known": observation.availability_known,
                    },
                    ensure_ascii=False,
                    separators=(",", ":"),
                ),
            )
            for score in homeworks
            for observation in score.operator_observations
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
                connection.executemany(
                    """
                    INSERT INTO homework_operators(
                        snapshot_id, homework_id, stage_id, mode_mask,
                        operator_name, payload_json
                    ) VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    operator_rows,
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
                    "INSERT INTO meta(key, value) VALUES ('scoring_version', ?) "
                    "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                    (SCORING_VERSION,),
                )
                connection.execute(
                    "DELETE FROM stage_scores WHERE snapshot_id != ?",
                    (snapshot_id,),
                )
                connection.execute(
                    "DELETE FROM homework_operators WHERE snapshot_id != ?",
                    (snapshot_id,),
                )
                connection.commit()
            except Exception:
                connection.rollback()
                raise

        await self._write(run)

    async def active_snapshot_id(self) -> int | None:
        def run(connection: sqlite3.Connection) -> int | None:
            version = connection.execute(
                "SELECT value FROM meta WHERE key = 'scoring_version'"
            ).fetchone()
            if version is None or version["value"] != SCORING_VERSION:
                return None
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
            result: list[StageScore] = []
            for row in rows:
                payload = json.loads(str(row["payload_json"]))
                payload["missing_fields"] = tuple(payload.get("missing_fields", ()))
                payload["unused_operators"] = tuple(payload.get("unused_operators", ()))
                result.append(StageScore(**payload))
            return result

        return await self._read(run)

    async def list_homework_scores(self) -> list[HomeworkScore]:
        snapshot_id = await self.active_snapshot_id()
        if snapshot_id is None:
            return []

        def run(connection: sqlite3.Connection) -> list[HomeworkScore]:
            homework_rows = connection.execute(
                "SELECT homework_id, payload_json FROM homeworks WHERE snapshot_id = ?",
                (snapshot_id,),
            ).fetchall()
            scores: dict[int, HomeworkScore] = {}
            for row in homework_rows:
                try:
                    payload = json.loads(str(row["payload_json"]))
                    if not isinstance(payload, dict):
                        continue
                    raw_observations = payload.pop("operator_observations", [])
                    for field in ("requirement_sources", "missing_fields", "selected_operators", "solutions", "unused_operators"):
                        payload[field] = tuple(payload.get(field, ()))
                    for solution in payload["solutions"]:
                        solution["operators"] = tuple(solution.get("operators", ()))
                    score = HomeworkScore(**payload)
                    score.operator_observations = tuple(
                        OperatorObservation(**item)
                        for item in raw_observations
                        if isinstance(item, dict)
                    )
                except (TypeError, ValueError, json.JSONDecodeError):
                    continue
                scores[int(row["homework_id"])] = score

            operator_rows = connection.execute(
                """
                SELECT homework_id, payload_json
                FROM homework_operators
                WHERE snapshot_id = ?
                ORDER BY homework_id, operator_name
                """,
                (snapshot_id,),
            ).fetchall()
            observations: dict[int, list[OperatorObservation]] = {}
            for row in operator_rows:
                try:
                    item = OperatorObservation(**json.loads(str(row["payload_json"])))
                except (TypeError, ValueError, json.JSONDecodeError):
                    continue
                observations.setdefault(int(row["homework_id"]), []).append(item)
            for homework_id, score in scores.items():
                if observations.get(homework_id):
                    score.operator_observations = tuple(observations[homework_id])
            return list(scores.values())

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
                    phase="idle",
                    last_started_at=None,
                    last_finished_at=None,
                    updated_at=None,
                    summaries=0,
                    summary_pages=0,
                    summary_total=0,
                    eligible=0,
                    details_processed=0,
                    details_total=0,
                    details_fetched=0,
                    stages=0,
                    error="",
                    active_snapshot_id=active,
                )
            return SyncStatus(
                running=running,
                last_status=str(row["status"]),
                phase=str(row["phase"]),
                last_started_at=int(row["started_at"]),
                last_finished_at=(
                    int(row["finished_at"]) if row["finished_at"] is not None else None
                ),
                updated_at=int(row["updated_at"]) if row["updated_at"] else None,
                summaries=int(row["summaries"]),
                summary_pages=int(row["summary_pages"]),
                summary_total=int(row["summary_total"]),
                eligible=int(row["eligible"]),
                details_processed=int(row["details_processed"]),
                details_total=int(row["details_total"]),
                details_fetched=int(row["details_fetched"]),
                stages=int(row["stages"]),
                error=str(row["error"]),
                active_snapshot_id=active,
            )

        return await self._read(run)

    async def is_stale(self, stale_hours: int) -> bool:
        if await self.active_snapshot_id() is None:
            return True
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
