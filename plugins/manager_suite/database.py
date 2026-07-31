from __future__ import annotations

import asyncio
import json
import sqlite3
import time
from collections.abc import Callable, Sequence
from contextlib import closing
from pathlib import Path
from typing import Any, TypeVar

from nonebot import get_plugin_config

from .config import Config


T = TypeVar("T")


SCHEMA = """
PRAGMA journal_mode=WAL;
PRAGMA synchronous=NORMAL;
PRAGMA foreign_keys=ON;

CREATE TABLE IF NOT EXISTS messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    bot_id INTEGER NOT NULL,
    group_id INTEGER NOT NULL,
    sender_id INTEGER NOT NULL,
    message_seq INTEGER NOT NULL,
    event_time INTEGER NOT NULL,
    received_at INTEGER NOT NULL,
    plaintext TEXT NOT NULL,
    segments_json TEXT NOT NULL,
    recalled INTEGER NOT NULL DEFAULT 0,
    recalled_at INTEGER,
    recall_operator_id INTEGER,
    UNIQUE(group_id, message_seq)
);

CREATE INDEX IF NOT EXISTS idx_messages_group_time
ON messages(group_id, event_time);

CREATE INDEX IF NOT EXISTS idx_messages_group_sender_time
ON messages(group_id, sender_id, event_time);

CREATE TABLE IF NOT EXISTS incidents (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    group_id INTEGER NOT NULL,
    created_at INTEGER NOT NULL,
    detector TEXT NOT NULL,
    score INTEGER NOT NULL,
    summary TEXT NOT NULL,
    first_message_seq INTEGER,
    last_message_seq INTEGER,
    status TEXT NOT NULL DEFAULT 'open',
    handled_by INTEGER,
    handled_at INTEGER,
    resolution_note TEXT NOT NULL DEFAULT ''
);

CREATE INDEX IF NOT EXISTS idx_incidents_group_created
ON incidents(group_id, created_at DESC);

CREATE TABLE IF NOT EXISTS analysis_reports (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    group_id INTEGER NOT NULL,
    requested_by INTEGER NOT NULL,
    start_time INTEGER NOT NULL,
    end_time INTEGER NOT NULL,
    created_at INTEGER NOT NULL,
    model TEXT NOT NULL,
    message_count INTEGER NOT NULL,
    report TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS audit_logs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    actor_id INTEGER NOT NULL,
    action TEXT NOT NULL,
    target_group_id INTEGER,
    created_at INTEGER NOT NULL,
    detail TEXT NOT NULL DEFAULT ''
);

CREATE INDEX IF NOT EXISTS idx_audit_created
ON audit_logs(created_at DESC);

CREATE TABLE IF NOT EXISTS group_snapshots (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    group_id INTEGER NOT NULL,
    group_name TEXT NOT NULL,
    member_count INTEGER NOT NULL,
    max_member_count INTEGER NOT NULL,
    snapshot_at INTEGER NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_group_snapshots_group_time
ON group_snapshots(group_id, snapshot_at DESC);

CREATE TABLE IF NOT EXISTS member_snapshots (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    group_id INTEGER NOT NULL,
    user_id INTEGER NOT NULL,
    nickname TEXT NOT NULL,
    card TEXT NOT NULL,
    role TEXT NOT NULL,
    level INTEGER NOT NULL DEFAULT 0,
    join_time INTEGER NOT NULL,
    last_sent_time INTEGER NOT NULL,
    snapshot_at INTEGER NOT NULL,
    UNIQUE(group_id, user_id, snapshot_at)
);

CREATE INDEX IF NOT EXISTS idx_member_snapshots_group_time
ON member_snapshots(group_id, snapshot_at DESC);

CREATE TABLE IF NOT EXISTS group_settings (
    group_id INTEGER PRIMARY KEY,
    capacity_alert_threshold INTEGER,
    is_website_entry INTEGER NOT NULL DEFAULT 0,
    last_capacity_alert_at INTEGER,
    auto_cleanup_enabled INTEGER NOT NULL DEFAULT 0,
    cleanup_inactive_days INTEGER,
    cleanup_max_level INTEGER,
    last_auto_cleanup_at INTEGER,
    cleanup_two_person_approval INTEGER,
    updated_at INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS cleanup_requests (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    group_id INTEGER NOT NULL,
    requested_by INTEGER NOT NULL,
    inactive_days INTEGER NOT NULL,
    max_level INTEGER NOT NULL,
    created_at INTEGER NOT NULL,
    expires_at INTEGER NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending',
    reviewed_by INTEGER,
    reviewed_at INTEGER,
    detail TEXT NOT NULL DEFAULT '',
    snapshot_at INTEGER,
    candidate_count INTEGER NOT NULL DEFAULT 0,
    selected_count INTEGER NOT NULL DEFAULT 0,
    approved_user_ids_json TEXT NOT NULL DEFAULT '[]'
);

CREATE INDEX IF NOT EXISTS idx_cleanup_requests_status_expiry
ON cleanup_requests(status, expires_at);
"""


