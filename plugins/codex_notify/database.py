from __future__ import annotations

import asyncio
import hashlib
import json
import secrets
import sqlite3
import time
from collections.abc import Callable
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from typing import TypeVar

from .models import MessageMode, Notification, NotificationPreferences


T = TypeVar("T")
MAX_PENDING_DELIVERIES = 1000


class QueueFull(RuntimeError):
    pass


@dataclass(frozen=True)
class Delivery:
    thread_id: str
    turn_id: str
    group_id: int
    message: str
    attempts: int
    user_id: int = 0
    mention_user_id: int = 0
    message_mode: MessageMode = "image"


class NotificationDatabase:
    def __init__(self, path: Path) -> None:
        self.path = path if path.is_absolute() else Path.cwd() / path
        self._write_lock = asyncio.Lock()

    async def _run(
        self, operation: Callable[[sqlite3.Connection], T], *, write: bool = True
    ) -> T:
        def run() -> T:
            with closing(sqlite3.connect(self.path, timeout=30)) as connection:
                connection.row_factory = sqlite3.Row
                connection.execute("PRAGMA foreign_keys=ON")
                result = operation(connection)
                if write:
                    connection.commit()
                return result

        async def execute() -> T:
            task = asyncio.create_task(asyncio.to_thread(run))
            try:
                return await asyncio.shield(task)
            except asyncio.CancelledError:
                # Keep the lock until SQLite has committed and closed the connection.
                await task
                raise

        if not write:
            return await execute()
        async with self._write_lock:
            return await execute()

    @staticmethod
    def _settle_notifications(connection: sqlite3.Connection, *, now: int) -> None:
        connection.execute(
            """
            UPDATE notifications SET completed_at = ?
            WHERE completed_at IS NULL AND NOT EXISTS (
                SELECT 1 FROM deliveries d
                WHERE d.thread_id = notifications.thread_id AND d.turn_id = notifications.turn_id
                    AND d.status NOT IN ('sent', 'cancelled')
            )
            """,
            (now,),
        )

    async def initialize(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)

        def run(connection: sqlite3.Connection) -> None:
            connection.execute("PRAGMA journal_mode=WAL")
            connection.executescript(
                """
                CREATE TABLE IF NOT EXISTS notifications (
                    thread_id TEXT NOT NULL,
                    turn_id TEXT NOT NULL,
                    message TEXT NOT NULL,
                    received_at INTEGER NOT NULL,
                    user_id INTEGER NOT NULL DEFAULT 0,
                    mention_user_id INTEGER NOT NULL DEFAULT 0,
                    message_mode TEXT NOT NULL DEFAULT 'image',
                    completed_at INTEGER,
                    PRIMARY KEY(thread_id, turn_id)
                );
                CREATE TABLE IF NOT EXISTS deliveries (
                    thread_id TEXT NOT NULL,
                    turn_id TEXT NOT NULL,
                    group_id INTEGER NOT NULL,
                    status TEXT NOT NULL DEFAULT 'pending',
                    attempts INTEGER NOT NULL DEFAULT 0,
                    next_attempt_at INTEGER NOT NULL,
                    sent_at INTEGER,
                    last_error TEXT NOT NULL DEFAULT '',
                    PRIMARY KEY(thread_id, turn_id, group_id),
                    FOREIGN KEY(thread_id, turn_id)
                        REFERENCES notifications(thread_id, turn_id)
                );
                CREATE INDEX IF NOT EXISTS idx_codex_deliveries_due
                    ON deliveries(status, next_attempt_at);
                CREATE TABLE IF NOT EXISTS notification_users (
                    user_id INTEGER PRIMARY KEY,
                    group_ids TEXT NOT NULL,
                    token_hash TEXT UNIQUE,
                    preferences TEXT NOT NULL DEFAULT '{}'
                );
                """
            )
            columns = {row[1] for row in connection.execute("PRAGMA table_info(notifications)")}
            for column in ("user_id", "mention_user_id"):
                if column not in columns:
                    connection.execute(
                        f"ALTER TABLE notifications ADD COLUMN {column} INTEGER NOT NULL DEFAULT 0"
                    )
            if "message_mode" not in columns:
                connection.execute(
                    "ALTER TABLE notifications ADD COLUMN message_mode TEXT NOT NULL DEFAULT 'image'"
                )
            if "completed_at" not in columns:
                connection.execute("ALTER TABLE notifications ADD COLUMN completed_at INTEGER")
            connection.execute(
                "CREATE INDEX IF NOT EXISTS idx_codex_notifications_completed ON notifications(completed_at)"
            )
            # Old terminal rows have no reliable cancellation time. Start their window now.
            self._settle_notifications(connection, now=int(time.time()))
            user_columns = {row[1] for row in connection.execute("PRAGMA table_info(notification_users)")}
            if "preferences" not in user_columns:
                connection.execute(
                    "ALTER TABLE notification_users ADD COLUMN preferences TEXT NOT NULL DEFAULT '{}'"
                )

        await self._run(run)

    async def list_users(self) -> list[dict[str, object]]:
        def run(connection: sqlite3.Connection) -> list[dict[str, object]]:
            return [
                {
                    "user_id": row["user_id"],
                    "group_ids": json.loads(row["group_ids"]),
                    "has_token": row["token_hash"] is not None,
                }
                for row in connection.execute("SELECT * FROM notification_users ORDER BY user_id")
            ]

        return await self._run(run, write=False)

    async def user_groups(self, user_id: int) -> set[int] | None:
        def run(connection: sqlite3.Connection) -> set[int] | None:
            row = connection.execute(
                "SELECT group_ids FROM notification_users WHERE user_id = ?", (user_id,)
            ).fetchone()
            return None if row is None else set(json.loads(row[0]))

        return await self._run(run, write=False)

    async def user_preferences(self, user_id: int) -> NotificationPreferences:
        def run(connection: sqlite3.Connection) -> NotificationPreferences:
            row = connection.execute(
                "SELECT preferences FROM notification_users WHERE user_id = ?", (user_id,)
            ).fetchone()
            return NotificationPreferences.model_validate_json(row[0]) if row else NotificationPreferences()

        return await self._run(run, write=False)

    async def save_preferences(self, user_id: int, preferences: NotificationPreferences) -> bool:
        cursor = await self._run(
            lambda connection: connection.execute(
                "UPDATE notification_users SET preferences = ? WHERE user_id = ?",
                (preferences.model_dump_json(), user_id),
            )
        )
        return bool(cursor.rowcount)

    async def save_user(self, user_id: int, group_ids: set[int]) -> None:
        await self._run(
            lambda connection: connection.execute(
                """
                INSERT INTO notification_users (user_id, group_ids) VALUES (?, ?)
                ON CONFLICT(user_id) DO UPDATE SET group_ids = excluded.group_ids
                """,
                (user_id, json.dumps(sorted(group_ids))),
            )
        )
        await self.cancel_user(user_id, group_ids)

    async def delete_user(self, user_id: int) -> None:
        await self._run(
            lambda connection: connection.execute(
                "DELETE FROM notification_users WHERE user_id = ?", (user_id,)
            )
        )
        await self.cancel_user(user_id, set())

    async def rotate_token(self, user_id: int) -> str | None:
        token = secrets.token_urlsafe(32)
        digest = hashlib.sha256(token.encode("ascii")).hexdigest()
        cursor = await self._run(
            lambda connection: connection.execute(
                "UPDATE notification_users SET token_hash = ? WHERE user_id = ?",
                (digest, user_id),
            )
        )
        return token if cursor.rowcount else None

    async def token_user(self, token: str) -> int | None:
        digest = hashlib.sha256(token.encode("utf-8")).hexdigest()

        def run(connection: sqlite3.Connection) -> int | None:
            row = connection.execute(
                "SELECT user_id FROM notification_users WHERE token_hash = ?", (digest,)
            ).fetchone()
            return None if row is None else int(row[0])

        return await self._run(run, write=False)

    async def cancel_user(self, user_id: int, group_ids: set[int], *, now: int | None = None) -> None:
        placeholders = ",".join("?" for _ in group_ids)
        condition = f"AND group_id NOT IN ({placeholders})" if placeholders else ""

        def run(connection: sqlite3.Connection) -> None:
            connection.execute(
                f"""
                UPDATE deliveries SET status = 'cancelled'
                WHERE status = 'pending' {condition}
                    AND (thread_id, turn_id) IN (
                        SELECT thread_id, turn_id FROM notifications WHERE user_id = ?
                    )
                """,
                (*sorted(group_ids), user_id),
            )
            self._settle_notifications(connection, now=int(time.time()) if now is None else now)

        await self._run(run)

    async def enqueue(
        self,
        notification: Notification,
        message: str,
        group_ids: set[int],
        *,
        now: int,
        user_id: int = 0,
        mention_user_id: int = 0,
        notify: bool = True,
        message_mode: MessageMode = "image",
    ) -> bool:
        # The space keeps Pi keys distinct from all valid incoming Codex IDs.
        thread_id = (
            f"pi {notification.thread_id}"
            if notification.source == "pi" else notification.thread_id
        )
        if user_id:
            thread_id = f"user {user_id} {thread_id}"
        turn_thread_id = thread_id
        if notification.type == "agent-approval-required":
            # Approval requests must not consume the turn's completion key.
            thread_id = f"{thread_id} approval {notification.request_id}"

        def run(connection: sqlite3.Connection) -> bool:
            connection.execute("BEGIN IMMEDIATE")
            if notification.type == "agent-approval-required" and connection.execute(
                "SELECT 1 FROM notifications WHERE thread_id = ? AND turn_id = ?",
                (turn_thread_id, notification.turn_id),
            ).fetchone():
                return False
            cursor = connection.execute(
                """
                INSERT OR IGNORE INTO notifications
                    (thread_id, turn_id, message, received_at, user_id, mention_user_id, message_mode)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (thread_id, notification.turn_id, message, now, user_id, mention_user_id, message_mode),
            )
            if not cursor.rowcount:
                return False
            if notification.type != "agent-approval-required":
                prefix = f"{turn_thread_id} approval "
                connection.execute(
                    """
                    UPDATE deliveries SET status = 'cancelled'
                    WHERE status = 'pending' AND turn_id = ?
                        AND substr(thread_id, 1, ?) = ?
                    """,
                    (notification.turn_id, len(prefix), prefix),
                )
            if notification.type == "agent-turn-cancelled" or not notify:
                self._settle_notifications(connection, now=now)
                return True
            pending = connection.execute(
                "SELECT COUNT(*) FROM deliveries WHERE status = 'pending'"
            ).fetchone()[0]
            if pending + len(group_ids) > MAX_PENDING_DELIVERIES:
                raise QueueFull()
            connection.executemany(
                """
                INSERT INTO deliveries
                    (thread_id, turn_id, group_id, next_attempt_at)
                VALUES (?, ?, ?, ?)
                """,
                [
                    (thread_id, notification.turn_id, group_id, now)
                    for group_id in sorted(group_ids)
                ],
            )
            self._settle_notifications(connection, now=now)
            return True

        return await self._run(run)

    async def list_due(self, *, now: int) -> list[Delivery]:
        def run(connection: sqlite3.Connection) -> list[Delivery]:
            rows = connection.execute(
                """
                SELECT d.thread_id, d.turn_id, d.group_id, n.message, d.attempts,
                    n.user_id, n.mention_user_id, n.message_mode
                FROM deliveries d JOIN notifications n
                    ON d.thread_id = n.thread_id AND d.turn_id = n.turn_id
                WHERE d.status = 'pending' AND d.next_attempt_at <= ?
                ORDER BY n.received_at, d.thread_id, d.turn_id, d.group_id
                LIMIT 50
                """,
                (now,),
            ).fetchall()
            return [Delivery(**dict(row)) for row in rows]

        return await self._run(run, write=False)

    async def mark_sent(self, delivery: Delivery, *, now: int) -> None:
        def run(connection: sqlite3.Connection) -> None:
            connection.execute(
                """
                UPDATE deliveries SET status = 'sent', sent_at = ?, last_error = ''
                WHERE thread_id = ? AND turn_id = ? AND group_id = ?
                    AND status = 'pending'
                """,
                (now, delivery.thread_id, delivery.turn_id, delivery.group_id),
            )
            self._settle_notifications(connection, now=now)

        await self._run(run)

    async def is_pending(self, delivery: Delivery) -> bool:
        return await self._run(
            lambda connection: connection.execute(
                """
                SELECT 1 FROM deliveries
                WHERE thread_id = ? AND turn_id = ? AND group_id = ? AND status = 'pending'
                """,
                (delivery.thread_id, delivery.turn_id, delivery.group_id),
            ).fetchone() is not None,
            write=False,
        )

    async def mark_failed(
        self, delivery: Delivery, *, next_attempt_at: int, error_type: str
    ) -> None:
        await self._run(
            lambda connection: connection.execute(
                """
                UPDATE deliveries SET attempts = attempts + 1,
                    next_attempt_at = ?, last_error = ?
                WHERE thread_id = ? AND turn_id = ? AND group_id = ?
                    AND status = 'pending'
                """,
                (
                    next_attempt_at, error_type,
                    delivery.thread_id, delivery.turn_id, delivery.group_id,
                ),
            )
        )

    async def cancel_disabled(self, enabled_group_ids: set[int], *, now: int | None = None) -> None:
        placeholders = ",".join("?" for _ in enabled_group_ids)
        condition = f"AND group_id NOT IN ({placeholders})" if placeholders else ""

        def run(connection: sqlite3.Connection) -> None:
            connection.execute(
                f"""
                UPDATE deliveries SET status = 'cancelled'
                WHERE status = 'pending' {condition}
                """,
                tuple(sorted(enabled_group_ids)),
            )
            self._settle_notifications(connection, now=int(time.time()) if now is None else now)

        await self._run(run)

    async def purge_completed(
        self, *, now: int, content_retention_days: int, dedup_retention_days: int,
    ) -> tuple[int, int]:
        if not 1 <= content_retention_days <= dedup_retention_days:
            raise ValueError("通知去重保留期不得短于正文保留期，且保留期至少为 1 天")
        content_cutoff = now - content_retention_days * 86400
        dedup_cutoff = now - dedup_retention_days * 86400

        def run(connection: sqlite3.Connection) -> tuple[int, int]:
            self._settle_notifications(connection, now=now)
            cleared = connection.execute(
                """
                UPDATE notifications SET message = ''
                WHERE completed_at < ? AND message != '' AND NOT EXISTS (
                    SELECT 1 FROM deliveries d
                    WHERE d.thread_id = notifications.thread_id AND d.turn_id = notifications.turn_id
                        AND d.status NOT IN ('sent', 'cancelled')
                )
                """,
                (content_cutoff,),
            ).rowcount
            connection.execute(
                """
                DELETE FROM deliveries WHERE (thread_id, turn_id) IN (
                    SELECT n.thread_id, n.turn_id FROM notifications n
                    WHERE n.completed_at < ? AND NOT EXISTS (
                        SELECT 1 FROM deliveries d
                        WHERE d.thread_id = n.thread_id AND d.turn_id = n.turn_id
                            AND d.status NOT IN ('sent', 'cancelled')
                    )
                )
                """,
                (content_cutoff,),
            )
            deleted = connection.execute(
                """
                DELETE FROM notifications WHERE completed_at < ? AND NOT EXISTS (
                    SELECT 1 FROM deliveries d
                    WHERE d.thread_id = notifications.thread_id AND d.turn_id = notifications.turn_id
                )
                """,
                (dedup_cutoff,),
            ).rowcount
            return cleared, deleted

        return await self._run(run)
