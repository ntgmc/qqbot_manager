from __future__ import annotations

import asyncio
import hashlib
import json
import sqlite3
import time
from collections.abc import Callable, Iterable
from contextlib import closing
from pathlib import Path
from typing import Any, TypeVar

from .models import Delivery, DeliveryBatch, ReminderEvent, SourceObservation


T = TypeVar("T")


class ReminderDatabase:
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

            # A cancelled await must not release the write lock before SQLite commits.
            task = asyncio.create_task(asyncio.to_thread(run))
            try:
                return await asyncio.shield(task)
            except asyncio.CancelledError:
                await task
                raise

    async def initialize(self) -> bool:
        self.path.parent.mkdir(parents=True, exist_ok=True)

        def run(connection: sqlite3.Connection) -> bool:
            connection.execute("PRAGMA journal_mode=WAL")
            connection.execute("PRAGMA synchronous=NORMAL")
            connection.executescript(
                """
                CREATE TABLE IF NOT EXISTS meta (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS source_revisions (
                    source TEXT NOT NULL,
                    page_title TEXT NOT NULL,
                    revision TEXT NOT NULL,
                    updated_at INTEGER NOT NULL,
                    PRIMARY KEY(source, page_title)
                );
                CREATE TABLE IF NOT EXISTS source_observations (
                    source_key TEXT PRIMARY KEY,
                    canonical_key TEXT NOT NULL,
                    source TEXT NOT NULL,
                    activity_key TEXT NOT NULL,
                    page_title TEXT NOT NULL,
                    revision TEXT NOT NULL,
                    category TEXT NOT NULL,
                    section_key TEXT NOT NULL,
                    title TEXT NOT NULL,
                    body TEXT NOT NULL,
                    deadline_at INTEGER NOT NULL,
                    source_url TEXT NOT NULL,
                    excerpt TEXT NOT NULL,
                    confidence TEXT NOT NULL,
                    observed_at INTEGER NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_reminder_observations_canonical
                ON source_observations(canonical_key);
                CREATE TABLE IF NOT EXISTS events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    canonical_key TEXT NOT NULL UNIQUE,
                    source_kind TEXT NOT NULL,
                    title TEXT NOT NULL,
                    category TEXT NOT NULL,
                    body TEXT NOT NULL,
                    deadline_at INTEGER NOT NULL,
                    scope_group_id INTEGER,
                    status TEXT NOT NULL DEFAULT 'active',
                    manual_locked INTEGER NOT NULL DEFAULT 0,
                    source_url TEXT NOT NULL DEFAULT '',
                    created_at INTEGER NOT NULL,
                    updated_at INTEGER NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_reminder_events_deadline
                ON events(status, deadline_at);
                CREATE TABLE IF NOT EXISTS candidates (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    fingerprint TEXT NOT NULL UNIQUE,
                    canonical_key TEXT NOT NULL,
                    reason TEXT NOT NULL,
                    payload_json TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'pending',
                    created_at INTEGER NOT NULL,
                    resolved_at INTEGER
                );
                CREATE TABLE IF NOT EXISTS category_subscriptions (
                    group_id INTEGER NOT NULL,
                    user_id INTEGER NOT NULL,
                    category TEXT NOT NULL,
                    lead_times_json TEXT NOT NULL,
                    updated_at INTEGER NOT NULL,
                    PRIMARY KEY(group_id, user_id, category)
                );
                CREATE TABLE IF NOT EXISTS event_preferences (
                    group_id INTEGER NOT NULL,
                    user_id INTEGER NOT NULL,
                    event_id INTEGER NOT NULL REFERENCES events(id) ON DELETE CASCADE,
                    mode TEXT NOT NULL,
                    lead_times_json TEXT NOT NULL,
                    updated_at INTEGER NOT NULL,
                    PRIMARY KEY(group_id, user_id, event_id)
                );
                CREATE TABLE IF NOT EXISTS deliveries (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    event_id INTEGER NOT NULL REFERENCES events(id) ON DELETE CASCADE,
                    group_id INTEGER NOT NULL,
                    user_id INTEGER NOT NULL,
                    lead_seconds INTEGER NOT NULL,
                    scheduled_at INTEGER NOT NULL,
                    status TEXT NOT NULL DEFAULT 'pending',
                    attempts INTEGER NOT NULL DEFAULT 0,
                    next_attempt_at INTEGER NOT NULL,
                    sent_at INTEGER,
                    last_error TEXT NOT NULL DEFAULT '',
                    UNIQUE(event_id, group_id, user_id, lead_seconds)
                );
                CREATE INDEX IF NOT EXISTS idx_reminder_deliveries_due
                ON deliveries(status, next_attempt_at, scheduled_at);
                CREATE TABLE IF NOT EXISTS admin_audit (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    actor_id INTEGER NOT NULL,
                    action TEXT NOT NULL,
                    target_id INTEGER,
                    detail TEXT NOT NULL,
                    created_at INTEGER NOT NULL
                );
                """
            )
            connection.execute(
                """
                UPDATE deliveries SET status = 'failed', next_attempt_at = ?
                WHERE status = 'in_progress'
                """,
                (int(time.time()),),
            )
            preferences = connection.execute(
                """
                SELECT p.group_id, p.user_id, p.mode, p.lead_times_json,
                       e.category
                FROM event_preferences p JOIN events e ON e.id = p.event_id
                """
            ).fetchall()
            now = int(time.time())
            for row in preferences:
                if row["mode"] != "subscribe":
                    continue
                existing = connection.execute(
                    """
                    SELECT lead_times_json FROM category_subscriptions
                    WHERE group_id = ? AND user_id = ? AND category = ?
                    """,
                    (row["group_id"], row["user_id"], row["category"]),
                ).fetchone()
                leads = set(self._decode_leads(str(row["lead_times_json"])))
                if existing is not None:
                    leads.update(self._decode_leads(str(existing["lead_times_json"])))
                connection.execute(
                    """
                    INSERT INTO category_subscriptions(
                        group_id, user_id, category, lead_times_json, updated_at
                    ) VALUES (?, ?, ?, ?, ?)
                    ON CONFLICT(group_id, user_id, category) DO UPDATE SET
                        lead_times_json = excluded.lead_times_json,
                        updated_at = excluded.updated_at
                    """,
                    (
                        row["group_id"],
                        row["user_id"],
                        row["category"],
                        self._encode_leads(leads),
                        now,
                    ),
                )
            if preferences:
                connection.execute("DELETE FROM event_preferences")
            return bool(preferences)

        return await self._write(run)

    async def get_meta(self, key: str) -> str | None:
        def run(connection: sqlite3.Connection) -> str | None:
            row = connection.execute(
                "SELECT value FROM meta WHERE key = ?", (key,)
            ).fetchone()
            return None if row is None else str(row["value"])

        return await self._read(run)

    async def set_meta(self, key: str, value: str) -> None:
        def run(connection: sqlite3.Connection) -> None:
            connection.execute(
                """
                INSERT INTO meta(key, value) VALUES (?, ?)
                ON CONFLICT(key) DO UPDATE SET value = excluded.value
                """,
                (key, value),
            )

        await self._write(run)

    @staticmethod
    def _event(row: sqlite3.Row) -> ReminderEvent:
        return ReminderEvent(
            id=int(row["id"]),
            canonical_key=str(row["canonical_key"]),
            source_kind=str(row["source_kind"]),
            title=str(row["title"]),
            category=str(row["category"]),  # type: ignore[arg-type]
            body=str(row["body"]),
            deadline_at=int(row["deadline_at"]),
            scope_group_id=(
                None if row["scope_group_id"] is None else int(row["scope_group_id"])
            ),
            status=str(row["status"]),  # type: ignore[arg-type]
            manual_locked=bool(row["manual_locked"]),
            source_url=str(row["source_url"]),
            updated_at=int(row["updated_at"]),
        )

    async def get_source_revision(self, source: str, page_title: str) -> str | None:
        def run(connection: sqlite3.Connection) -> str | None:
            row = connection.execute(
                "SELECT revision FROM source_revisions WHERE source = ? AND page_title = ?",
                (source, page_title),
            ).fetchone()
            return None if row is None else str(row["revision"])

        return await self._read(run)

    async def set_source_revision(
        self, source: str, page_title: str, revision: str
    ) -> None:
        now = int(time.time())

        def run(connection: sqlite3.Connection) -> None:
            connection.execute(
                """
                INSERT INTO source_revisions(source, page_title, revision, updated_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(source, page_title) DO UPDATE SET
                    revision = excluded.revision,
                    updated_at = excluded.updated_at
                """,
                (source, page_title, revision, now),
            )

        await self._write(run)

    async def upsert_observation(self, observation: SourceObservation) -> None:
        now = int(time.time())

        def run(connection: sqlite3.Connection) -> None:
            connection.execute(
                """
                INSERT INTO source_observations(
                    source_key, canonical_key, source, activity_key, page_title,
                    revision, category, section_key, title, body, deadline_at,
                    source_url, excerpt, confidence, observed_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(source_key) DO UPDATE SET
                    canonical_key = excluded.canonical_key,
                    revision = excluded.revision,
                    title = excluded.title,
                    body = excluded.body,
                    deadline_at = excluded.deadline_at,
                    source_url = excluded.source_url,
                    excerpt = excluded.excerpt,
                    confidence = excluded.confidence,
                    observed_at = excluded.observed_at
                """,
                (
                    observation.source_key,
                    observation.canonical_key,
                    observation.source,
                    observation.activity_key,
                    observation.page_title,
                    observation.revision,
                    observation.category,
                    observation.section_key,
                    observation.title,
                    observation.body,
                    observation.deadline_at,
                    observation.source_url,
                    observation.excerpt,
                    observation.confidence,
                    now,
                ),
            )

        await self._write(run)

    async def prune_page_observations(
        self,
        *,
        source: str,
        page_title: str,
        retained_source_keys: set[str],
    ) -> int:
        if not retained_source_keys:
            return 0
        now = int(time.time())

        def run(connection: sqlite3.Connection) -> int:
            placeholders = ",".join("?" for _ in retained_source_keys)
            params = (source, page_title, *sorted(retained_source_keys))
            rows = connection.execute(
                f"""
                SELECT source_key, canonical_key FROM source_observations
                WHERE source = ? AND page_title = ?
                  AND source_key NOT IN ({placeholders})
                """,
                params,
            ).fetchall()
            if not rows:
                return 0
            connection.executemany(
                "DELETE FROM source_observations WHERE source_key = ?",
                [(str(row["source_key"]),) for row in rows],
            )
            for canonical_key in {str(row["canonical_key"]) for row in rows}:
                remaining = connection.execute(
                    "SELECT 1 FROM source_observations WHERE canonical_key = ? LIMIT 1",
                    (canonical_key,),
                ).fetchone()
                if remaining is not None:
                    continue
                event_rows = connection.execute(
                    """
                    SELECT id FROM events
                    WHERE canonical_key = ? AND manual_locked = 0
                      AND source_kind NOT IN ('manual', 'recurring')
                    """,
                    (canonical_key,),
                ).fetchall()
                event_ids = [int(row["id"]) for row in event_rows]
                if not event_ids:
                    continue
                connection.executemany(
                    "UPDATE events SET status = 'expired', updated_at = ? WHERE id = ?",
                    [(now, event_id) for event_id in event_ids],
                )
                connection.executemany(
                    """
                    UPDATE deliveries SET status = 'cancelled'
                    WHERE event_id = ?
                      AND status IN ('pending', 'failed', 'in_progress')
                    """,
                    [(event_id,) for event_id in event_ids],
                )
            return len(rows)

        return await self._write(run)

    async def list_observations(self, canonical_key: str) -> list[dict[str, Any]]:
        def run(connection: sqlite3.Connection) -> list[dict[str, Any]]:
            rows = connection.execute(
                """
                SELECT * FROM source_observations
                WHERE canonical_key = ?
                ORDER BY observed_at DESC, source_key DESC
                """,
                (canonical_key,),
            ).fetchall()
            return [dict(row) for row in rows]

        return await self._read(run)

    async def get_event_by_canonical(self, canonical_key: str) -> ReminderEvent | None:
        def run(connection: sqlite3.Connection) -> ReminderEvent | None:
            row = connection.execute(
                "SELECT * FROM events WHERE canonical_key = ?", (canonical_key,)
            ).fetchone()
            return None if row is None else self._event(row)

        return await self._read(run)

    async def get_event(self, event_id: int) -> ReminderEvent | None:
        def run(connection: sqlite3.Connection) -> ReminderEvent | None:
            row = connection.execute(
                "SELECT * FROM events WHERE id = ?", (event_id,)
            ).fetchone()
            return None if row is None else self._event(row)

        return await self._read(run)

    async def find_events_near(
        self, category: str, deadline_at: int, tolerance: int = 60
    ) -> list[ReminderEvent]:
        def run(connection: sqlite3.Connection) -> list[ReminderEvent]:
            rows = connection.execute(
                """
                SELECT * FROM events
                WHERE category = ? AND deadline_at BETWEEN ? AND ?
                  AND status != 'expired'
                ORDER BY id
                """,
                (category, deadline_at - tolerance, deadline_at + tolerance),
            ).fetchall()
            return [self._event(row) for row in rows]

        return await self._read(run)

    async def upsert_auto_event(
        self,
        observation: SourceObservation,
        *,
        deadline_at: int,
        source_kind: str,
    ) -> tuple[ReminderEvent, bool, bool]:
        now = int(time.time())

        def run(connection: sqlite3.Connection) -> tuple[ReminderEvent, bool, bool]:
            row = connection.execute(
                "SELECT * FROM events WHERE canonical_key = ?",
                (observation.canonical_key,),
            ).fetchone()
            if row is None:
                cursor = connection.execute(
                    """
                    INSERT INTO events(
                        canonical_key, source_kind, title, category, body,
                        deadline_at, scope_group_id, status, manual_locked,
                        source_url, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, NULL, 'active', 0, ?, ?, ?)
                    """,
                    (
                        observation.canonical_key,
                        source_kind,
                        observation.title,
                        observation.category,
                        observation.body,
                        deadline_at,
                        observation.source_url,
                        now,
                        now,
                    ),
                )
                created = connection.execute(
                    "SELECT * FROM events WHERE id = ?", (cursor.lastrowid,)
                ).fetchone()
                assert created is not None
                return self._event(created), True, True
            event = self._event(row)
            if event.manual_locked:
                return event, False, False
            changed = (
                event.deadline_at != deadline_at
                or event.title != observation.title
                or event.body != observation.body
                or event.source_url != observation.source_url
                or event.source_kind != source_kind
            )
            if changed:
                connection.execute(
                    """
                    UPDATE events
                    SET source_kind = ?, title = ?, body = ?, deadline_at = ?,
                        source_url = ?,
                        status = CASE
                            WHEN events.status = 'paused' THEN 'paused'
                            ELSE 'active'
                        END,
                        updated_at = ?
                    WHERE id = ?
                    """,
                    (
                        source_kind,
                        observation.title,
                        observation.body,
                        deadline_at,
                        observation.source_url,
                        now,
                        event.id,
                    ),
                )
                updated = connection.execute(
                    "SELECT * FROM events WHERE id = ?", (event.id,)
                ).fetchone()
                assert updated is not None
                event = self._event(updated)
            return event, changed, False

        return await self._write(run)

    async def create_manual_event(
        self,
        *,
        canonical_key: str,
        title: str,
        category: str,
        body: str,
        deadline_at: int,
        scope_group_id: int | None,
        source_kind: str = "manual",
        source_url: str = "",
        manual_locked: bool = True,
    ) -> ReminderEvent:
        now = int(time.time())

        def run(connection: sqlite3.Connection) -> ReminderEvent:
            connection.execute(
                """
                INSERT INTO events(
                    canonical_key, source_kind, title, category, body,
                    deadline_at, scope_group_id, status, manual_locked,
                    source_url, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, 'active', ?, ?, ?, ?)
                ON CONFLICT(canonical_key) DO UPDATE SET
                    title = excluded.title,
                    category = excluded.category,
                    body = excluded.body,
                    deadline_at = excluded.deadline_at,
                    scope_group_id = excluded.scope_group_id,
                    status = 'active',
                    manual_locked = excluded.manual_locked,
                    updated_at = excluded.updated_at
                """,
                (
                    canonical_key,
                    source_kind,
                    title,
                    category,
                    body,
                    deadline_at,
                    scope_group_id,
                    int(manual_locked),
                    source_url,
                    now,
                    now,
                ),
            )
            row = connection.execute(
                "SELECT * FROM events WHERE canonical_key = ?", (canonical_key,)
            ).fetchone()
            assert row is not None
            return self._event(row)

        return await self._write(run)

    async def list_events(
        self,
        *,
        group_id: int,
        now: int,
        category: str | None = None,
        limit: int | None = 10,
        offset: int = 0,
    ) -> list[ReminderEvent]:
        def run(connection: sqlite3.Connection) -> list[ReminderEvent]:
            clauses = [
                "status = 'active'",
                "deadline_at > ?",
                "(scope_group_id IS NULL OR scope_group_id = ?)",
            ]
            params: list[Any] = [now, group_id]
            if category is not None:
                clauses.append("category = ?")
                params.append(category)
            params.extend((-1 if limit is None else limit, offset))
            rows = connection.execute(
                f"""
                SELECT * FROM events
                WHERE {' AND '.join(clauses)}
                ORDER BY deadline_at, id
                LIMIT ? OFFSET ?
                """,
                params,
            ).fetchall()
            return [self._event(row) for row in rows]

        return await self._read(run)

    async def list_active_events(
        self, *, now: int, category: str | None = None
    ) -> list[ReminderEvent]:
        def run(connection: sqlite3.Connection) -> list[ReminderEvent]:
            if category is None:
                rows = connection.execute(
                    "SELECT * FROM events WHERE status = 'active' AND deadline_at > ?",
                    (now,),
                ).fetchall()
            else:
                rows = connection.execute(
                    """
                    SELECT * FROM events
                    WHERE status = 'active' AND deadline_at > ? AND category = ?
                    """,
                    (now, category),
                ).fetchall()
            return [self._event(row) for row in rows]

        return await self._read(run)

    async def list_admin_events(self) -> list[ReminderEvent]:
        def run(connection: sqlite3.Connection) -> list[ReminderEvent]:
            rows = connection.execute(
                """
                SELECT * FROM events
                ORDER BY deadline_at, id
                """
            ).fetchall()
            return [self._event(row) for row in rows]

        return await self._read(run)

    async def set_event_status(self, event_id: int, status: str) -> bool:
        now = int(time.time())

        def run(connection: sqlite3.Connection) -> bool:
            cursor = connection.execute(
                "UPDATE events SET status = ?, updated_at = ? WHERE id = ?",
                (status, now, event_id),
            )
            if status != "active":
                connection.execute(
                    """
                    UPDATE deliveries SET status = 'cancelled'
                    WHERE event_id = ? AND status IN ('pending', 'failed', 'in_progress')
                    """,
                    (event_id,),
                )
            return cursor.rowcount > 0

        return await self._write(run)

    async def update_event(self, event_id: int, field: str, value: Any) -> bool:
        columns = {
            "title": "title",
            "body": "body",
            "category": "category",
            "deadline_at": "deadline_at",
            "scope_group_id": "scope_group_id",
        }
        column = columns[field]
        now = int(time.time())

        def run(connection: sqlite3.Connection) -> bool:
            cursor = connection.execute(
                f"""
                UPDATE events
                SET {column} = ?, manual_locked = 1, updated_at = ?
                WHERE id = ?
                """,
                (value, now, event_id),
            )
            return cursor.rowcount > 0

        return await self._write(run)

    async def unlock_event(self, event_id: int) -> bool:
        def run(connection: sqlite3.Connection) -> bool:
            cursor = connection.execute(
                "UPDATE events SET manual_locked = 0 WHERE id = ?", (event_id,)
            )
            return cursor.rowcount > 0

        return await self._write(run)

    async def delete_event(self, event_id: int) -> bool:
        def run(connection: sqlite3.Connection) -> bool:
            cursor = connection.execute("DELETE FROM events WHERE id = ?", (event_id,))
            return cursor.rowcount > 0

        return await self._write(run)

    async def create_candidate(
        self,
        canonical_key: str,
        reason: str,
        payload: dict[str, Any],
    ) -> bool:
        payload_json = json.dumps(payload, ensure_ascii=False, sort_keys=True)
        fingerprint = hashlib.sha256(
            f"{canonical_key}|{reason}|{payload_json}".encode("utf-8")
        ).hexdigest()
        now = int(time.time())

        def run(connection: sqlite3.Connection) -> bool:
            cursor = connection.execute(
                """
                INSERT OR IGNORE INTO candidates(
                    fingerprint, canonical_key, reason, payload_json, created_at
                ) VALUES (?, ?, ?, ?, ?)
                """,
                (fingerprint, canonical_key, reason, payload_json, now),
            )
            return cursor.rowcount > 0

        return await self._write(run)

    async def list_candidates(self, limit: int, offset: int = 0) -> list[dict[str, Any]]:
        def run(connection: sqlite3.Connection) -> list[dict[str, Any]]:
            rows = connection.execute(
                """
                SELECT * FROM candidates WHERE status = 'pending'
                ORDER BY created_at, id LIMIT ? OFFSET ?
                """,
                (limit, offset),
            ).fetchall()
            return [dict(row) for row in rows]

        return await self._read(run)

    async def get_candidate(self, candidate_id: int) -> dict[str, Any] | None:
        def run(connection: sqlite3.Connection) -> dict[str, Any] | None:
            row = connection.execute(
                "SELECT * FROM candidates WHERE id = ?", (candidate_id,)
            ).fetchone()
            return None if row is None else dict(row)

        return await self._read(run)

    async def resolve_candidate(self, candidate_id: int, status: str) -> bool:
        now = int(time.time())

        def run(connection: sqlite3.Connection) -> bool:
            cursor = connection.execute(
                """
                UPDATE candidates SET status = ?, resolved_at = ?
                WHERE id = ? AND status = 'pending'
                """,
                (status, now, candidate_id),
            )
            return cursor.rowcount > 0

        return await self._write(run)

    @staticmethod
    def _encode_leads(leads: Iterable[int]) -> str:
        return json.dumps(sorted(set(int(value) for value in leads)))

    @staticmethod
    def _decode_leads(value: str) -> tuple[int, ...]:
        return tuple(int(item) for item in json.loads(value))

    async def set_category_subscription(
        self, group_id: int, user_id: int, category: str, leads: Iterable[int]
    ) -> None:
        now = int(time.time())
        encoded = self._encode_leads(leads)

        def run(connection: sqlite3.Connection) -> None:
            connection.execute(
                """
                INSERT INTO category_subscriptions(
                    group_id, user_id, category, lead_times_json, updated_at
                ) VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(group_id, user_id, category) DO UPDATE SET
                    lead_times_json = excluded.lead_times_json,
                    updated_at = excluded.updated_at
                """,
                (group_id, user_id, category, encoded, now),
            )

        await self._write(run)

    async def remove_category_subscription(
        self, group_id: int, user_id: int, category: str
    ) -> bool:
        def run(connection: sqlite3.Connection) -> bool:
            cursor = connection.execute(
                """
                DELETE FROM category_subscriptions
                WHERE group_id = ? AND user_id = ? AND category = ?
                """,
                (group_id, user_id, category),
            )
            return cursor.rowcount > 0

        return await self._write(run)

    async def list_user_subscriptions(
        self, group_id: int, user_id: int
    ) -> list[dict[str, Any]]:
        def run(connection: sqlite3.Connection) -> list[dict[str, Any]]:
            return [
                dict(row)
                for row in connection.execute(
                    """
                    SELECT * FROM category_subscriptions
                    WHERE group_id = ? AND user_id = ? ORDER BY category
                    """,
                    (group_id, user_id),
                )
            ]

        return await self._read(run)

    async def list_subscriptions(self) -> list[dict[str, Any]]:
        def run(connection: sqlite3.Connection) -> list[dict[str, Any]]:
            rows = connection.execute(
                """
                SELECT * FROM category_subscriptions
                ORDER BY group_id, user_id, category
                """
            ).fetchall()
            return [
                {
                    "group_id": int(row["group_id"]),
                    "user_id": int(row["user_id"]),
                    "category": str(row["category"]),
                    "lead_times": self._decode_leads(str(row["lead_times_json"])),
                    "updated_at": int(row["updated_at"]),
                }
                for row in rows
            ]

        return await self._read(run)

    async def effective_subscribers(
        self, event: ReminderEvent, group_ids: set[int]
    ) -> dict[int, dict[int, tuple[int, ...]]]:
        allowed = {
            group_id
            for group_id in group_ids
            if event.scope_group_id is None or event.scope_group_id == group_id
        }
        if not allowed:
            return {}

        def run(connection: sqlite3.Connection) -> dict[int, dict[int, tuple[int, ...]]]:
            placeholders = ",".join("?" for _ in allowed)
            subscriptions: dict[int, dict[int, tuple[int, ...]]] = {
                group_id: {} for group_id in allowed
            }
            rows = connection.execute(
                f"""
                SELECT * FROM category_subscriptions
                WHERE category = ? AND group_id IN ({placeholders})
                """,
                (event.category, *sorted(allowed)),
            ).fetchall()
            for row in rows:
                subscriptions[int(row["group_id"])][int(row["user_id"])] = (
                    self._decode_leads(str(row["lead_times_json"]))
                )
            return subscriptions

        return await self._read(run)

    async def cancel_pending_deliveries(
        self,
        *,
        event_id: int | None = None,
        group_id: int | None = None,
        user_id: int | None = None,
    ) -> None:
        clauses = ["status IN ('pending', 'failed', 'in_progress')"]
        params: list[int] = []
        if event_id is not None:
            clauses.append("event_id = ?")
            params.append(event_id)
        if group_id is not None:
            clauses.append("group_id = ?")
            params.append(group_id)
        if user_id is not None:
            clauses.append("user_id = ?")
            params.append(user_id)

        def run(connection: sqlite3.Connection) -> None:
            connection.execute(
                f"UPDATE deliveries SET status = 'cancelled' WHERE {' AND '.join(clauses)}",
                params,
            )

        await self._write(run)

    async def insert_deliveries(
        self,
        event_id: int,
        rows: Iterable[tuple[int, int, int, int]],
    ) -> int:
        values = list(rows)
        if not values:
            return 0

        def run(connection: sqlite3.Connection) -> int:
            before = connection.total_changes
            connection.executemany(
                """
                INSERT INTO deliveries(
                    event_id, group_id, user_id, lead_seconds,
                    scheduled_at, next_attempt_at
                ) VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(event_id, group_id, user_id, lead_seconds) DO UPDATE SET
                    scheduled_at = excluded.scheduled_at,
                    next_attempt_at = excluded.next_attempt_at,
                    status = CASE
                        WHEN deliveries.status = 'sent' THEN 'sent'
                        ELSE 'pending'
                    END,
                    attempts = CASE
                        WHEN deliveries.status = 'sent' THEN deliveries.attempts
                        ELSE 0
                    END,
                    last_error = CASE
                        WHEN deliveries.status = 'sent' THEN deliveries.last_error
                        ELSE ''
                    END
                WHERE NOT (
                    deliveries.status = 'skipped'
                    AND deliveries.last_error = 'catchup_superseded'
                )
                """,
                [
                    (event_id, group_id, user_id, lead, scheduled, scheduled)
                    for group_id, user_id, lead, scheduled in values
                ],
            )
            return connection.total_changes - before

        return await self._write(run)

    async def claim_due_deliveries(
        self, *, now: int, grace_seconds: int
    ) -> list[DeliveryBatch]:
        def run(connection: sqlite3.Connection) -> list[DeliveryBatch]:
            connection.execute("BEGIN IMMEDIATE")
            connection.execute(
                """
                UPDATE deliveries SET status = 'skipped', last_error = 'catchup_expired'
                WHERE status IN ('pending', 'failed') AND scheduled_at < ?
                """,
                (now - grace_seconds,),
            )
            rows = connection.execute(
                """
                SELECT e.*, d.*,
                       d.id AS delivery_id,
                       d.event_id AS delivery_event_id,
                       d.group_id AS delivery_group_id,
                       d.user_id AS delivery_user_id,
                       d.lead_seconds AS delivery_lead_seconds,
                       d.scheduled_at AS delivery_scheduled_at,
                       d.attempts AS delivery_attempts
                FROM deliveries d JOIN events e ON e.id = d.event_id
                WHERE d.status IN ('pending', 'failed')
                  AND d.next_attempt_at <= ? AND d.scheduled_at <= ?
                  AND e.status = 'active' AND e.deadline_at > ?
                ORDER BY d.event_id, d.group_id, d.user_id, d.scheduled_at DESC,
                         d.lead_seconds ASC
                """,
                (now, now, now),
            ).fetchall()
            selected: dict[tuple[int, int, int], sqlite3.Row] = {}
            superseded: list[int] = []
            for row in rows:
                key = (
                    int(row["delivery_event_id"]),
                    int(row["delivery_group_id"]),
                    int(row["delivery_user_id"]),
                )
                if key in selected:
                    superseded.append(int(row["delivery_id"]))
                else:
                    selected[key] = row
            if superseded:
                connection.executemany(
                    """
                    UPDATE deliveries SET status = 'skipped',
                        last_error = 'catchup_superseded' WHERE id = ?
                    """,
                    [(value,) for value in superseded],
                )
            selected_ids = [int(row["delivery_id"]) for row in selected.values()]
            if selected_ids:
                connection.executemany(
                    "UPDATE deliveries SET status = 'in_progress' WHERE id = ?",
                    [(value,) for value in selected_ids],
                )

            grouped: dict[tuple[int, int, int], list[Delivery]] = {}
            events: dict[int, ReminderEvent] = {}
            for row in selected.values():
                event_id = int(row["delivery_event_id"])
                events[event_id] = self._event(row)
                delivery = Delivery(
                    id=int(row["delivery_id"]),
                    event_id=event_id,
                    group_id=int(row["delivery_group_id"]),
                    user_id=int(row["delivery_user_id"]),
                    lead_seconds=int(row["delivery_lead_seconds"]),
                    scheduled_at=int(row["delivery_scheduled_at"]),
                    attempts=int(row["delivery_attempts"]),
                    deadline_at=int(row["deadline_at"]),
                )
                grouped.setdefault(
                    (event_id, delivery.group_id, delivery.lead_seconds), []
                ).append(delivery)
            return [
                DeliveryBatch(events[event_id], group_id, lead, tuple(deliveries))
                for (event_id, group_id, lead), deliveries in grouped.items()
            ]

        return await self._write(run)

    async def release_deliveries(self, delivery_ids: Iterable[int]) -> None:
        ids = list(delivery_ids)
        if not ids:
            return

        def run(connection: sqlite3.Connection) -> None:
            connection.executemany(
                """
                UPDATE deliveries SET status = 'pending', last_error = 'dispatch_interrupted'
                WHERE id = ? AND status = 'in_progress'
                """,
                [(value,) for value in ids],
            )

        await self._write(run)

    async def mark_deliveries_sent(self, delivery_ids: Iterable[int], sent_at: int) -> None:
        ids = list(delivery_ids)
        if not ids:
            return

        def run(connection: sqlite3.Connection) -> None:
            connection.executemany(
                """
                UPDATE deliveries SET status = 'sent', sent_at = ?, last_error = ''
                WHERE id = ?
                """,
                [(sent_at, value) for value in ids],
            )

        await self._write(run)

    async def mark_deliveries_skipped(
        self, delivery_ids: Iterable[int], reason: str
    ) -> None:
        ids = list(delivery_ids)
        if not ids:
            return

        def run(connection: sqlite3.Connection) -> None:
            connection.executemany(
                "UPDATE deliveries SET status = 'skipped', last_error = ? WHERE id = ?",
                [(reason, value) for value in ids],
            )

        await self._write(run)

    async def mark_deliveries_failed(
        self,
        deliveries: Iterable[Delivery],
        *,
        now: int,
        error: str,
    ) -> int:
        retry_delays = (60, 300, 900, 1_800)
        final_count = 0

        def run(connection: sqlite3.Connection) -> None:
            nonlocal final_count
            for delivery in deliveries:
                attempts = delivery.attempts + 1
                if attempts > len(retry_delays):
                    status = "failed_final"
                    next_at = now
                    final_count += 1
                else:
                    next_at = now + retry_delays[attempts - 1]
                    if next_at >= delivery.deadline_at:
                        status = "failed_final"
                        final_count += 1
                    else:
                        status = "failed"
                connection.execute(
                    """
                    UPDATE deliveries
                    SET status = ?, attempts = ?, next_attempt_at = ?, last_error = ?
                    WHERE id = ?
                    """,
                    (status, attempts, next_at, error[:300], delivery.id),
                )

        await self._write(run)
        return final_count

    async def record_admin_audit(
        self, actor_id: int, action: str, target_id: int | None, detail: str
    ) -> None:
        def run(connection: sqlite3.Connection) -> None:
            connection.execute(
                """
                INSERT INTO admin_audit(actor_id, action, target_id, detail, created_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                (actor_id, action, target_id, detail[:500], int(time.time())),
            )

        await self._write(run)

    async def expire_events(self, now: int) -> int:
        def run(connection: sqlite3.Connection) -> int:
            cursor = connection.execute(
                """
                UPDATE events SET status = 'expired', updated_at = ?
                WHERE status = 'active' AND deadline_at <= ?
                """,
                (now, now),
            )
            return cursor.rowcount

        return await self._write(run)