class Database:
    def __init__(self, path: Path):
        self.path = path if path.is_absolute() else Path.cwd() / path
        self._write_lock = asyncio.Lock()

    def _connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(self.path, timeout=30)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA busy_timeout=30000")
        connection.execute("PRAGMA foreign_keys=ON")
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

        def initialize_schema(connection: sqlite3.Connection) -> None:
            connection.executescript(SCHEMA)
            member_columns = {
                str(row["name"])
                for row in connection.execute(
                    "PRAGMA table_info(member_snapshots)"
                )
            }
            if "level" not in member_columns:
                connection.execute(
                    "ALTER TABLE member_snapshots "
                    "ADD COLUMN level INTEGER NOT NULL DEFAULT 0"
                )

            setting_columns = {
                str(row["name"])
                for row in connection.execute(
                    "PRAGMA table_info(group_settings)"
                )
            }
            migrations = {
                "auto_cleanup_enabled": (
                    "INTEGER NOT NULL DEFAULT 0"
                ),
                "cleanup_inactive_days": "INTEGER",
                "cleanup_max_level": "INTEGER",
                "last_auto_cleanup_at": "INTEGER",
                "cleanup_two_person_approval": "INTEGER",
            }
            for column, definition in migrations.items():
                if column not in setting_columns:
                    connection.execute(
                        f"ALTER TABLE group_settings "
                        f"ADD COLUMN {column} {definition}"
                    )

            incident_columns = {
                str(row["name"])
                for row in connection.execute(
                    "PRAGMA table_info(incidents)"
                )
            }
            incident_migrations = {
                "handled_by": "INTEGER",
                "handled_at": "INTEGER",
                "resolution_note": "TEXT NOT NULL DEFAULT ''",
            }
            for column, definition in incident_migrations.items():
                if column not in incident_columns:
                    connection.execute(
                        f"ALTER TABLE incidents ADD COLUMN {column} {definition}"
                    )

            cleanup_columns = {
                str(row["name"])
                for row in connection.execute(
                    "PRAGMA table_info(cleanup_requests)"
                )
            }
            cleanup_migrations = {
                "snapshot_at": "INTEGER",
                "candidate_count": "INTEGER NOT NULL DEFAULT 0",
                "selected_count": "INTEGER NOT NULL DEFAULT 0",
                "approved_user_ids_json": "TEXT NOT NULL DEFAULT '[]'",
            }
            for column, definition in cleanup_migrations.items():
                if column not in cleanup_columns:
                    connection.execute(
                        f"ALTER TABLE cleanup_requests "
                        f"ADD COLUMN {column} {definition}"
                    )

        await self._write(initialize_schema)

    async def save_message(
        self,
        *,
        bot_id: int,
        group_id: int,
        sender_id: int,
        message_seq: int,
        event_time: int,
        plaintext: str,
        segments_json: str,
    ) -> None:
        received_at = int(time.time())

        def insert(connection: sqlite3.Connection) -> None:
            connection.execute(
                """
                INSERT INTO messages (
                    bot_id, group_id, sender_id, message_seq, event_time,
                    received_at, plaintext, segments_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(group_id, message_seq) DO UPDATE SET
                    plaintext = excluded.plaintext,
                    segments_json = excluded.segments_json
                """,
                (
                    bot_id,
                    group_id,
                    sender_id,
                    message_seq,
                    event_time,
                    received_at,
                    plaintext,
                    segments_json,
                ),
            )

        await self._write(insert)

    async def mark_recalled(
        self,
        *,
        group_id: int,
        message_seq: int,
        operator_id: int,
    ) -> None:
        recalled_at = int(time.time())

        def update(connection: sqlite3.Connection) -> None:
            connection.execute(
                """
                UPDATE messages
                SET recalled = 1, recalled_at = ?, recall_operator_id = ?
                WHERE group_id = ? AND message_seq = ?
                """,
                (recalled_at, operator_id, group_id, message_seq),
            )

        await self._write(update)

    async def fetch_messages(
        self,
        *,
        group_id: int,
        start_time: int,
        end_time: int,
        limit: int,
    ) -> list[dict[str, Any]]:
        def select(connection: sqlite3.Connection) -> list[dict[str, Any]]:
            rows = connection.execute(
                """
                SELECT id, group_id, sender_id, message_seq, event_time,
                       plaintext, segments_json, recalled
                FROM messages
                WHERE group_id = ? AND event_time >= ? AND event_time <= ?
                ORDER BY event_time ASC, message_seq ASC
                LIMIT ?
                """,
                (group_id, start_time, end_time, limit),
            ).fetchall()
            return [dict(row) for row in rows]

        return await self._read(select)

    async def purge_messages_before(self, cutoff: int) -> int:
        def delete(connection: sqlite3.Connection) -> int:
            cursor = connection.execute(
                "DELETE FROM messages WHERE event_time < ?",
                (cutoff,),
            )
            return cursor.rowcount

        return await self._write(delete)

    async def create_incident(
        self,
        *,
        group_id: int,
        detector: str,
        score: int,
        summary: str,
        first_message_seq: int | None,
        last_message_seq: int | None,
    ) -> int:
        created_at = int(time.time())

        def insert(connection: sqlite3.Connection) -> int:
            cursor = connection.execute(
                """
                INSERT INTO incidents (
                    group_id, created_at, detector, score, summary,
                    first_message_seq, last_message_seq
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    group_id,
                    created_at,
                    detector,
                    score,
                    summary,
                    first_message_seq,
                    last_message_seq,
                ),
            )
            return int(cursor.lastrowid)

        return await self._write(insert)

    async def list_incidents(
        self,
        *,
        group_id: int | None = None,
        limit: int = 20,
        statuses: set[str] | None = None,
    ) -> list[dict[str, Any]]:
        def select(connection: sqlite3.Connection) -> list[dict[str, Any]]:
            clauses: list[str] = []
            parameters: list[Any] = []
            if group_id is not None:
                clauses.append("group_id = ?")
                parameters.append(group_id)
            if statuses:
                placeholders = ", ".join("?" for _ in statuses)
                clauses.append(f"status IN ({placeholders})")
                parameters.extend(sorted(statuses))
            where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
            parameters.append(max(1, min(limit, 100)))
            rows = connection.execute(
                f"""
                SELECT * FROM incidents
                {where}
                ORDER BY created_at DESC LIMIT ?
                """,
                parameters,
            ).fetchall()
            return [dict(row) for row in rows]

        return await self._read(select)

    async def get_incident(self, incident_id: int) -> dict[str, Any] | None:
        def select(connection: sqlite3.Connection) -> dict[str, Any] | None:
            row = connection.execute(
                "SELECT * FROM incidents WHERE id = ?",
                (incident_id,),
            ).fetchone()
            return dict(row) if row is not None else None

        return await self._read(select)

    async def transition_incident(
        self,
        *,
        incident_id: int,
        expected_statuses: set[str],
        new_status: str,
        handled_by: int,
        resolution_note: str = "",
        handled_at: int | None = None,
    ) -> dict[str, Any] | None:
        allowed_sources = {
            "acknowledged": {"open"},
            "resolved": {"open", "acknowledged"},
            "false_positive": {"open", "acknowledged"},
            "open": {"resolved", "false_positive"},
        }
        valid_sources = allowed_sources.get(new_status)
        if (
            valid_sources is None
            or not expected_statuses
            or not expected_statuses <= valid_sources
        ):
            raise ValueError("事件状态无效。")
        if new_status == "open" and not resolution_note.strip():
            raise ValueError("重新打开事件时必须填写原因。")
        transition_time = int(time.time()) if handled_at is None else handled_at

        def update(connection: sqlite3.Connection) -> dict[str, Any] | None:
            placeholders = ", ".join("?" for _ in expected_statuses)
            cursor = connection.execute(
                f"""
                UPDATE incidents
                SET status = ?, handled_by = ?, handled_at = ?,
                    resolution_note = ?
                WHERE id = ? AND status IN ({placeholders})
                """,
                (
                    new_status,
                    handled_by,
                    transition_time,
                    resolution_note,
                    incident_id,
                    *sorted(expected_statuses),
                ),
            )
            if cursor.rowcount != 1:
                return None
            row = connection.execute(
                "SELECT * FROM incidents WHERE id = ?",
                (incident_id,),
            ).fetchone()
            return dict(row) if row is not None else None

        return await self._write(update)

    async def fetch_incident_messages(
        self,
        *,
        group_id: int,
        first_message_seq: int | None,
        last_message_seq: int | None,
        limit: int = 20,
    ) -> list[dict[str, Any]]:
        if first_message_seq is None or last_message_seq is None:
            return []

        def select(connection: sqlite3.Connection) -> list[dict[str, Any]]:
            rows = connection.execute(
                """
                SELECT * FROM messages
                WHERE group_id = ? AND message_seq BETWEEN ? AND ?
                ORDER BY message_seq ASC LIMIT ?
                """,
                (
                    group_id,
                    first_message_seq,
                    last_message_seq,
                    max(1, min(limit, 50)),
                ),
            ).fetchall()
            return [dict(row) for row in rows]

        return await self._read(select)

    async def save_analysis_report(
        self,
        *,
        group_id: int,
        requested_by: int,
        start_time: int,
        end_time: int,
        model: str,
        message_count: int,
        report: str,
    ) -> int:
        created_at = int(time.time())

        def insert(connection: sqlite3.Connection) -> int:
            cursor = connection.execute(
                """
                INSERT INTO analysis_reports (
                    group_id, requested_by, start_time, end_time,
                    created_at, model, message_count, report
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    group_id,
                    requested_by,
                    start_time,
                    end_time,
                    created_at,
                    model,
                    message_count,
                    report,
                ),
            )
            return int(cursor.lastrowid)

        return await self._write(insert)

    async def record_audit(
        self,
        *,
        actor_id: int,
        action: str,
        target_group_id: int | None,
        detail: str = "",
    ) -> None:
        created_at = int(time.time())

        def insert(connection: sqlite3.Connection) -> None:
            connection.execute(
                """
                INSERT INTO audit_logs (
                    actor_id, action, target_group_id, created_at, detail
                ) VALUES (?, ?, ?, ?, ?)
                """,
                (actor_id, action, target_group_id, created_at, detail),
            )

        await self._write(insert)

    async def list_audit_logs(
        self,
        *,
        group_id: int | None = None,
        actor_id: int | None = None,
        action: str | None = None,
        limit: int = 20,
    ) -> list[dict[str, Any]]:
        def select(connection: sqlite3.Connection) -> list[dict[str, Any]]:
            clauses: list[str] = []
            parameters: list[Any] = []
            if group_id is not None:
                clauses.append("target_group_id = ?")
                parameters.append(group_id)
            if actor_id is not None:
                clauses.append("actor_id = ?")
                parameters.append(actor_id)
            if action:
                clauses.append("action = ?")
                parameters.append(action)
            where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
            parameters.append(max(1, min(limit, 100)))
            rows = connection.execute(
                f"""
                SELECT * FROM audit_logs
                {where}
                ORDER BY created_at DESC LIMIT ?
                """,
                parameters,
            ).fetchall()
            return [dict(row) for row in rows]

        return await self._read(select)

    async def save_member_snapshot(
        self,
        *,
        group_id: int,
        group_name: str,
        member_count: int,
        max_member_count: int,
        members: Sequence[Any],
        snapshot_at: int,
    ) -> None:
        def insert(connection: sqlite3.Connection) -> None:
            connection.execute(
                """
                INSERT INTO group_snapshots (
                    group_id, group_name, member_count,
                    max_member_count, snapshot_at
                ) VALUES (?, ?, ?, ?, ?)
                """,
                (
                    group_id,
                    group_name,
                    member_count,
                    max_member_count,
                    snapshot_at,
                ),
            )
            connection.executemany(
                """
                INSERT OR REPLACE INTO member_snapshots (
                    group_id, user_id, nickname, card, role,
                    level, join_time, last_sent_time, snapshot_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                [
                    (
                        group_id,
                        member.user_id,
                        member.nickname,
                        member.card,
                        member.role,
                        int(getattr(member, "level", 0) or 0),
                        member.join_time,
                        member.last_sent_time,
                        snapshot_at,
                    )
                    for member in members
                ],
            )

        await self._write(insert)

    async def save_group_snapshot(
        self,
        *,
        group_id: int,
        group_name: str,
        member_count: int,
        max_member_count: int,
        snapshot_at: int,
    ) -> None:
        def insert(connection: sqlite3.Connection) -> None:
            connection.execute(
                """
                INSERT INTO group_snapshots (
                    group_id, group_name, member_count,
                    max_member_count, snapshot_at
                ) VALUES (?, ?, ?, ?, ?)
                """,
                (
                    group_id,
                    group_name,
                    member_count,
                    max_member_count,
                    snapshot_at,
                ),
            )

        await self._write(insert)

    async def set_capacity_threshold(self, group_id: int, threshold: int) -> None:
        updated_at = int(time.time())

        def upsert(connection: sqlite3.Connection) -> None:
            connection.execute(
                """
                INSERT INTO group_settings (
                    group_id, capacity_alert_threshold, updated_at
                ) VALUES (?, ?, ?)
                ON CONFLICT(group_id) DO UPDATE SET
                    capacity_alert_threshold = excluded.capacity_alert_threshold,
                    updated_at = excluded.updated_at
                """,
                (group_id, threshold, updated_at),
            )

        await self._write(upsert)

    async def set_auto_cleanup_setting(
        self,
        *,
        group_id: int,
        enabled: bool,
        inactive_days: int,
        max_level: int,
    ) -> None:
        updated_at = int(time.time())

        def upsert(connection: sqlite3.Connection) -> None:
            connection.execute(
                """
                INSERT INTO group_settings (
                    group_id, auto_cleanup_enabled,
                    cleanup_inactive_days, cleanup_max_level, updated_at
                ) VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(group_id) DO UPDATE SET
                    auto_cleanup_enabled = excluded.auto_cleanup_enabled,
                    cleanup_inactive_days = excluded.cleanup_inactive_days,
                    cleanup_max_level = excluded.cleanup_max_level,
                    updated_at = excluded.updated_at
                """,
                (
                    group_id,
                    int(enabled),
                    inactive_days,
                    max_level,
                    updated_at,
                ),
            )

        await self._write(upsert)

    async def list_auto_cleanup_settings(
        self,
        *,
        enabled_only: bool = False,
    ) -> list[dict[str, Any]]:
        def select(connection: sqlite3.Connection) -> list[dict[str, Any]]:
            where = "WHERE auto_cleanup_enabled = 1" if enabled_only else ""
            rows = connection.execute(
                f"""
                SELECT group_id, auto_cleanup_enabled,
                       cleanup_inactive_days, cleanup_max_level,
                       last_auto_cleanup_at, cleanup_two_person_approval,
                       updated_at
                FROM group_settings
                {where}
                ORDER BY group_id
                """
            ).fetchall()
            return [dict(row) for row in rows]

        return await self._read(select)

    async def should_run_auto_cleanup(
        self,
        *,
        group_id: int,
        now: int,
        interval_seconds: int,
    ) -> bool:
        setting = await self.get_group_setting(group_id)
        if setting is None or not bool(setting["auto_cleanup_enabled"]):
            return False
        last_run = setting["last_auto_cleanup_at"]
        return last_run is None or now - int(last_run) >= interval_seconds

    async def mark_auto_cleanup_run(
        self,
        *,
        group_id: int,
        run_at: int,
    ) -> None:
        def upsert(connection: sqlite3.Connection) -> None:
            connection.execute(
                """
                INSERT INTO group_settings (
                    group_id, last_auto_cleanup_at, updated_at
                ) VALUES (?, ?, ?)
                ON CONFLICT(group_id) DO UPDATE SET
                    last_auto_cleanup_at = excluded.last_auto_cleanup_at,
                    updated_at = excluded.updated_at
                """,
                (group_id, run_at, run_at),
            )

        await self._write(upsert)

    async def set_cleanup_approval_setting(
        self,
        *,
        group_id: int,
        enabled: bool,
    ) -> None:
        updated_at = int(time.time())

        def upsert(connection: sqlite3.Connection) -> None:
            connection.execute(
                """
                INSERT INTO group_settings (
                    group_id, cleanup_two_person_approval, updated_at
                ) VALUES (?, ?, ?)
                ON CONFLICT(group_id) DO UPDATE SET
                    cleanup_two_person_approval =
                        excluded.cleanup_two_person_approval,
                    updated_at = excluded.updated_at
                """,
                (group_id, int(enabled), updated_at),
            )

        await self._write(upsert)

    async def create_cleanup_request(
        self,
        *,
        group_id: int,
        requested_by: int,
        inactive_days: int,
        max_level: int,
        expires_at: int,
        snapshot_at: int | None = None,
        candidate_count: int = 0,
        selected_count: int = 0,
        approved_user_ids: Sequence[int] | None = None,
    ) -> int:
        created_at = int(time.time())
        approved_json = json.dumps(
            sorted({int(user_id) for user_id in approved_user_ids or ()})
        )

        def insert(connection: sqlite3.Connection) -> int:
            connection.execute(
                """
                UPDATE cleanup_requests
                SET status = 'superseded', detail = '由新请求替代'
                WHERE group_id = ? AND status = 'pending'
                """,
                (group_id,),
            )
            cursor = connection.execute(
                """
                INSERT INTO cleanup_requests (
                    group_id, requested_by, inactive_days, max_level,
                    created_at, expires_at, snapshot_at, candidate_count,
                    selected_count, approved_user_ids_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    group_id,
                    requested_by,
                    inactive_days,
                    max_level,
                    created_at,
                    expires_at,
                    snapshot_at,
                    candidate_count,
                    selected_count,
                    approved_json,
                ),
            )
            return int(cursor.lastrowid)

        return await self._write(insert)

    async def get_pending_cleanup_request(
        self,
        group_id: int,
        *,
        now: int | None = None,
    ) -> dict[str, Any] | None:
        current = int(time.time()) if now is None else now

        def select(connection: sqlite3.Connection) -> dict[str, Any] | None:
            row = connection.execute(
                """
                SELECT * FROM cleanup_requests
                WHERE group_id = ? AND status = 'pending' AND expires_at > ?
                ORDER BY created_at DESC LIMIT 1
                """,
                (group_id, current),
            ).fetchone()
            return dict(row) if row is not None else None

        return await self._read(select)

    async def get_cleanup_request(
        self,
        request_id: int,
    ) -> dict[str, Any] | None:
        def select(connection: sqlite3.Connection) -> dict[str, Any] | None:
            row = connection.execute(
                "SELECT * FROM cleanup_requests WHERE id = ?",
                (request_id,),
            ).fetchone()
            return dict(row) if row is not None else None

        return await self._read(select)

    async def list_pending_cleanup_requests(
        self,
        *,
        now: int,
        group_id: int | None = None,
    ) -> list[dict[str, Any]]:
        def select(connection: sqlite3.Connection) -> list[dict[str, Any]]:
            parameters: list[int] = [now]
            group_filter = ""
            if group_id is not None:
                group_filter = "AND group_id = ?"
                parameters.append(group_id)
            rows = connection.execute(
                f"""
                SELECT * FROM cleanup_requests
                WHERE status = 'pending' AND expires_at > ?
                {group_filter}
                ORDER BY created_at DESC
                """,
                parameters,
            ).fetchall()
            return [dict(row) for row in rows]

        return await self._read(select)

    async def claim_cleanup_request(
        self,
        *,
        request_id: int,
        reviewer_id: int,
        now: int,
    ) -> dict[str, Any] | None:
        def claim(connection: sqlite3.Connection) -> dict[str, Any] | None:
            cursor = connection.execute(
                """
                UPDATE cleanup_requests
                SET status = 'executing', reviewed_by = ?, reviewed_at = ?
                WHERE id = ?
                  AND status = 'pending'
                  AND expires_at > ?
                  AND requested_by <> ?
                """,
                (reviewer_id, now, request_id, now, reviewer_id),
            )
            if cursor.rowcount != 1:
                return None
            row = connection.execute(
                "SELECT * FROM cleanup_requests WHERE id = ?",
                (request_id,),
            ).fetchone()
            return dict(row) if row is not None else None

        return await self._write(claim)

    async def reject_cleanup_request(
        self,
        *,
        request_id: int,
        reviewer_id: int,
        now: int,
    ) -> bool:
        def reject(connection: sqlite3.Connection) -> bool:
            cursor = connection.execute(
                """
                UPDATE cleanup_requests
                SET status = 'rejected', reviewed_by = ?, reviewed_at = ?
                WHERE id = ?
                  AND status = 'pending'
                  AND expires_at > ?
                  AND requested_by <> ?
                """,
                (reviewer_id, now, request_id, now, reviewer_id),
            )
            return cursor.rowcount == 1

        return await self._write(reject)

    async def finish_cleanup_request(
        self,
        *,
        request_id: int,
        status: str,
        detail: str,
    ) -> None:
        if status not in {"executed", "failed"}:
            raise ValueError("审批请求结束状态无效。")

        def update(connection: sqlite3.Connection) -> None:
            connection.execute(
                """
                UPDATE cleanup_requests
                SET status = ?, detail = ?
                WHERE id = ? AND status = 'executing'
                """,
                (status, detail, request_id),
            )

        await self._write(update)

    async def set_website_entry_group(self, group_id: int) -> None:
        updated_at = int(time.time())

        def update(connection: sqlite3.Connection) -> None:
            connection.execute(
                "UPDATE group_settings SET is_website_entry = 0"
            )
            connection.execute(
                """
                INSERT INTO group_settings (
                    group_id, is_website_entry, updated_at
                ) VALUES (?, 1, ?)
                ON CONFLICT(group_id) DO UPDATE SET
                    is_website_entry = 1,
                    updated_at = excluded.updated_at
                """,
                (group_id, updated_at),
            )

        await self._write(update)

    async def get_group_setting(self, group_id: int) -> dict[str, Any] | None:
        def select(connection: sqlite3.Connection) -> dict[str, Any] | None:
            row = connection.execute(
                "SELECT * FROM group_settings WHERE group_id = ?",
                (group_id,),
            ).fetchone()
            return dict(row) if row is not None else None

        return await self._read(select)

    async def get_website_entry_group(self) -> int | None:
        def select(connection: sqlite3.Connection) -> int | None:
            row = connection.execute(
                """
                SELECT group_id FROM group_settings
                WHERE is_website_entry = 1 LIMIT 1
                """
            ).fetchone()
            return int(row["group_id"]) if row is not None else None

        return await self._read(select)

    async def should_send_capacity_alert(
        self,
        *,
        group_id: int,
        now: int,
        cooldown_seconds: int,
    ) -> bool:
        setting = await self.get_group_setting(group_id)
        if setting is None or setting["last_capacity_alert_at"] is None:
            return True
        return now - int(setting["last_capacity_alert_at"]) >= cooldown_seconds

    async def mark_capacity_alert_sent(self, group_id: int, sent_at: int) -> None:
        def upsert(connection: sqlite3.Connection) -> None:
            connection.execute(
                """
                INSERT INTO group_settings (
                    group_id, last_capacity_alert_at, updated_at
                ) VALUES (?, ?, ?)
                ON CONFLICT(group_id) DO UPDATE SET
                    last_capacity_alert_at = excluded.last_capacity_alert_at,
                    updated_at = excluded.updated_at
                """,
                (group_id, sent_at, sent_at),
            )

        await self._write(upsert)

    async def system_status(self) -> dict[str, int]:
        def select(connection: sqlite3.Connection) -> dict[str, int]:
            tables = (
                "messages",
                "incidents",
                "analysis_reports",
                "group_snapshots",
                "member_snapshots",
                "audit_logs",
            )
            return {
                table: int(
                    connection.execute(
                        f"SELECT COUNT(*) FROM {table}"
                    ).fetchone()[0]
                )
                for table in tables
            }

        return await self._read(select)

    async def workflow_counts(
        self,
        *,
        group_id: int | None = None,
        now: int | None = None,
    ) -> dict[str, int]:
        current = int(time.time()) if now is None else now

        def select(connection: sqlite3.Connection) -> dict[str, int]:
            incident_filter = "" if group_id is None else "AND group_id = ?"
            cleanup_filter = "" if group_id is None else "AND group_id = ?"
            incident_parameters: tuple[Any, ...] = () if group_id is None else (group_id,)
            cleanup_parameters: tuple[Any, ...] = (
                (current,) if group_id is None else (current, group_id)
            )
            return {
                "active_incidents": int(
                    connection.execute(
                        f"""
                        SELECT COUNT(*) FROM incidents
                        WHERE status IN ('open', 'acknowledged')
                        {incident_filter}
                        """,
                        incident_parameters,
                    ).fetchone()[0]
                ),
                "pending_cleanup_requests": int(
                    connection.execute(
                        f"""
                        SELECT COUNT(*) FROM cleanup_requests
                        WHERE status = 'pending' AND expires_at > ?
                        {cleanup_filter}
                        """,
                        cleanup_parameters,
                    ).fetchone()[0]
                ),
                "automatic_cleanup_groups": int(
                    connection.execute(
                        """
                        SELECT COUNT(*) FROM group_settings
                        WHERE auto_cleanup_enabled = 1
                        """
                    ).fetchone()[0]
                ),
            }

        return await self._read(select)

    async def latest_member_snapshot_at(self, group_id: int) -> int | None:
        def select(connection: sqlite3.Connection) -> int | None:
            row = connection.execute(
                """
                SELECT MAX(snapshot_at) AS snapshot_at
                FROM member_snapshots WHERE group_id = ?
                """,
                (group_id,),
            ).fetchone()
            value = row["snapshot_at"] if row is not None else None
            return int(value) if value is not None else None

        return await self._read(select)


plugin_config = get_plugin_config(Config)
store = Database(plugin_config.message_database_path)
