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

from plugins.bot_core.config import Config


T = TypeVar("T")
MIGRATION_V3 = "0003_flat_commands"
MIGRATION_V4 = "0004_join_verification"
MIGRATION_V5 = "0005_management_groups"
MIGRATION_V6 = "0006_website_notifications"
MIGRATION_V7 = "0007_question_answers"
MIGRATION_V8 = "0008_primary_management_group"
MIGRATION_V9 = "0009_title_requests"
MIGRATION_V10 = "0010_response_blocked_users"
MIGRATION_V11 = "0011_group_welcome_overrides"
MIGRATION_V12 = "0012_runtime_settings"
MIGRATION_V13 = "0013_qa_answer_content"
MIGRATION_V14 = "0014_plugin_group_settings"
MIGRATION_V15 = "0015_group_chat_settings"
MIGRATION_V16 = "0016_request_manager"
MIGRATION_V17 = "0017_risk_moderation_settings"
MIGRATION_V18 = "0018_qa_access_modes"
MIGRATION_V19 = "0019_website_schedule_deliveries"
MIGRATION_V20 = "0020_message_recalls"
MIGRATION_V21 = "0021_member_cleanup_records"
MIGRATION_V22 = "0022_website_notification_markdown"
MIGRATION_V23 = "0023_web_group_permissions"
MIGRATION_V24 = "0024_join_review"
MIGRATION_V25 = "0025_website_rewards"
MIGRATION_V26 = "0026_website_verifications"
MIGRATION_V27 = "0027_super_admin_management_groups"
MIGRATION_V28 = "0028_group_scoped_web_access"
DEFAULT_MANAGEMENT_GROUP_ID = 1
DEFAULT_MANAGEMENT_GROUP_NAME = "默认"


class Database:
    """Shared SQLite persistence for Bot configuration and business data."""

    def __init__(self, path: Path):
        self.path = path if path.is_absolute() else Path.cwd() / path
        self._write_lock = asyncio.Lock()
        # The runtime binds the bounded writer; standalone database calls commit directly.
        self.archive_enqueue: Callable[[dict[str, Any]], None] | None = None

    def _connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(self.path, timeout=30)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA busy_timeout=30000")
        connection.execute("PRAGMA foreign_keys=ON")
        connection.execute("PRAGMA synchronous=NORMAL")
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
            connection.execute("PRAGMA journal_mode=WAL")
            connection.execute("BEGIN IMMEDIATE")
            try:
                existing_database = self._table_exists(
                    connection, "schema_migrations"
                )
                connection.execute(
                    """
                    CREATE TABLE IF NOT EXISTS schema_migrations (
                        version TEXT PRIMARY KEY,
                        applied_at INTEGER NOT NULL
                    )
                    """
                )
                self._create_preserved_tables(connection)
                self._upgrade_preserved_columns(connection)
                connection.execute(
                    """
                    CREATE UNIQUE INDEX IF NOT EXISTS idx_audit_operation
                    ON audit_logs(operation_id)
                    WHERE operation_id IS NOT NULL
                    """
                )
                applied = connection.execute(
                    "SELECT 1 FROM schema_migrations WHERE version = ?",
                    (MIGRATION_V3,),
                ).fetchone()
                if applied is None:
                    self._run_destructive_v3_migration(connection)
                    connection.execute(
                        "INSERT INTO schema_migrations(version, applied_at) VALUES (?, ?)",
                        (MIGRATION_V3, int(time.time())),
                    )
                self._create_v3_tables(connection)
                self._upgrade_v3_columns(connection)
                self._create_management_group_tables(connection)
                connection.execute(
                    "INSERT OR IGNORE INTO schema_migrations(version, applied_at) VALUES (?, ?)",
                    (MIGRATION_V27, int(time.time())),
                )
                self._upgrade_management_group_columns(connection)
                self._migrate_default_management_group_data(connection)
                self._create_verification_tables(connection)
                self._upgrade_verification_columns(connection)
                self._create_website_notification_tables(connection)
                self._create_qa_tables(connection)
                self._upgrade_qa_columns(connection)
                self._create_runtime_settings_table(connection)
                self._create_plugin_group_settings_table(connection)
                self._create_group_chat_settings_table(connection)
                self._create_request_manager_tables(connection)
                connection.execute(
                    "INSERT OR IGNORE INTO schema_migrations(version, applied_at) VALUES (?, ?)",
                    (MIGRATION_V4, int(time.time())),
                )
                connection.execute(
                    "INSERT OR IGNORE INTO schema_migrations(version, applied_at) VALUES (?, ?)",
                    (MIGRATION_V5, int(time.time())),
                )
                connection.execute(
                    "INSERT OR IGNORE INTO schema_migrations(version, applied_at) VALUES (?, ?)",
                    (MIGRATION_V6, int(time.time())),
                )
                connection.execute(
                    "INSERT OR IGNORE INTO schema_migrations(version, applied_at) VALUES (?, ?)",
                    (MIGRATION_V7, int(time.time())),
                )
                connection.execute(
                    "INSERT OR IGNORE INTO schema_migrations(version, applied_at) VALUES (?, ?)",
                    (MIGRATION_V8, int(time.time())),
                )
                connection.execute(
                    "INSERT OR IGNORE INTO schema_migrations(version, applied_at) VALUES (?, ?)",
                    (MIGRATION_V9, int(time.time())),
                )
                connection.execute(
                    "INSERT OR IGNORE INTO schema_migrations(version, applied_at) VALUES (?, ?)",
                    (MIGRATION_V10, int(time.time())),
                )
                connection.execute(
                    "INSERT OR IGNORE INTO schema_migrations(version, applied_at) VALUES (?, ?)",
                    (MIGRATION_V11, int(time.time())),
                )
                connection.execute(
                    "INSERT OR IGNORE INTO schema_migrations(version, applied_at) VALUES (?, ?)",
                    (MIGRATION_V12, int(time.time())),
                )
                connection.execute(
                    "INSERT OR IGNORE INTO schema_migrations(version, applied_at) VALUES (?, ?)",
                    (MIGRATION_V13, int(time.time())),
                )
                connection.execute(
                    "INSERT OR IGNORE INTO schema_migrations(version, applied_at) VALUES (?, ?)",
                    (MIGRATION_V14, int(time.time())),
                )
                applied = connection.execute(
                    "SELECT 1 FROM schema_migrations WHERE version = ?",
                    (MIGRATION_V15,),
                ).fetchone()
                if applied is None:
                    if existing_database:
                        self._import_environment_managed_groups(connection)
                    connection.execute(
                        "DELETE FROM runtime_settings "
                        "WHERE module = 'manager' AND key = 'managed_group_ids'"
                    )
                    connection.execute(
                        "INSERT INTO schema_migrations(version, applied_at) VALUES (?, ?)",
                        (MIGRATION_V15, int(time.time())),
                    )
                connection.execute(
                    "INSERT OR IGNORE INTO schema_migrations(version, applied_at) VALUES (?, ?)",
                    (MIGRATION_V16, int(time.time())),
                )
                connection.execute(
                    "INSERT OR IGNORE INTO schema_migrations(version, applied_at) VALUES (?, ?)",
                    (MIGRATION_V17, int(time.time())),
                )
                applied = connection.execute(
                    "SELECT 1 FROM schema_migrations WHERE version = ?",
                    (MIGRATION_V18,),
                ).fetchone()
                if applied is None:
                    self._migrate_qa_group_settings_access_modes(connection)
                    connection.execute(
                        "INSERT INTO schema_migrations(version, applied_at) VALUES (?, ?)",
                        (MIGRATION_V18, int(time.time())),
                    )
                connection.execute("""
                    CREATE TABLE IF NOT EXISTS website_schedule_deliveries (
                        id TEXT PRIMARY KEY,
                        payload TEXT NOT NULL,
                        created_at INTEGER NOT NULL,
                        status TEXT NOT NULL DEFAULT 'pending',
                        text_sent INTEGER NOT NULL DEFAULT 0,
                        file_sent INTEGER NOT NULL DEFAULT 0,
                        export_note TEXT,
                        attempts INTEGER NOT NULL DEFAULT 0,
                        next_attempt_at INTEGER NOT NULL DEFAULT 0
                    )
                """)
                connection.execute(
                    "CREATE INDEX IF NOT EXISTS idx_website_schedule_due "
                    "ON website_schedule_deliveries(status, next_attempt_at)"
                )
                connection.execute(
                    "INSERT OR IGNORE INTO schema_migrations(version, applied_at) VALUES (?, ?)",
                    (MIGRATION_V19, int(time.time())),
                )
                if connection.execute(
                    "SELECT 1 FROM schema_migrations WHERE version = ?", (MIGRATION_V20,)
                ).fetchone() is None:
                    connection.execute(
                        """
                        INSERT OR IGNORE INTO message_recalls(group_id, message_seq, recalled_at, operator_id)
                        SELECT group_id, message_seq, COALESCE(recalled_at, received_at),
                               COALESCE(recall_operator_id, bot_id)
                        FROM messages WHERE recalled = 1
                        """
                    )
                    connection.execute(
                        "INSERT INTO schema_migrations(version, applied_at) VALUES (?, ?)",
                        (MIGRATION_V20, int(time.time())),
                    )
                connection.execute(
                    """
                    CREATE TABLE IF NOT EXISTS member_cleanup_records (
                        group_id INTEGER NOT NULL,
                        user_id INTEGER NOT NULL,
                        reason TEXT NOT NULL,
                        removed_at INTEGER NOT NULL,
                        PRIMARY KEY(group_id, user_id)
                    )
                    """
                )
                connection.execute(
                    "INSERT OR IGNORE INTO schema_migrations(version, applied_at) VALUES (?, ?)",
                    (MIGRATION_V21, int(time.time())),
                )
                if "markdown" not in self._columns(connection, "website_notification_events"):
                    connection.execute("ALTER TABLE website_notification_events ADD COLUMN markdown TEXT")
                connection.execute(
                    "INSERT OR IGNORE INTO schema_migrations(version, applied_at) VALUES (?, ?)",
                    (MIGRATION_V22, int(time.time())),
                )
                connection.execute("DROP TABLE IF EXISTS web_group_permissions")
                connection.execute(
                    "INSERT OR IGNORE INTO schema_migrations(version, applied_at) VALUES (?, ?)",
                    (MIGRATION_V28, int(time.time())),
                )
                connection.execute(
                    "INSERT OR IGNORE INTO schema_migrations(version, applied_at) VALUES (?, ?)",
                    (MIGRATION_V23, int(time.time())),
                )
                connection.execute(
                    """
                    CREATE TABLE IF NOT EXISTS join_review_settings (
                        group_id INTEGER PRIMARY KEY,
                        enabled INTEGER NOT NULL DEFAULT 0 CHECK(enabled IN (0, 1)),
                        answer_pattern TEXT NOT NULL DEFAULT '',
                        failure_action TEXT NOT NULL DEFAULT 'ignore'
                            CHECK(failure_action IN ('ignore', 'notify', 'reject', 'blacklist')),
                        notify_user_id INTEGER,
                        updated_by INTEGER NOT NULL,
                        updated_at INTEGER NOT NULL
                    )
                    """
                )
                connection.execute(
                    "INSERT OR IGNORE INTO schema_migrations(version, applied_at) VALUES (?, ?)",
                    (MIGRATION_V24, int(time.time())),
                )
                connection.execute("""
                    CREATE TABLE IF NOT EXISTS website_reward_campaigns (
                        group_id INTEGER NOT NULL,
                        campaign_id TEXT NOT NULL,
                        payload TEXT NOT NULL,
                        enabled INTEGER NOT NULL DEFAULT 1 CHECK(enabled IN (0, 1)),
                        created_at INTEGER NOT NULL,
                        PRIMARY KEY(group_id, campaign_id)
                    )
                """)
                connection.execute("""
                    CREATE TABLE IF NOT EXISTS website_reward_deliveries (
                        id TEXT PRIMARY KEY,
                        group_id INTEGER NOT NULL,
                        user_id INTEGER NOT NULL,
                        payload TEXT NOT NULL,
                        status TEXT NOT NULL DEFAULT 'pending'
                            CHECK(status IN ('pending', 'sent', 'failed')),
                        created_at INTEGER NOT NULL,
                        next_attempt_at INTEGER NOT NULL DEFAULT 0,
                        attempts INTEGER NOT NULL DEFAULT 0,
                        error_code TEXT,
                        website_user_id TEXT
                    )
                """)
                connection.execute(
                    "CREATE INDEX IF NOT EXISTS idx_website_rewards_due "
                    "ON website_reward_deliveries(status, next_attempt_at)"
                )
                connection.execute(
                    "INSERT OR IGNORE INTO schema_migrations(version, applied_at) VALUES (?, ?)",
                    (MIGRATION_V25, int(time.time())),
                )
                connection.execute("""
                    CREATE TABLE IF NOT EXISTS website_verification_messages (
                        code TEXT NOT NULL,
                        group_id INTEGER NOT NULL,
                        user_id INTEGER NOT NULL,
                        created_at INTEGER NOT NULL,
                        next_attempt_at INTEGER NOT NULL DEFAULT 0,
                        PRIMARY KEY(code, group_id, user_id)
                    )
                """)
                connection.execute(
                    "INSERT OR IGNORE INTO schema_migrations(version, applied_at) VALUES (?, ?)",
                    (MIGRATION_V26, int(time.time())),
                )
                connection.commit()
            except Exception:
                connection.rollback()
                raise

        await self._write(initialize_schema)

    @staticmethod
    def _table_exists(connection: sqlite3.Connection, name: str) -> bool:
        return connection.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?",
            (name,),
        ).fetchone() is not None

    async def ingest_schedule_notifications(self, notifications: list[dict[str, Any]]) -> None:
        await self._write(lambda connection: connection.executemany(
            "INSERT OR IGNORE INTO website_schedule_deliveries(id, payload, created_at) "
            "VALUES (?, ?, ?)",
            [(item["id"], json.dumps(item, ensure_ascii=False), item["created_at"])
             for item in notifications],
        ))

    async def prune_schedule_notifications(self, *, now: int) -> None:
        await self._write(lambda connection: connection.execute(
            "DELETE FROM website_schedule_deliveries WHERE created_at <= ?", (now - 7 * 86400,),
        ))

    async def ready_schedule_notifications(self, *, now: int) -> list[dict[str, Any]]:
        return await self._read(lambda connection: [dict(row) for row in connection.execute(
            "SELECT * FROM website_schedule_deliveries "
            "WHERE status = 'pending' AND next_attempt_at <= ? "
            "AND created_at > ? ORDER BY created_at, id LIMIT 50", (now, now - 7 * 86400),
        )])

    async def update_schedule_delivery(self, notification_id: str, **changes: Any) -> None:
        allowed = {"status", "text_sent", "file_sent", "export_note", "attempts", "next_attempt_at"}
        if not changes or not changes.keys() <= allowed:
            raise ValueError("Invalid schedule delivery update")
        assignments = ", ".join(f"{key} = ?" for key in changes)
        await self._write(lambda connection: connection.execute(
            f"UPDATE website_schedule_deliveries SET {assignments} WHERE id = ? AND status = 'pending'",
            (*changes.values(), notification_id),
        ))

    @staticmethod
    def _columns(connection: sqlite3.Connection, table: str) -> set[str]:
        return {
            str(row["name"])
            for row in connection.execute(f"PRAGMA table_info({table})")
        }

    @staticmethod
    def _create_preserved_tables(connection: sqlite3.Connection) -> None:
        statements = (
            """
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
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS message_recalls (
                group_id INTEGER NOT NULL,
                message_seq INTEGER NOT NULL,
                recalled_at INTEGER NOT NULL,
                operator_id INTEGER NOT NULL,
                PRIMARY KEY(group_id, message_seq)
            )
            """,
            "CREATE INDEX IF NOT EXISTS idx_message_recalls_time ON message_recalls(recalled_at)",
            "CREATE INDEX IF NOT EXISTS idx_messages_group_time ON messages(group_id, event_time)",
            "CREATE INDEX IF NOT EXISTS idx_messages_group_sender_time ON messages(group_id, sender_id, event_time)",
            "CREATE INDEX IF NOT EXISTS idx_messages_member_seq ON messages(group_id, sender_id, message_seq) WHERE recalled = 0",
            "CREATE INDEX IF NOT EXISTS idx_messages_event_time ON messages(event_time)",
            """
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
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS audit_logs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                operation_id TEXT,
                actor_id INTEGER NOT NULL,
                actor_role TEXT,
                action TEXT NOT NULL,
                target_group_id INTEGER,
                target_user_id INTEGER,
                outcome TEXT NOT NULL DEFAULT 'success',
                created_at INTEGER NOT NULL,
                detail TEXT NOT NULL DEFAULT ''
            )
            """,
            "CREATE INDEX IF NOT EXISTS idx_audit_created ON audit_logs(created_at DESC)",
            """
            CREATE TABLE IF NOT EXISTS group_snapshots (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                group_id INTEGER NOT NULL,
                group_name TEXT NOT NULL,
                member_count INTEGER NOT NULL,
                max_member_count INTEGER NOT NULL,
                snapshot_at INTEGER NOT NULL
            )
            """,
            "CREATE INDEX IF NOT EXISTS idx_group_snapshots_group_time ON group_snapshots(group_id, snapshot_at DESC)",
            """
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
            )
            """,
            "CREATE INDEX IF NOT EXISTS idx_member_snapshots_group_time ON member_snapshots(group_id, snapshot_at DESC)",
            """
            CREATE TABLE IF NOT EXISTS group_settings (
                group_id INTEGER PRIMARY KEY,
                capacity_alert_threshold INTEGER,
                is_website_entry INTEGER NOT NULL DEFAULT 0,
                last_capacity_alert_at INTEGER,
                auto_cleanup_enabled INTEGER NOT NULL DEFAULT 0,
                cleanup_inactive_days INTEGER,
                cleanup_max_level INTEGER,
                last_auto_cleanup_at INTEGER,
                title_request_enabled INTEGER NOT NULL DEFAULT 0,
                title_request_min_level INTEGER,
                title_request_min_join_days INTEGER,
                title_request_min_streak_days INTEGER,
                welcome_text TEXT,
                welcome_enabled INTEGER,
                risk_strength TEXT NOT NULL DEFAULT 'loose',
                risk_mute_minutes INTEGER NOT NULL DEFAULT 10,
                risk_action_min_score INTEGER NOT NULL DEFAULT 7,
                risk_punish_forbidden_words INTEGER NOT NULL DEFAULT 1,
                risk_kick_reject_add_request INTEGER NOT NULL DEFAULT 0,
                updated_at INTEGER NOT NULL
            )
            """,
        )
        for statement in statements:
            connection.execute(statement)

    @staticmethod
    def _create_runtime_settings_table(connection: sqlite3.Connection) -> None:
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS runtime_settings (
                module TEXT NOT NULL,
                key TEXT NOT NULL,
                value TEXT NOT NULL,
                updated_by INTEGER NOT NULL,
                updated_at INTEGER NOT NULL,
                PRIMARY KEY(module, key)
            )
            """
        )

    @staticmethod
    def _create_plugin_group_settings_table(connection: sqlite3.Connection) -> None:
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS plugin_group_settings (
                plugin TEXT NOT NULL,
                group_id INTEGER NOT NULL,
                enabled INTEGER NOT NULL,
                updated_by INTEGER NOT NULL,
                updated_at INTEGER NOT NULL,
                PRIMARY KEY(plugin, group_id)
            )
            """
        )

    @staticmethod
    def _create_group_chat_settings_table(connection: sqlite3.Connection) -> None:
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS group_chat_settings (
                group_id INTEGER PRIMARY KEY,
                enabled INTEGER NOT NULL,
                updated_by INTEGER NOT NULL,
                updated_at INTEGER NOT NULL
            )
            """
        )

    @staticmethod
    def _create_request_manager_tables(connection: sqlite3.Connection) -> None:
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS request_manager_settings (
                kind TEXT PRIMARY KEY CHECK(kind IN ('friend', 'invitation')),
                action TEXT NOT NULL
                    CHECK(action IN ('ignore', 'accept', 'review', 'reject')),
                notify INTEGER NOT NULL CHECK(notify IN (0, 1)),
                updated_by INTEGER NOT NULL,
                updated_at INTEGER NOT NULL
            )
            """
        )
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS request_manager_pending (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                request_key TEXT NOT NULL UNIQUE,
                kind TEXT NOT NULL CHECK(kind IN ('friend', 'invitation')),
                request_type TEXT NOT NULL,
                group_id INTEGER,
                initiator_id INTEGER NOT NULL,
                initiator_uid TEXT,
                request_seq INTEGER,
                comment TEXT NOT NULL DEFAULT '',
                created_at INTEGER NOT NULL,
                status TEXT NOT NULL DEFAULT 'pending'
                    CHECK(status IN ('pending', 'accepted', 'rejected')),
                processed_at INTEGER
            )
            """
        )
        connection.execute(
            """
            CREATE INDEX IF NOT EXISTS idx_request_manager_pending_status
            ON request_manager_pending(status, created_at DESC)
            """
        )
        now = int(time.time())
        connection.executemany(
            """
            INSERT OR IGNORE INTO request_manager_settings(
                kind, action, notify, updated_by, updated_at
            ) VALUES (?, 'ignore', 1, ?, ?)
            """,
            (
                ("friend", int(plugin_config.owner_user_id), now),
                ("invitation", int(plugin_config.owner_user_id), now),
            ),
        )

    @staticmethod
    def _import_environment_managed_groups(
        connection: sqlite3.Connection,
    ) -> None:
        now = int(time.time())
        management_group_id = int(plugin_config.management_group_id)
        connection.executemany(
            """
            INSERT OR IGNORE INTO group_chat_settings(
                group_id, enabled, updated_by, updated_at
            ) VALUES (?, 1, ?, ?)
            """,
            (
                (int(group_id), int(plugin_config.owner_user_id), now)
                for group_id in sorted(plugin_config.managed_group_ids)
                if int(group_id) > 0 and int(group_id) != management_group_id
            ),
        )

    async def get_request_manager_settings(self) -> dict[str, dict[str, Any]]:
        def select(connection: sqlite3.Connection) -> dict[str, dict[str, Any]]:
            rows = connection.execute(
                """
                SELECT kind, action, notify, updated_by, updated_at
                FROM request_manager_settings
                ORDER BY kind
                """
            ).fetchall()
            return {str(row["kind"]): dict(row) for row in rows}

        return await self._read(select)

    async def set_request_manager_action(
        self,
        *,
        kind: str,
        action: str,
        updated_by: int,
    ) -> None:
        now = int(time.time())
        await self._write(
            lambda connection: connection.execute(
                """
                INSERT INTO request_manager_settings(
                    kind, action, notify, updated_by, updated_at
                ) VALUES (?, ?, 1, ?, ?)
                ON CONFLICT(kind) DO UPDATE SET
                    action = excluded.action,
                    updated_by = excluded.updated_by,
                    updated_at = excluded.updated_at
                """,
                (kind, action, updated_by, now),
            )
        )

    async def set_request_manager_notify(
        self,
        *,
        kind: str,
        enabled: bool,
        updated_by: int,
    ) -> None:
        now = int(time.time())
        await self._write(
            lambda connection: connection.execute(
                """
                INSERT INTO request_manager_settings(
                    kind, action, notify, updated_by, updated_at
                ) VALUES (?, 'ignore', ?, ?, ?)
                ON CONFLICT(kind) DO UPDATE SET
                    notify = excluded.notify,
                    updated_by = excluded.updated_by,
                    updated_at = excluded.updated_at
                """,
                (kind, int(enabled), updated_by, now),
            )
        )

    async def enqueue_request_review(
        self,
        *,
        request_key: str,
        kind: str,
        request_type: str,
        group_id: int | None,
        initiator_id: int,
        initiator_uid: str | None,
        request_seq: int | None,
        comment: str,
        created_at: int,
    ) -> tuple[dict[str, Any], bool]:
        def insert(connection: sqlite3.Connection) -> tuple[dict[str, Any], bool]:
            cursor = connection.execute(
                """
                INSERT OR IGNORE INTO request_manager_pending(
                    request_key, kind, request_type, group_id,
                    initiator_id, initiator_uid, request_seq,
                    comment, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    request_key,
                    kind,
                    request_type,
                    group_id,
                    initiator_id,
                    initiator_uid,
                    request_seq,
                    comment,
                    created_at,
                ),
            )
            row = connection.execute(
                "SELECT * FROM request_manager_pending WHERE request_key = ?",
                (request_key,),
            ).fetchone()
            assert row is not None
            return dict(row), cursor.rowcount == 1

        return await self._write(insert)

    async def list_pending_request_reviews(
        self,
        *,
        limit: int = 20,
    ) -> list[dict[str, Any]]:
        def select(connection: sqlite3.Connection) -> list[dict[str, Any]]:
            return [
                dict(row)
                for row in connection.execute(
                    """
                    SELECT * FROM request_manager_pending
                    WHERE status = 'pending'
                    ORDER BY created_at DESC, id DESC
                    LIMIT ?
                    """,
                    (limit,),
                ).fetchall()
            ]

        return await self._read(select)

    async def get_request_review(self, request_id: int) -> dict[str, Any] | None:
        def select(connection: sqlite3.Connection) -> dict[str, Any] | None:
            row = connection.execute(
                "SELECT * FROM request_manager_pending WHERE id = ?",
                (request_id,),
            ).fetchone()
            return None if row is None else dict(row)

        return await self._read(select)

    async def mark_request_review_processed(
        self,
        *,
        request_id: int,
        status: str,
    ) -> bool:
        def update(connection: sqlite3.Connection) -> bool:
            cursor = connection.execute(
                """
                UPDATE request_manager_pending
                SET status = ?, processed_at = ?
                WHERE id = ? AND status = 'pending'
                """,
                (status, int(time.time()), request_id),
            )
            return cursor.rowcount == 1

        return await self._write(update)

    async def list_runtime_settings(
        self,
        module: str | None = None,
    ) -> list[dict[str, Any]]:
        def select(connection: sqlite3.Connection) -> list[dict[str, Any]]:
            if module is None:
                rows = connection.execute(
                    "SELECT * FROM runtime_settings ORDER BY module, key"
                ).fetchall()
            else:
                rows = connection.execute(
                    "SELECT * FROM runtime_settings WHERE module = ? ORDER BY key",
                    (module,),
                ).fetchall()
            return [dict(row) for row in rows]

        return await self._read(select)

    async def set_runtime_setting(
        self,
        *,
        module: str,
        key: str,
        value: str,
        actor_id: int,
    ) -> None:
        now = int(time.time())

        def upsert(connection: sqlite3.Connection) -> None:
            connection.execute(
                """
                INSERT INTO runtime_settings(module, key, value, updated_by, updated_at)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(module, key) DO UPDATE SET
                    value = excluded.value,
                    updated_by = excluded.updated_by,
                    updated_at = excluded.updated_at
                """,
                (module, key, value, actor_id, now),
            )

        await self._write(upsert)

    async def delete_runtime_setting(self, *, module: str, key: str) -> bool:
        def delete(connection: sqlite3.Connection) -> bool:
            cursor = connection.execute(
                "DELETE FROM runtime_settings WHERE module = ? AND key = ?",
                (module, key),
            )
            return cursor.rowcount > 0

        return await self._write(delete)

    async def ensure_plugin_group_settings(
        self,
        *,
        group_ids: set[int],
        defaults: dict[str, bool],
        actor_id: int,
    ) -> None:
        now = int(time.time())

        def ensure(connection: sqlite3.Connection) -> None:
            connection.executemany(
                """
                INSERT OR IGNORE INTO plugin_group_settings(
                    plugin, group_id, enabled, updated_by, updated_at
                ) VALUES (?, ?, ?, ?, ?)
                """,
                (
                    (plugin, group_id, int(enabled), actor_id, now)
                    for plugin, enabled in defaults.items()
                    for group_id in sorted(group_ids)
                ),
            )

        await self._write(ensure)

    async def list_plugin_group_settings(self) -> list[dict[str, Any]]:
        return await self._read(
            lambda connection: [
                dict(row)
                for row in connection.execute(
                    """
                    SELECT plugin, group_id, enabled, updated_by, updated_at
                    FROM plugin_group_settings
                    ORDER BY group_id, plugin
                    """
                )
            ]
        )

    async def set_plugin_group_enabled(
        self,
        *,
        plugin: str,
        group_id: int,
        enabled: bool,
        actor_id: int,
    ) -> None:
        await self.set_plugin_groups_enabled(
            plugin=plugin, group_ids=[group_id], enabled=enabled, actor_id=actor_id,
        )

    async def set_plugin_groups_enabled(
        self, *, plugin: str, group_ids: Sequence[int], enabled: bool, actor_id: int,
    ) -> None:
        now = int(time.time())
        await self._write(
            lambda connection: connection.executemany(
                """
                INSERT INTO plugin_group_settings(
                    plugin, group_id, enabled, updated_by, updated_at
                ) VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(plugin, group_id) DO UPDATE SET
                    enabled = excluded.enabled,
                    updated_by = excluded.updated_by,
                    updated_at = excluded.updated_at
                """,
                ((plugin, group_id, int(enabled), actor_id, now) for group_id in group_ids),
            )
        )

    async def disable_plugin_groups(self, *, plugin: str, actor_id: int) -> None:
        await self._write(
            lambda connection: connection.execute(
                """
                UPDATE plugin_group_settings
                SET enabled = 0, updated_by = ?, updated_at = ?
                WHERE plugin = ?
                """,
                (actor_id, int(time.time()), plugin),
            )
        )

    async def list_group_chat_settings(self) -> list[dict[str, Any]]:
        return await self._read(
            lambda connection: [
                dict(row)
                for row in connection.execute(
                    """
                    SELECT group_id, enabled, updated_by, updated_at
                    FROM group_chat_settings ORDER BY group_id
                    """
                )
            ]
        )

    async def set_group_chat_enabled(
        self, *, group_id: int, enabled: bool, actor_id: int,
    ) -> None:
        await self.set_group_chats_enabled(group_ids=[group_id], enabled=enabled, actor_id=actor_id)

    async def set_group_chats_enabled(
        self, *, group_ids: Sequence[int], enabled: bool, actor_id: int,
    ) -> None:
        now = int(time.time())
        await self._write(
            lambda connection: connection.executemany(
                """
                INSERT INTO group_chat_settings(
                    group_id, enabled, updated_by, updated_at
                ) VALUES (?, ?, ?, ?)
                ON CONFLICT(group_id) DO UPDATE SET
                    enabled = excluded.enabled,
                    updated_by = excluded.updated_by,
                    updated_at = excluded.updated_at
                """,
                [(group_id, int(enabled), actor_id, now) for group_id in group_ids],
            )
        )

    @classmethod
    def _upgrade_preserved_columns(cls, connection: sqlite3.Connection) -> None:
        member_columns = cls._columns(connection, "member_snapshots")
        if "level" not in member_columns:
            connection.execute(
                "ALTER TABLE member_snapshots ADD COLUMN level INTEGER NOT NULL DEFAULT 0"
            )

        audit_columns = cls._columns(connection, "audit_logs")
        audit_additions = {
            "operation_id": "TEXT",
            "actor_role": "TEXT",
            "target_user_id": "INTEGER",
            "outcome": "TEXT NOT NULL DEFAULT 'success'",
        }
        for column, definition in audit_additions.items():
            if column not in audit_columns:
                connection.execute(
                    f"ALTER TABLE audit_logs ADD COLUMN {column} {definition}"
                )

        setting_columns = cls._columns(connection, "group_settings")
        setting_additions = {
            "auto_cleanup_enabled": "INTEGER NOT NULL DEFAULT 0",
            "cleanup_inactive_days": "INTEGER",
            "cleanup_max_level": "INTEGER",
            "last_auto_cleanup_at": "INTEGER",
            "title_request_enabled": "INTEGER NOT NULL DEFAULT 0",
            "title_request_min_level": "INTEGER",
            "title_request_min_join_days": "INTEGER",
            "title_request_min_streak_days": "INTEGER",
            "welcome_text": "TEXT",
            "welcome_enabled": "INTEGER",
            "risk_strength": "TEXT NOT NULL DEFAULT 'loose'",
            "risk_mute_minutes": "INTEGER NOT NULL DEFAULT 10",
            "risk_action_min_score": "INTEGER NOT NULL DEFAULT 7",
            "risk_punish_forbidden_words": "INTEGER NOT NULL DEFAULT 1",
            "risk_kick_reject_add_request": "INTEGER NOT NULL DEFAULT 0",
        }
        for column, definition in setting_additions.items():
            if column not in setting_columns:
                connection.execute(
                    f"ALTER TABLE group_settings ADD COLUMN {column} {definition}"
                )

    @classmethod
    def _run_destructive_v3_migration(
        cls,
        connection: sqlite3.Connection,
    ) -> None:
        connection.execute("DROP INDEX IF EXISTS idx_incidents_group_created")
        connection.execute("DROP TABLE IF EXISTS incidents")
        connection.execute("DROP INDEX IF EXISTS idx_cleanup_requests_status_expiry")
        connection.execute("DROP TABLE IF EXISTS cleanup_requests")
        connection.execute(
            """
            DELETE FROM audit_logs
            WHERE action GLOB 'incident_*'
               OR action IN (
                    'cleanup_request_created', 'cleanup_request_rejected',
                    'cleanup_request_approved', 'cleanup_request_failed',
                    'cleanup_approval_setting_changed',
                    'member_cleanup_requested', 'member_cleanup_rejected',
                    'member_cleanup_approved_and_executed',
                    'member_cleanup_approval_failed'
               )
            """
        )

        setting_columns = cls._columns(connection, "group_settings")
        if "cleanup_two_person_approval" in setting_columns:
            connection.execute(
                """
                CREATE TABLE group_settings_v3 (
                    group_id INTEGER PRIMARY KEY,
                    capacity_alert_threshold INTEGER,
                    is_website_entry INTEGER NOT NULL DEFAULT 0,
                    last_capacity_alert_at INTEGER,
                    auto_cleanup_enabled INTEGER NOT NULL DEFAULT 0,
                    cleanup_inactive_days INTEGER,
                    cleanup_max_level INTEGER,
                    last_auto_cleanup_at INTEGER,
                    title_request_enabled INTEGER NOT NULL DEFAULT 0,
                    title_request_min_level INTEGER,
                    title_request_min_join_days INTEGER,
                    title_request_min_streak_days INTEGER,
                    welcome_text TEXT,
                    welcome_enabled INTEGER,
                    risk_strength TEXT NOT NULL DEFAULT 'loose',
                    risk_mute_minutes INTEGER NOT NULL DEFAULT 10,
                    risk_action_min_score INTEGER NOT NULL DEFAULT 7,
                    risk_punish_forbidden_words INTEGER NOT NULL DEFAULT 1,
                    risk_kick_reject_add_request INTEGER NOT NULL DEFAULT 0,
                    updated_at INTEGER NOT NULL
                )
                """
            )
            connection.execute(
                """
                INSERT INTO group_settings_v3 (
                    group_id, capacity_alert_threshold, is_website_entry,
                    last_capacity_alert_at, auto_cleanup_enabled,
                    cleanup_inactive_days, cleanup_max_level,
                    last_auto_cleanup_at, title_request_enabled,
                    title_request_min_level, title_request_min_join_days,
                    title_request_min_streak_days, welcome_text,
                    welcome_enabled, risk_strength, risk_mute_minutes,
                    risk_action_min_score, risk_punish_forbidden_words,
                    risk_kick_reject_add_request, updated_at
                )
                SELECT group_id, capacity_alert_threshold, is_website_entry,
                       last_capacity_alert_at, auto_cleanup_enabled,
                       cleanup_inactive_days, cleanup_max_level,
                       last_auto_cleanup_at, title_request_enabled,
                       title_request_min_level, title_request_min_join_days,
                       title_request_min_streak_days, welcome_text,
                       welcome_enabled, risk_strength, risk_mute_minutes,
                       risk_action_min_score, risk_punish_forbidden_words,
                       risk_kick_reject_add_request, updated_at
                FROM group_settings
                """
            )
            connection.execute("DROP TABLE group_settings")
            connection.execute(
                "ALTER TABLE group_settings_v3 RENAME TO group_settings"
            )

    @staticmethod
    def _create_v3_tables(connection: sqlite3.Connection) -> None:
        statements = (
            """
            CREATE TABLE IF NOT EXISTS super_admins (
                user_id INTEGER PRIMARY KEY,
                added_by INTEGER NOT NULL,
                created_at INTEGER NOT NULL
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS group_aliases (
                group_id INTEGER PRIMARY KEY,
                alias TEXT NOT NULL UNIQUE,
                updated_by INTEGER NOT NULL,
                updated_at INTEGER NOT NULL
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS global_blacklist (
                user_id INTEGER PRIMARY KEY,
                reason TEXT NOT NULL DEFAULT '',
                added_by INTEGER NOT NULL,
                created_at INTEGER NOT NULL
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS violations (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                group_id INTEGER NOT NULL,
                user_id INTEGER NOT NULL,
                issuer_id INTEGER NOT NULL,
                issuer_role TEXT NOT NULL,
                reason TEXT NOT NULL DEFAULT '',
                created_at INTEGER NOT NULL,
                revoked INTEGER NOT NULL DEFAULT 0,
                revoked_by INTEGER,
                revoked_at INTEGER
            )
            """,
            "CREATE INDEX IF NOT EXISTS idx_violations_active ON violations(group_id, user_id, revoked, created_at DESC)",
            "CREATE INDEX IF NOT EXISTS idx_violations_user_active ON violations(user_id, revoked, created_at, id)",
            """
            CREATE TABLE IF NOT EXISTS forbidden_words (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                group_id INTEGER NOT NULL,
                word TEXT NOT NULL,
                normalized_word TEXT NOT NULL,
                added_by INTEGER NOT NULL,
                created_at INTEGER NOT NULL,
                UNIQUE(group_id, normalized_word)
            )
            """,
            "CREATE INDEX IF NOT EXISTS idx_forbidden_words_scope ON forbidden_words(group_id)",
            """
            CREATE TABLE IF NOT EXISTS detection_whitelist (
                group_id INTEGER NOT NULL,
                user_id INTEGER NOT NULL,
                added_by INTEGER NOT NULL,
                created_at INTEGER NOT NULL,
                PRIMARY KEY(group_id, user_id)
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS group_locks (
                group_id INTEGER PRIMARY KEY,
                unlock_at INTEGER NOT NULL,
                actor_id INTEGER NOT NULL,
                updated_at INTEGER NOT NULL
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS group_whole_mute_states (
                group_id INTEGER PRIMARY KEY,
                operator_id INTEGER NOT NULL,
                updated_at INTEGER NOT NULL,
                verification_mode_before_mute TEXT
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS global_settings (
                id INTEGER PRIMARY KEY CHECK(id = 1),
                forbidden_sync_enabled INTEGER NOT NULL DEFAULT 0,
                welcome_text TEXT NOT NULL DEFAULT '',
                welcome_enabled INTEGER NOT NULL DEFAULT 0,
                entry_alert_enabled INTEGER NOT NULL DEFAULT 0,
                updated_at INTEGER NOT NULL
            )
            """,
        )
        for statement in statements:
            connection.execute(statement)
        connection.execute(
            """
            INSERT OR IGNORE INTO global_settings(id, updated_at)
            VALUES (1, ?)
            """,
            (int(time.time()),),
        )
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS response_blocked_users (
                user_id INTEGER PRIMARY KEY,
                added_by INTEGER NOT NULL,
                created_at INTEGER NOT NULL
            )
            """
        )

    @classmethod
    def _upgrade_v3_columns(cls, connection: sqlite3.Connection) -> None:
        mute_columns = cls._columns(connection, "group_whole_mute_states")
        if "verification_mode_before_mute" not in mute_columns:
            connection.execute(
                "ALTER TABLE group_whole_mute_states "
                "ADD COLUMN verification_mode_before_mute TEXT"
            )

    @staticmethod
    def _create_website_notification_tables(
        connection: sqlite3.Connection,
    ) -> None:
        statements = (
            """
            CREATE TABLE IF NOT EXISTS website_feed_state (
                feed_key TEXT PRIMARY KEY,
                cursor TEXT NOT NULL,
                initialized_at INTEGER NOT NULL,
                updated_at INTEGER NOT NULL
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS website_notification_events (
                local_sequence INTEGER PRIMARY KEY AUTOINCREMENT,
                event_id TEXT NOT NULL UNIQUE,
                event_type TEXT NOT NULL CHECK (
                    event_type IN ('announcement.published', 'release.published')
                ),
                title TEXT NOT NULL,
                summary TEXT,
                url TEXT NOT NULL,
                version TEXT,
                published_at INTEGER NOT NULL,
                source_cursor TEXT NOT NULL,
                received_at INTEGER NOT NULL
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS website_notification_deliveries (
                event_id TEXT NOT NULL,
                group_id INTEGER NOT NULL,
                status TEXT NOT NULL DEFAULT 'pending' CHECK (
                    status IN ('pending', 'sent', 'cancelled')
                ),
                attempts INTEGER NOT NULL DEFAULT 0,
                next_attempt_at INTEGER NOT NULL DEFAULT 0,
                last_error TEXT,
                sent_at INTEGER,
                cancelled_at INTEGER,
                PRIMARY KEY(event_id, group_id),
                FOREIGN KEY(event_id)
                    REFERENCES website_notification_events(event_id)
                    ON DELETE CASCADE
            )
            """,
            """
            CREATE INDEX IF NOT EXISTS idx_website_deliveries_pending
            ON website_notification_deliveries(status, next_attempt_at, group_id)
            """,
        )
        for statement in statements:
            connection.execute(statement)

    @staticmethod
    def _create_qa_tables(connection: sqlite3.Connection) -> None:
        statements = (
            """
            CREATE TABLE IF NOT EXISTS qa_entries (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                scope_type TEXT NOT NULL CHECK(
                    scope_type IN ('group', 'management_group')
                ),
                scope_id INTEGER NOT NULL CHECK(scope_id > 0),
                match_mode TEXT NOT NULL CHECK(
                    match_mode IN ('exact', 'fuzzy', 'regex')
                ),
                question TEXT NOT NULL,
                normalized_question TEXT NOT NULL,
                answer_text TEXT NOT NULL DEFAULT '',
                answer_images_json TEXT NOT NULL DEFAULT '[]',
                answer_content_json TEXT NOT NULL DEFAULT '[]',
                created_by INTEGER NOT NULL,
                updated_by INTEGER NOT NULL,
                created_at INTEGER NOT NULL,
                updated_at INTEGER NOT NULL
            )
            """,
            """
            CREATE INDEX IF NOT EXISTS idx_qa_entries_scope
            ON qa_entries(scope_type, scope_id, id)
            """,
            """
            CREATE INDEX IF NOT EXISTS idx_qa_entries_normalized
            ON qa_entries(scope_type, scope_id, normalized_question)
            """,
            """
            CREATE UNIQUE INDEX IF NOT EXISTS idx_qa_entries_exact_unique
            ON qa_entries(scope_type, scope_id, normalized_question)
            WHERE match_mode = 'exact'
            """,
        )
        for statement in statements:
            connection.execute(statement)
        Database._create_qa_group_settings_table(connection)

    @staticmethod
    def _create_qa_group_settings_table(connection: sqlite3.Connection) -> None:
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS qa_group_settings (
                group_id INTEGER PRIMARY KEY,
                access_mode TEXT NOT NULL DEFAULT 'all' CHECK(
                    access_mode IN ('all', 'manager', 'disabled')
                ),
                restricted_message TEXT NOT NULL DEFAULT '',
                updated_by INTEGER NOT NULL,
                updated_at INTEGER NOT NULL
            )
            """
        )

    @classmethod
    def _migrate_qa_group_settings_access_modes(
        cls,
        connection: sqlite3.Connection,
    ) -> None:
        connection.execute(
            "ALTER TABLE qa_group_settings RENAME TO qa_group_settings_legacy"
        )
        cls._create_qa_group_settings_table(connection)
        connection.execute(
            """
            INSERT INTO qa_group_settings(
                group_id, access_mode, restricted_message,
                updated_by, updated_at
            )
            SELECT
                group_id, access_mode, restricted_message,
                updated_by, updated_at
            FROM qa_group_settings_legacy
            """
        )
        connection.execute("DROP TABLE qa_group_settings_legacy")

    @classmethod
    def _upgrade_qa_columns(cls, connection: sqlite3.Connection) -> None:
        if "answer_content_json" not in cls._columns(connection, "qa_entries"):
            connection.execute(
                "ALTER TABLE qa_entries "
                "ADD COLUMN answer_content_json TEXT NOT NULL DEFAULT '[]'"
            )

    @staticmethod
    def _create_management_group_tables(
        connection: sqlite3.Connection,
    ) -> None:
        statements = (
            """
            CREATE TABLE IF NOT EXISTS management_groups (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL UNIQUE COLLATE NOCASE,
                is_primary INTEGER NOT NULL DEFAULT 0 CHECK(is_primary IN (0, 1)),
                created_by INTEGER NOT NULL,
                created_at INTEGER NOT NULL,
                updated_at INTEGER NOT NULL
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS management_group_members (
                group_id INTEGER PRIMARY KEY,
                management_group_id INTEGER NOT NULL
                    REFERENCES management_groups(id) ON DELETE CASCADE,
                updated_by INTEGER NOT NULL,
                updated_at INTEGER NOT NULL
            )
            """,
            "CREATE INDEX IF NOT EXISTS idx_management_group_members_scope ON management_group_members(management_group_id, group_id)",
            """
            CREATE TABLE IF NOT EXISTS super_admin_management_groups (
                user_id INTEGER NOT NULL,
                management_group_id INTEGER NOT NULL
                    REFERENCES management_groups(id) ON DELETE CASCADE,
                updated_by INTEGER NOT NULL,
                updated_at INTEGER NOT NULL,
                PRIMARY KEY(user_id, management_group_id)
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS management_group_settings (
                management_group_id INTEGER PRIMARY KEY
                    REFERENCES management_groups(id) ON DELETE CASCADE,
                forbidden_sync_enabled INTEGER NOT NULL DEFAULT 0,
                welcome_text TEXT NOT NULL DEFAULT '',
                welcome_enabled INTEGER NOT NULL DEFAULT 0,
                entry_alert_enabled INTEGER NOT NULL DEFAULT 0,
                entry_group_id INTEGER,
                updated_at INTEGER NOT NULL
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS management_group_blacklist (
                management_group_id INTEGER NOT NULL
                    REFERENCES management_groups(id) ON DELETE CASCADE,
                user_id INTEGER NOT NULL,
                reason TEXT NOT NULL DEFAULT '',
                added_by INTEGER NOT NULL,
                created_at INTEGER NOT NULL,
                PRIMARY KEY(management_group_id, user_id)
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS management_group_forbidden_words (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                management_group_id INTEGER NOT NULL
                    REFERENCES management_groups(id) ON DELETE CASCADE,
                word TEXT NOT NULL,
                normalized_word TEXT NOT NULL,
                added_by INTEGER NOT NULL,
                created_at INTEGER NOT NULL,
                UNIQUE(management_group_id, normalized_word)
            )
            """,
        )
        for statement in statements:
            connection.execute(statement)
        now = int(time.time())
        connection.execute(
            """
            INSERT OR IGNORE INTO management_groups(
                id, name, created_by, created_at, updated_at
            ) VALUES (?, ?, 0, ?, ?)
            """,
            (DEFAULT_MANAGEMENT_GROUP_ID, DEFAULT_MANAGEMENT_GROUP_NAME, now, now),
        )

    @classmethod
    def _upgrade_management_group_columns(
        cls,
        connection: sqlite3.Connection,
    ) -> None:
        columns = cls._columns(connection, "management_groups")
        if "is_primary" not in columns:
            connection.execute(
                "ALTER TABLE management_groups "
                "ADD COLUMN is_primary INTEGER NOT NULL DEFAULT 0 "
                "CHECK(is_primary IN (0, 1))"
            )
        primary = connection.execute(
            "SELECT id FROM management_groups WHERE is_primary = 1 LIMIT 1"
        ).fetchone()
        if primary is None:
            connection.execute(
                "UPDATE management_groups SET is_primary = 1 WHERE id = ?",
                (DEFAULT_MANAGEMENT_GROUP_ID,),
            )
        connection.execute(
            """
            CREATE UNIQUE INDEX IF NOT EXISTS idx_management_groups_primary
            ON management_groups(is_primary) WHERE is_primary = 1
            """
        )

    @staticmethod
    def _migrate_default_management_group_data(
        connection: sqlite3.Connection,
    ) -> None:
        row = connection.execute(
            "SELECT * FROM global_settings WHERE id = 1"
        ).fetchone()
        if row is None:
            raise RuntimeError("global_settings row is missing")
        entry = connection.execute(
            "SELECT group_id FROM group_settings WHERE is_website_entry = 1 LIMIT 1"
        ).fetchone()
        connection.execute(
            """
            INSERT OR IGNORE INTO management_group_settings(
                management_group_id, forbidden_sync_enabled, welcome_text,
                welcome_enabled, entry_alert_enabled, entry_group_id, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                DEFAULT_MANAGEMENT_GROUP_ID,
                int(row["forbidden_sync_enabled"]),
                str(row["welcome_text"]),
                int(row["welcome_enabled"]),
                int(row["entry_alert_enabled"]),
                int(entry["group_id"]) if entry is not None else None,
                int(row["updated_at"]),
            ),
        )
        connection.execute(
            """
            INSERT OR IGNORE INTO management_group_blacklist(
                management_group_id, user_id, reason, added_by, created_at
            )
            SELECT ?, user_id, reason, added_by, created_at
            FROM global_blacklist
            """,
            (DEFAULT_MANAGEMENT_GROUP_ID,),
        )
        connection.execute("DELETE FROM global_blacklist")
        connection.execute(
            """
            INSERT OR IGNORE INTO management_group_forbidden_words(
                management_group_id, word, normalized_word, added_by, created_at
            )
            SELECT ?, word, normalized_word, added_by, created_at
            FROM forbidden_words WHERE group_id = 0
            """,
            (DEFAULT_MANAGEMENT_GROUP_ID,),
        )
        connection.execute("DELETE FROM forbidden_words WHERE group_id = 0")

    @staticmethod
    def _create_verification_tables(connection: sqlite3.Connection) -> None:
        statements = (
            """
            CREATE TABLE IF NOT EXISTS join_verification_settings (
                group_id INTEGER PRIMARY KEY,
                mode TEXT NOT NULL DEFAULT 'off'
                    CHECK(mode IN ('off', 'group', 'private')),
                timeout_seconds INTEGER NOT NULL DEFAULT 300
                    CHECK(timeout_seconds BETWEEN 60 AND 3600),
                reject_add_request INTEGER NOT NULL DEFAULT 0,
                updated_by INTEGER NOT NULL,
                updated_at INTEGER NOT NULL
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS join_verification_questions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                group_id INTEGER NOT NULL,
                prompt TEXT NOT NULL,
                answer_hashes_json TEXT NOT NULL,
                added_by INTEGER NOT NULL,
                created_at INTEGER NOT NULL
            )
            """,
            "CREATE INDEX IF NOT EXISTS idx_verification_questions_group ON join_verification_questions(group_id, id)",
            """
            CREATE TABLE IF NOT EXISTS join_verification_easter_egg_stats (
                group_id INTEGER PRIMARY KEY,
                trigger_count INTEGER NOT NULL DEFAULT 0
                    CHECK(trigger_count >= 0),
                last_triggered_at INTEGER NOT NULL
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS join_verification_challenges (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                bot_id INTEGER NOT NULL,
                group_id INTEGER NOT NULL,
                user_id INTEGER NOT NULL,
                mode TEXT NOT NULL CHECK(mode IN ('group', 'private')),
                prompt TEXT NOT NULL,
                answer_hashes_json TEXT NOT NULL,
                created_at INTEGER NOT NULL,
                expires_at INTEGER NOT NULL,
                reject_add_request INTEGER NOT NULL DEFAULT 0,
                state TEXT NOT NULL DEFAULT 'initializing'
                    CHECK(state IN ('initializing', 'pending', 'passing', 'timing_out', 'cancelling')),
                wrong_attempts INTEGER NOT NULL DEFAULT 0,
                muted INTEGER NOT NULL DEFAULT 0,
                kick_done INTEGER NOT NULL DEFAULT 0,
                welcome_sent INTEGER NOT NULL DEFAULT 0,
                operation_id TEXT NOT NULL UNIQUE,
                UNIQUE(bot_id, group_id, user_id)
            )
            """,
            "CREATE INDEX IF NOT EXISTS idx_verification_challenges_due ON join_verification_challenges(state, expires_at)",
            "CREATE INDEX IF NOT EXISTS idx_verification_challenges_user ON join_verification_challenges(bot_id, user_id, state)",
            """
            CREATE TABLE IF NOT EXISTS join_verification_messages (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                challenge_id INTEGER NOT NULL,
                group_id INTEGER NOT NULL,
                message_seq INTEGER NOT NULL,
                kind TEXT NOT NULL CHECK(kind IN ('question', 'answer', 'error')),
                recalled INTEGER NOT NULL DEFAULT 0,
                FOREIGN KEY(challenge_id) REFERENCES join_verification_challenges(id)
                    ON DELETE CASCADE,
                UNIQUE(challenge_id, message_seq)
            )
            """,
        )
        for statement in statements:
            connection.execute(statement)

    @staticmethod
    def _upgrade_verification_columns(connection: sqlite3.Connection) -> None:
        columns = Database._columns(connection, "join_verification_challenges")
        if "kick_done" not in columns:
            connection.execute(
                "ALTER TABLE join_verification_challenges "
                "ADD COLUMN kick_done INTEGER NOT NULL DEFAULT 0"
            )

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
        await self.save_messages(
            (
                {
                    "bot_id": bot_id,
                    "group_id": group_id,
                    "sender_id": sender_id,
                    "message_seq": message_seq,
                    "event_time": event_time,
                    "plaintext": plaintext,
                    "segments_json": segments_json,
                },
            )
        )

    async def save_messages(self, messages: Sequence[dict[str, Any]]) -> None:
        await self.save_archive_batch(messages)

    async def save_archive_batch(self, events: Sequence[dict[str, Any]]) -> None:
        if not events:
            return
        received_at = int(time.time())
        messages = [event for event in events if event.get("kind") != "recall"]
        recalls = [event for event in events if event.get("kind") == "recall"]
        values = [
            (
                int(message["bot_id"]),
                int(message["group_id"]),
                int(message["sender_id"]),
                int(message["message_seq"]),
                int(message["event_time"]),
                int(message.get("received_at", received_at)),
                str(message["plaintext"]),
                str(message["segments_json"]),
            )
            for message in messages
        ]

        def insert(connection: sqlite3.Connection) -> None:
            # Recall is monotonic, including when it arrives before the message.
            # Keep the first marker so retries and duplicate platform events are idempotent.
            connection.executemany(
                """
                INSERT OR IGNORE INTO message_recalls(group_id, message_seq, recalled_at, operator_id)
                VALUES (?, ?, ?, ?)
                """,
                [(int(event["group_id"]), int(event["message_seq"]),
                  int(event.get("recalled_at", received_at)), int(event["operator_id"]))
                 for event in recalls],
            )
            connection.executemany(
                """
                INSERT INTO messages (
                    bot_id, group_id, sender_id, message_seq, event_time,
                    received_at, plaintext, segments_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(group_id, message_seq) DO UPDATE SET
                    plaintext = excluded.plaintext,
                    segments_json = excluded.segments_json
                """,
                values,
            )
            connection.executemany(
                """
                UPDATE messages SET recalled = 1,
                    recalled_at = (
                        SELECT recalled_at FROM message_recalls r
                        WHERE r.group_id = messages.group_id AND r.message_seq = messages.message_seq
                    ),
                    recall_operator_id = (
                        SELECT operator_id FROM message_recalls r
                        WHERE r.group_id = messages.group_id AND r.message_seq = messages.message_seq
                    )
                WHERE group_id = ? AND message_seq = ? AND EXISTS (
                    SELECT 1 FROM message_recalls r
                    WHERE r.group_id = messages.group_id AND r.message_seq = messages.message_seq
                )
                """,
                list({(int(event["group_id"]), int(event["message_seq"])) for event in events}),
            )

        await self._write(insert)

    async def mark_recalled(
        self,
        *,
        group_id: int,
        message_seq: int,
        operator_id: int,
    ) -> None:
        """Record a recall through the same writer as message ingestion."""
        event = {
            "kind": "recall", "group_id": group_id, "message_seq": message_seq,
            "operator_id": operator_id, "recalled_at": int(time.time()),
        }
        if self.archive_enqueue is not None:
            self.archive_enqueue(event)
        else:
            await self.save_archive_batch([event])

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
                ORDER BY event_time ASC, message_seq ASC LIMIT ?
                """,
                (group_id, start_time, end_time, limit),
            ).fetchall()
            return [dict(row) for row in rows]

        return await self._read(select)

    async def fetch_recent_messages(
        self,
        *,
        group_id: int,
        before_message_seq: int,
        limit: int,
        sender_id: int | None = None,
    ) -> list[dict[str, Any]]:
        def select(connection: sqlite3.Connection) -> list[dict[str, Any]]:
            sender_clause = "" if sender_id is None else "AND sender_id = ?"
            parameters: list[int] = [group_id, before_message_seq]
            if sender_id is not None:
                parameters.append(sender_id)
            parameters.append(max(1, limit))
            rows = connection.execute(
                f"""
                SELECT id, group_id, sender_id, message_seq, event_time
                FROM messages
                WHERE group_id = ? AND message_seq < ? AND recalled = 0
                {sender_clause}
                ORDER BY message_seq DESC LIMIT ?
                """,
                parameters,
            ).fetchall()
            return [dict(row) for row in rows]

        return await self._read(select)

    async def fetch_member_speech(
        self, *, group_id: int, sender_id: int, limit: int
    ) -> list[dict[str, Any]]:
        def select(connection: sqlite3.Connection) -> list[dict[str, Any]]:
            rows = connection.execute(
                """
                SELECT sender_id, event_time, plaintext, segments_json
                FROM messages
                WHERE group_id = ? AND sender_id = ? AND recalled = 0
                ORDER BY message_seq DESC LIMIT ?
                """,
                (group_id, sender_id, limit),
            ).fetchall()
            return [dict(row) for row in reversed(rows)]

        return await self._read(select)

    async def fetch_member_message_times(
        self,
        *,
        group_id: int,
        sender_id: int,
        start_time: int,
        end_time: int,
    ) -> list[int]:
        def select(connection: sqlite3.Connection) -> list[int]:
            return [
                int(row["event_time"])
                for row in connection.execute(
                    """
                    SELECT event_time FROM messages
                    WHERE group_id = ? AND sender_id = ?
                      AND event_time >= ? AND event_time <= ?
                      AND recalled = 0
                    ORDER BY event_time DESC
                    """,
                    (group_id, sender_id, start_time, end_time),
                ).fetchall()
            ]

        return await self._read(select)

    async def purge_messages_before(self, cutoff: int) -> int:
        def delete(connection: sqlite3.Connection) -> int:
            deleted = connection.execute(
                "DELETE FROM messages WHERE event_time < ?", (cutoff,)
            ).rowcount
            connection.execute(
                """
                DELETE FROM message_recalls WHERE recalled_at < ? AND NOT EXISTS (
                    SELECT 1 FROM messages m
                    WHERE m.group_id = message_recalls.group_id AND m.message_seq = message_recalls.message_seq
                )
                """,
                (cutoff,),
            )
            return deleted

        return await self._write(delete)

    async def purge_analysis_reports_before(self, cutoff: int) -> int:
        return await self._write(lambda connection: connection.execute(
            "DELETE FROM analysis_reports WHERE created_at < ?", (cutoff,),
        ).rowcount)

    async def list_qa_entries(
        self,
        *,
        scope_type: str,
        scope_id: int,
    ) -> list[dict[str, Any]]:
        if scope_type not in {"group", "management_group"}:
            raise ValueError("invalid Q&A scope")

        def select(connection: sqlite3.Connection) -> list[dict[str, Any]]:
            rows = connection.execute(
                """
                SELECT * FROM qa_entries
                WHERE scope_type = ? AND scope_id = ?
                ORDER BY id ASC
                """,
                (scope_type, scope_id),
            ).fetchall()
            return [dict(row) for row in rows]

        return await self._read(select)

    async def get_qa_entry(self, entry_id: int) -> dict[str, Any] | None:
        def select(connection: sqlite3.Connection) -> dict[str, Any] | None:
            row = connection.execute(
                "SELECT * FROM qa_entries WHERE id = ?",
                (entry_id,),
            ).fetchone()
            return None if row is None else dict(row)

        return await self._read(select)

    async def add_qa_entry(
        self,
        *,
        scope_type: str,
        scope_id: int,
        match_mode: str,
        question: str,
        normalized_question: str,
        answer_text: str,
        answer_images_json: str,
        actor_id: int,
        answer_content_json: str = "[]",
    ) -> int:
        if scope_type not in {"group", "management_group"}:
            raise ValueError("invalid Q&A scope")
        if match_mode not in {"exact", "fuzzy", "regex"}:
            raise ValueError("invalid Q&A match mode")
        now = int(time.time())

        def insert(connection: sqlite3.Connection) -> int:
            if match_mode == "exact":
                duplicate = connection.execute(
                    """
                    SELECT 1 FROM qa_entries
                    WHERE scope_type = ? AND scope_id = ?
                      AND match_mode = 'exact'
                      AND normalized_question = ?
                    LIMIT 1
                    """,
                    (scope_type, scope_id, normalized_question),
                ).fetchone()
                if duplicate is not None:
                    raise ValueError("同一作用域已存在相同的精确问题。")
            cursor = connection.execute(
                """
                INSERT INTO qa_entries(
                    scope_type, scope_id, match_mode, question,
                    normalized_question, answer_text, answer_images_json,
                    answer_content_json,
                    created_by, updated_by, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    scope_type,
                    scope_id,
                    match_mode,
                    question,
                    normalized_question,
                    answer_text,
                    answer_images_json,
                    answer_content_json,
                    actor_id,
                    actor_id,
                    now,
                    now,
                ),
            )
            return int(cursor.lastrowid)

        return await self._write(insert)

    async def update_qa_entry(
        self,
        *,
        entry_id: int,
        scope_type: str,
        scope_id: int,
        match_mode: str,
        question: str,
        normalized_question: str,
        answer_text: str,
        answer_images_json: str,
        actor_id: int,
        answer_content_json: str = "[]",
    ) -> dict[str, Any] | None:
        if scope_type not in {"group", "management_group"}:
            raise ValueError("invalid Q&A scope")
        if match_mode not in {"exact", "fuzzy", "regex"}:
            raise ValueError("invalid Q&A match mode")
        now = int(time.time())

        def update(connection: sqlite3.Connection) -> dict[str, Any] | None:
            current = connection.execute(
                """
                SELECT * FROM qa_entries
                WHERE id = ? AND scope_type = ? AND scope_id = ?
                """,
                (entry_id, scope_type, scope_id),
            ).fetchone()
            if current is None:
                return None
            if match_mode == "exact":
                duplicate = connection.execute(
                    """
                    SELECT 1 FROM qa_entries
                    WHERE scope_type = ? AND scope_id = ?
                      AND match_mode = 'exact'
                      AND normalized_question = ? AND id <> ?
                    LIMIT 1
                    """,
                    (scope_type, scope_id, normalized_question, entry_id),
                ).fetchone()
                if duplicate is not None:
                    raise ValueError("同一作用域已存在相同的精确问题。")
            connection.execute(
                """
                UPDATE qa_entries
                SET match_mode = ?, question = ?, normalized_question = ?,
                    answer_text = ?, answer_images_json = ?,
                    answer_content_json = ?,
                    updated_by = ?, updated_at = ?
                WHERE id = ? AND scope_type = ? AND scope_id = ?
                """,
                (
                    match_mode,
                    question,
                    normalized_question,
                    answer_text,
                    answer_images_json,
                    answer_content_json,
                    actor_id,
                    now,
                    entry_id,
                    scope_type,
                    scope_id,
                ),
            )
            return dict(current)

        return await self._write(update)

    async def delete_qa_entry(
        self,
        *,
        entry_id: int,
        scope_type: str,
        scope_id: int,
    ) -> dict[str, Any] | None:
        if scope_type not in {"group", "management_group"}:
            raise ValueError("invalid Q&A scope")

        def delete(connection: sqlite3.Connection) -> dict[str, Any] | None:
            current = connection.execute(
                """
                SELECT * FROM qa_entries
                WHERE id = ? AND scope_type = ? AND scope_id = ?
                """,
                (entry_id, scope_type, scope_id),
            ).fetchone()
            if current is None:
                return None
            connection.execute(
                """
                DELETE FROM qa_entries
                WHERE id = ? AND scope_type = ? AND scope_id = ?
                """,
                (entry_id, scope_type, scope_id),
            )
            return dict(current)

        return await self._write(delete)

    async def get_qa_group_setting(self, group_id: int) -> dict[str, Any]:
        def select(connection: sqlite3.Connection) -> dict[str, Any]:
            row = connection.execute(
                "SELECT * FROM qa_group_settings WHERE group_id = ?",
                (group_id,),
            ).fetchone()
            if row is None:
                return {
                    "group_id": group_id,
                    "access_mode": "all",
                    "restricted_message": "",
                    "updated_by": 0,
                    "updated_at": 0,
                }
            return dict(row)

        return await self._read(select)

    async def update_qa_group_setting(
        self,
        *,
        group_id: int,
        access_mode: str,
        restricted_message: str,
        actor_id: int,
    ) -> None:
        if access_mode not in {"all", "manager", "disabled"}:
            raise ValueError("invalid Q&A access mode")
        now = int(time.time())

        def upsert(connection: sqlite3.Connection) -> None:
            connection.execute(
                """
                INSERT INTO qa_group_settings(
                    group_id, access_mode, restricted_message,
                    updated_by, updated_at
                ) VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(group_id) DO UPDATE SET
                    access_mode = excluded.access_mode,
                    restricted_message = excluded.restricted_message,
                    updated_by = excluded.updated_by,
                    updated_at = excluded.updated_at
                """,
                (group_id, access_mode, restricted_message, actor_id, now),
            )

        await self._write(upsert)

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
                    group_id, requested_by, start_time, end_time, created_at,
                    model, message_count, report
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    group_id, requested_by, start_time, end_time, created_at,
                    model, message_count, report,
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
        operation_id: str | None = None,
        actor_role: str | None = None,
        target_user_id: int | None = None,
        outcome: str = "success",
    ) -> int:
        created_at = int(time.time())

        def insert(connection: sqlite3.Connection) -> int:
            cursor = connection.execute(
                """
                INSERT INTO audit_logs (
                    operation_id, actor_id, actor_role, action,
                    target_group_id, target_user_id, outcome,
                    created_at, detail
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    operation_id, actor_id, actor_role, action,
                    target_group_id, target_user_id, outcome,
                    created_at, detail,
                ),
            )
            return int(cursor.lastrowid)

        return await self._write(insert)

    async def update_audit(
        self,
        operation_id: str,
        *,
        outcome: str,
        detail: str = "",
    ) -> None:
        def update(connection: sqlite3.Connection) -> None:
            connection.execute(
                """
                UPDATE audit_logs SET outcome = ?, detail = ?
                WHERE operation_id = ?
                """,
                (outcome, detail, operation_id),
            )

        await self._write(update)

    async def list_audit_logs(
        self,
        *,
        group_id: int | None = None,
        group_ids: Sequence[int] | None = None,
        actor_id: int | None = None,
        action: str | None = None,
        operation_id: str | None = None,
        limit: int = 20,
    ) -> list[dict[str, Any]]:
        def select(connection: sqlite3.Connection) -> list[dict[str, Any]]:
            clauses: list[str] = []
            parameters: list[Any] = []
            if group_id is not None:
                clauses.append("target_group_id = ?")
                parameters.append(group_id)
            if group_ids is not None:
                if not group_ids:
                    return []
                clauses.append(f"target_group_id IN ({','.join('?' for _ in group_ids)})")
                parameters.extend(group_ids)
            if actor_id is not None:
                clauses.append("actor_id = ?")
                parameters.append(actor_id)
            if action:
                clauses.append("action = ?")
                parameters.append(action)
            if operation_id is not None:
                clauses.append("operation_id = ?")
                parameters.append(operation_id)
            where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
            parameters.append(max(1, min(limit, 100)))
            rows = connection.execute(
                f"SELECT * FROM audit_logs {where} ORDER BY created_at DESC LIMIT ?",
                parameters,
            ).fetchall()
            return [dict(row) for row in rows]

        return await self._read(select)

    async def record_member_cleanup(
        self, *, group_id: int, user_id: int, reason: str,
    ) -> None:
        def insert(connection: sqlite3.Connection) -> None:
            connection.execute(
                """
                INSERT INTO member_cleanup_records(group_id, user_id, reason, removed_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(group_id, user_id) DO UPDATE SET
                    reason = excluded.reason,
                    removed_at = excluded.removed_at
                """,
                (group_id, user_id, reason, int(time.time())),
            )

        await self._write(insert)

    async def get_member_cleanup_reason(self, group_id: int, user_id: int) -> str | None:
        def select(connection: sqlite3.Connection) -> str | None:
            row = connection.execute(
                "SELECT reason FROM member_cleanup_records WHERE group_id = ? AND user_id = ?",
                (group_id, user_id),
            ).fetchone()
            return str(row["reason"]) if row else None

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
                (group_id, group_name, member_count, max_member_count, snapshot_at),
            )
            connection.executemany(
                """
                INSERT OR REPLACE INTO member_snapshots (
                    group_id, user_id, nickname, card, role, level,
                    join_time, last_sent_time, snapshot_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                [
                    (
                        group_id, member.user_id, member.nickname, member.card,
                        member.role, int(getattr(member, "level", 0) or 0),
                        member.join_time, member.last_sent_time, snapshot_at,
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
                (group_id, group_name, member_count, max_member_count, snapshot_at),
            )

        await self._write(insert)

    async def latest_group_snapshots(self, group_ids: Sequence[int]) -> dict[int, dict[str, Any]]:
        if not group_ids:
            return {}

        def select(connection: sqlite3.Connection) -> dict[int, dict[str, Any]]:
            placeholders = ",".join("?" for _ in group_ids)
            rows = connection.execute(
                f"""
                SELECT g.* FROM group_snapshots g
                WHERE g.group_id IN ({placeholders}) AND g.id = (
                    SELECT id FROM group_snapshots latest
                    WHERE latest.group_id = g.group_id
                      AND latest.member_count >= 0 AND latest.max_member_count > 0
                    ORDER BY latest.snapshot_at DESC, latest.id DESC LIMIT 1
                )
                """, tuple(group_ids),
            ).fetchall()
            return {int(row["group_id"]): dict(row) for row in rows}

        return await self._read(select)

    async def latest_member_snapshot_at(self, group_id: int) -> int | None:
        def select(connection: sqlite3.Connection) -> int | None:
            row = connection.execute(
                "SELECT MAX(snapshot_at) AS value FROM member_snapshots WHERE group_id = ?",
                (group_id,),
            ).fetchone()
            return int(row["value"]) if row and row["value"] is not None else None

        return await self._read(select)

    async def _upsert_group_setting(
        self,
        group_id: int,
        update_sql: str,
        column: str,
        value: Any,
    ) -> None:
        updated_at = int(time.time())

        def upsert(connection: sqlite3.Connection) -> None:
            connection.execute(
                f"""
                INSERT INTO group_settings(group_id, {column}, updated_at)
                VALUES (?, ?, ?)
                ON CONFLICT(group_id) DO UPDATE SET
                    {update_sql}, updated_at = excluded.updated_at
                """,
                (group_id, value, updated_at),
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
                    group_id, auto_cleanup_enabled, cleanup_inactive_days,
                    cleanup_max_level, updated_at
                ) VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(group_id) DO UPDATE SET
                    auto_cleanup_enabled = excluded.auto_cleanup_enabled,
                    cleanup_inactive_days = excluded.cleanup_inactive_days,
                    cleanup_max_level = excluded.cleanup_max_level,
                    updated_at = excluded.updated_at
                """,
                (group_id, int(enabled), inactive_days, max_level, updated_at),
            )

        await self._write(upsert)

    async def set_title_request_setting(
        self,
        *,
        group_id: int,
        enabled: bool,
        min_level: int | None,
        min_join_days: int | None,
        min_streak_days: int | None,
    ) -> None:
        updated_at = int(time.time())

        def upsert(connection: sqlite3.Connection) -> None:
            connection.execute(
                """
                INSERT INTO group_settings (
                    group_id, title_request_enabled,
                    title_request_min_level, title_request_min_join_days,
                    title_request_min_streak_days, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(group_id) DO UPDATE SET
                    title_request_enabled = excluded.title_request_enabled,
                    title_request_min_level = excluded.title_request_min_level,
                    title_request_min_join_days = excluded.title_request_min_join_days,
                    title_request_min_streak_days = excluded.title_request_min_streak_days,
                    updated_at = excluded.updated_at
                """,
                (
                    group_id,
                    int(enabled),
                    min_level,
                    min_join_days,
                    min_streak_days,
                    updated_at,
                ),
            )

        await self._write(upsert)

    async def set_risk_moderation_setting(
        self,
        *,
        group_id: int,
        strength: str,
        mute_minutes: int,
        action_min_score: int,
        punish_forbidden_words: bool,
        kick_reject_add_request: bool,
    ) -> None:
        updated_at = int(time.time())

        def upsert(connection: sqlite3.Connection) -> None:
            connection.execute(
                """
                INSERT INTO group_settings (
                    group_id, risk_strength, risk_mute_minutes,
                    risk_action_min_score, risk_punish_forbidden_words,
                    risk_kick_reject_add_request, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(group_id) DO UPDATE SET
                    risk_strength = excluded.risk_strength,
                    risk_mute_minutes = excluded.risk_mute_minutes,
                    risk_action_min_score = excluded.risk_action_min_score,
                    risk_punish_forbidden_words = excluded.risk_punish_forbidden_words,
                    risk_kick_reject_add_request = excluded.risk_kick_reject_add_request,
                    updated_at = excluded.updated_at
                """,
                (
                    group_id,
                    strength,
                    mute_minutes,
                    action_min_score,
                    int(punish_forbidden_words),
                    int(kick_reject_add_request),
                    updated_at,
                ),
            )

        await self._write(upsert)

    async def list_risk_moderation_settings(self) -> dict[int, dict[str, Any]]:
        return await self._read(
            lambda connection: {
                int(row["group_id"]): dict(row)
                for row in connection.execute(
                    """
                    SELECT group_id, risk_strength, risk_mute_minutes,
                           risk_action_min_score, risk_punish_forbidden_words,
                           risk_kick_reject_add_request
                    FROM group_settings
                    """
                )
            }
        )

    async def list_auto_cleanup_settings(
        self,
        *,
        enabled_only: bool = False,
    ) -> list[dict[str, Any]]:
        def select(connection: sqlite3.Connection) -> list[dict[str, Any]]:
            where = "WHERE auto_cleanup_enabled = 1" if enabled_only else ""
            rows = connection.execute(
                f"""
                SELECT group_id, auto_cleanup_enabled, cleanup_inactive_days,
                       cleanup_max_level, last_auto_cleanup_at, updated_at
                FROM group_settings {where} ORDER BY group_id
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

    async def mark_auto_cleanup_run(self, *, group_id: int, run_at: int) -> None:
        await self._upsert_group_setting(
            group_id,
            "last_auto_cleanup_at = excluded.last_auto_cleanup_at",
            "last_auto_cleanup_at",
            run_at,
        )

    async def list_group_management_snapshots(
        self, group_ids: Sequence[int],
    ) -> list[dict[str, Any]]:
        ids = sorted(set(group_ids))
        if not ids:
            return []

        def select(connection: sqlite3.Connection) -> list[dict[str, Any]]:
            snapshots = {
                group_id: {
                    "group_id": group_id,
                    "settings": None,
                    "verification": self._default_verification_setting(group_id),
                    "verification_questions": [],
                    "forbidden_words": [],
                    "whitelist": [],
                    "qa_count": 0,
                    "active_violation_count": 0,
                }
                for group_id in ids
            }
            placeholders = ",".join("?" for _ in ids)
            for table, key in (
                ("group_settings", "settings"),
                ("join_verification_settings", "verification"),
            ):
                for row in connection.execute(
                    f"SELECT * FROM {table} WHERE group_id IN ({placeholders})", ids,
                ):
                    snapshots[row["group_id"]][key] = dict(row)
            for row in connection.execute(
                f"SELECT group_id, id, prompt, created_at FROM join_verification_questions "
                f"WHERE group_id IN ({placeholders}) ORDER BY id", ids,
            ):
                question = dict(row)
                snapshots[question.pop("group_id")]["verification_questions"].append(question)
            requested = ",".join("(?)" for _ in ids)
            for row in connection.execute(
                f"""
                WITH requested(group_id) AS (VALUES {requested})
                SELECT r.group_id AS target_group_id, f.id, f.group_id AS group_id, f.word,
                       f.normalized_word, f.added_by, f.created_at,
                       NULL AS management_group_id
                FROM requested r JOIN forbidden_words f ON f.group_id = r.group_id
                UNION ALL
                SELECT r.group_id, -f.id, 0, f.word, f.normalized_word,
                       f.added_by, f.created_at, f.management_group_id
                FROM requested r
                LEFT JOIN management_group_members m ON m.group_id = r.group_id
                JOIN management_group_forbidden_words f
                  ON f.management_group_id = COALESCE(m.management_group_id, ?)
                ORDER BY target_group_id, group_id DESC, created_at
                """,
                (*ids, DEFAULT_MANAGEMENT_GROUP_ID),
            ):
                word = dict(row)
                snapshots[word.pop("target_group_id")]["forbidden_words"].append(word)
            for row in connection.execute(
                f"SELECT * FROM detection_whitelist WHERE group_id IN ({placeholders}) "
                "ORDER BY user_id", ids,
            ):
                snapshots[row["group_id"]]["whitelist"].append(dict(row))
            for row in connection.execute(
                f"SELECT scope_id, COUNT(*) AS count FROM qa_entries "
                f"WHERE scope_type = 'group' AND scope_id IN ({placeholders}) GROUP BY scope_id", ids,
            ):
                snapshots[row["scope_id"]]["qa_count"] = row["count"]
            for row in connection.execute(
                f"SELECT group_id, COUNT(*) AS count FROM violations "
                f"WHERE revoked = 0 AND group_id IN ({placeholders}) GROUP BY group_id", ids,
            ):
                snapshots[row["group_id"]]["active_violation_count"] = row["count"]
            return list(snapshots.values())

        return await self._read(select)

    async def get_group_setting(self, group_id: int) -> dict[str, Any] | None:
        def select(connection: sqlite3.Connection) -> dict[str, Any] | None:
            row = connection.execute(
                "SELECT * FROM group_settings WHERE group_id = ?", (group_id,)
            ).fetchone()
            return dict(row) if row is not None else None

        return await self._read(select)

    async def update_group_welcome(
        self,
        group_id: int,
        *,
        welcome_text: str | None,
        welcome_enabled: bool | None,
    ) -> None:
        updated_at = int(time.time())

        def upsert(connection: sqlite3.Connection) -> None:
            connection.execute(
                """
                INSERT INTO group_settings(
                    group_id, welcome_text, welcome_enabled, updated_at
                ) VALUES (?, ?, ?, ?)
                ON CONFLICT(group_id) DO UPDATE SET
                    welcome_text = excluded.welcome_text,
                    welcome_enabled = excluded.welcome_enabled,
                    updated_at = excluded.updated_at
                """,
                (
                    group_id,
                    welcome_text,
                    None if welcome_enabled is None else int(welcome_enabled),
                    updated_at,
                ),
            )

        await self._write(upsert)

    async def list_group_welcome_settings(self) -> dict[int, dict[str, Any]]:
        def select(connection: sqlite3.Connection) -> dict[int, dict[str, Any]]:
            return {
                int(row["group_id"]): dict(row)
                for row in connection.execute(
                    """
                    SELECT group_id, welcome_text, welcome_enabled
                    FROM group_settings
                    WHERE welcome_text IS NOT NULL
                       OR welcome_enabled IS NOT NULL
                    """
                )
            }

        return await self._read(select)

    async def list_super_admins(self) -> list[dict[str, Any]]:
        return await self._list_table("super_admins", "created_at DESC")

    async def list_super_admin_management_groups(self) -> dict[int, list[int]]:
        def select(connection: sqlite3.Connection) -> dict[int, list[int]]:
            assignments: dict[int, list[int]] = {}
            for row in connection.execute(
                "SELECT user_id, management_group_id FROM super_admin_management_groups "
                "ORDER BY user_id, management_group_id"
            ):
                assignments.setdefault(int(row["user_id"]), []).append(int(row["management_group_id"]))
            return assignments

        return await self._read(select)

    async def set_super_admin_management_groups(
        self, *, user_id: int, management_group_ids: Sequence[int], actor_id: int,
    ) -> None:
        await self.set_super_admins_management_groups(
            user_ids=[user_id], management_group_ids=management_group_ids, actor_id=actor_id,
        )

    async def set_super_admins_management_groups(
        self, *, user_ids: Sequence[int], management_group_ids: Sequence[int], actor_id: int,
    ) -> None:
        now = int(time.time())

        def replace(connection: sqlite3.Connection) -> None:
            connection.executemany("DELETE FROM super_admin_management_groups WHERE user_id = ?",
                                   [(user_id,) for user_id in user_ids])
            connection.executemany(
                "INSERT INTO super_admin_management_groups "
                "(user_id, management_group_id, updated_by, updated_at) VALUES (?, ?, ?, ?)",
                ((user_id, group_id, actor_id, now) for user_id in user_ids for group_id in management_group_ids),
            )

        await self._write(replace)

    async def add_super_admin(self, user_id: int, added_by: int) -> None:
        await self._write(
            lambda connection: connection.execute(
                """
                INSERT OR REPLACE INTO super_admins(user_id, added_by, created_at)
                VALUES (?, ?, ?)
                """,
                (user_id, added_by, int(time.time())),
            )
        )

    async def remove_super_admin(self, user_id: int) -> bool:
        return await self._delete_by_key("super_admins", "user_id", user_id)

    async def list_response_blocked_users(self) -> list[dict[str, Any]]:
        def select(connection: sqlite3.Connection) -> list[dict[str, Any]]:
            return [
                dict(row)
                for row in connection.execute(
                    "SELECT * FROM response_blocked_users ORDER BY user_id"
                ).fetchall()
            ]

        return await self._read(select)

    async def add_response_blocked_user(self, user_id: int, added_by: int) -> bool:
        def insert(connection: sqlite3.Connection) -> bool:
            cursor = connection.execute(
                """
                INSERT OR IGNORE INTO response_blocked_users(user_id, added_by, created_at)
                VALUES (?, ?, ?)
                """,
                (user_id, added_by, int(time.time())),
            )
            return cursor.rowcount == 1

        return await self._write(insert)

    async def remove_response_blocked_user(self, user_id: int) -> bool:
        def delete(connection: sqlite3.Connection) -> bool:
            return connection.execute(
                "DELETE FROM response_blocked_users WHERE user_id = ?",
                (user_id,),
            ).rowcount == 1

        return await self._write(delete)

    async def list_group_aliases(self) -> list[dict[str, Any]]:
        return await self._list_table("group_aliases", "group_id")

    async def set_group_alias(self, group_id: int, alias: str, actor_id: int) -> None:
        await self._write(
            lambda connection: connection.execute(
                """
                INSERT INTO group_aliases(group_id, alias, updated_by, updated_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(group_id) DO UPDATE SET
                    alias = excluded.alias, updated_by = excluded.updated_by,
                    updated_at = excluded.updated_at
                """,
                (group_id, alias, actor_id, int(time.time())),
            )
        )

    async def delete_group_alias(self, group_id: int) -> bool:
        return await self._delete_by_key("group_aliases", "group_id", group_id)

    async def create_management_group(self, name: str, actor_id: int) -> int:
        now = int(time.time())

        def insert(connection: sqlite3.Connection) -> int:
            cursor = connection.execute(
                """
                INSERT INTO management_groups(
                    name, created_by, created_at, updated_at
                ) VALUES (?, ?, ?, ?)
                """,
                (name, actor_id, now, now),
            )
            management_group_id = int(cursor.lastrowid)
            connection.execute(
                """
                INSERT INTO management_group_settings(
                    management_group_id, updated_at
                ) VALUES (?, ?)
                """,
                (management_group_id, now),
            )
            return management_group_id

        return await self._write(insert)

    async def list_management_groups(self) -> list[dict[str, Any]]:
        def select(connection: sqlite3.Connection) -> list[dict[str, Any]]:
            rows = connection.execute(
                """
                SELECT management_groups.*, COUNT(management_group_members.group_id)
                       AS assigned_count
                FROM management_groups
                LEFT JOIN management_group_members
                  ON management_group_members.management_group_id = management_groups.id
                GROUP BY management_groups.id
                ORDER BY management_groups.id
                """
            ).fetchall()
            return [dict(row) for row in rows]

        return await self._read(select)

    async def get_management_group(
        self,
        management_group_id: int,
    ) -> dict[str, Any] | None:
        def select(connection: sqlite3.Connection) -> dict[str, Any] | None:
            row = connection.execute(
                "SELECT * FROM management_groups WHERE id = ?",
                (management_group_id,),
            ).fetchone()
            return dict(row) if row is not None else None

        return await self._read(select)

    async def get_management_group_by_name(
        self,
        name: str,
    ) -> dict[str, Any] | None:
        def select(connection: sqlite3.Connection) -> dict[str, Any] | None:
            row = connection.execute(
                "SELECT * FROM management_groups WHERE name = ? COLLATE NOCASE",
                (name,),
            ).fetchone()
            return dict(row) if row is not None else None

        return await self._read(select)

    async def get_primary_management_group(self) -> dict[str, Any]:
        def select(connection: sqlite3.Connection) -> dict[str, Any]:
            row = connection.execute(
                "SELECT * FROM management_groups WHERE is_primary = 1"
            ).fetchone()
            if row is None:
                row = connection.execute(
                    "SELECT * FROM management_groups WHERE id = ?",
                    (DEFAULT_MANAGEMENT_GROUP_ID,),
                ).fetchone()
            if row is None:
                raise RuntimeError("primary management group is missing")
            return dict(row)

        return await self._read(select)

    async def set_primary_management_group(
        self,
        management_group_id: int,
    ) -> None:
        now = int(time.time())

        def update(connection: sqlite3.Connection) -> None:
            exists = connection.execute(
                "SELECT 1 FROM management_groups WHERE id = ?",
                (management_group_id,),
            ).fetchone()
            if exists is None:
                raise ValueError("management group does not exist")
            connection.execute(
                "UPDATE management_groups SET is_primary = 0 "
                "WHERE is_primary = 1"
            )
            connection.execute(
                "UPDATE management_groups SET is_primary = 1, updated_at = ? "
                "WHERE id = ?",
                (now, management_group_id),
            )

        await self._write(update)

    async def management_group_for_group(self, group_id: int) -> int:
        def select(connection: sqlite3.Connection) -> int:
            row = connection.execute(
                """
                SELECT management_group_id FROM management_group_members
                WHERE group_id = ?
                """,
                (group_id,),
            ).fetchone()
            return (
                int(row["management_group_id"])
                if row is not None
                else DEFAULT_MANAGEMENT_GROUP_ID
            )

        return await self._read(select)

    async def list_management_group_assignments(self) -> dict[int, int]:
        def select(connection: sqlite3.Connection) -> dict[int, int]:
            return {
                int(row["group_id"]): int(row["management_group_id"])
                for row in connection.execute(
                    "SELECT group_id, management_group_id FROM management_group_members"
                )
            }

        return await self._read(select)

    async def set_group_management_group(
        self, *, group_id: int, management_group_id: int, actor_id: int,
    ) -> None:
        await self.set_groups_management_group(
            group_ids=[group_id], management_group_id=management_group_id, actor_id=actor_id,
        )

    async def set_groups_management_group(
        self, *, group_ids: Sequence[int], management_group_id: int, actor_id: int,
    ) -> None:
        now = int(time.time())

        def upsert(connection: sqlite3.Connection, group_id: int) -> None:
            current = connection.execute(
                """
                SELECT management_group_id FROM management_group_members
                WHERE group_id = ?
                """,
                (group_id,),
            ).fetchone()
            previous_id = (
                int(current["management_group_id"])
                if current is not None
                else DEFAULT_MANAGEMENT_GROUP_ID
            )
            if previous_id != management_group_id:
                connection.execute(
                    """
                    UPDATE management_group_settings SET entry_group_id = NULL,
                           updated_at = ?
                    WHERE management_group_id = ? AND entry_group_id = ?
                    """,
                    (now, previous_id, group_id),
                )
                if previous_id == DEFAULT_MANAGEMENT_GROUP_ID:
                    connection.execute(
                        """
                        UPDATE group_settings SET is_website_entry = 0,
                               updated_at = ?
                        WHERE group_id = ? AND is_website_entry = 1
                        """,
                        (now, group_id),
                    )
            if management_group_id == DEFAULT_MANAGEMENT_GROUP_ID:
                connection.execute(
                    "DELETE FROM management_group_members WHERE group_id = ?",
                    (group_id,),
                )
                return
            connection.execute(
                """
                INSERT INTO management_group_members(
                    group_id, management_group_id, updated_by, updated_at
                ) VALUES (?, ?, ?, ?)
                ON CONFLICT(group_id) DO UPDATE SET
                    management_group_id = excluded.management_group_id,
                    updated_by = excluded.updated_by,
                    updated_at = excluded.updated_at
                """,
                (group_id, management_group_id, actor_id, now),
            )

        def update(connection: sqlite3.Connection) -> None:
            for group_id in group_ids:
                upsert(connection, group_id)

        await self._write(update)

    async def delete_management_group(self, management_group_id: int) -> bool:
        if management_group_id == DEFAULT_MANAGEMENT_GROUP_ID:
            raise ValueError("default management group cannot be deleted")

        def delete(connection: sqlite3.Connection) -> bool:
            selected = connection.execute(
                "SELECT is_primary FROM management_groups WHERE id = ?",
                (management_group_id,),
            ).fetchone()
            if selected is not None and bool(selected["is_primary"]):
                raise ValueError("primary management group cannot be deleted")
            member = connection.execute(
                """
                SELECT 1 FROM management_group_members
                WHERE management_group_id = ? LIMIT 1
                """,
                (management_group_id,),
            ).fetchone()
            if member is not None:
                raise ValueError("management group is not empty")
            return connection.execute(
                "DELETE FROM management_groups WHERE id = ?",
                (management_group_id,),
            ).rowcount == 1

        return await self._write(delete)

    async def list_blacklist(
        self,
        limit: int = 20,
        *,
        management_group_id: int = DEFAULT_MANAGEMENT_GROUP_ID,
    ) -> list[dict[str, Any]]:
        def select(connection: sqlite3.Connection) -> list[dict[str, Any]]:
            return [
                dict(row)
                for row in connection.execute(
                    """
                    SELECT * FROM management_group_blacklist
                    WHERE management_group_id = ?
                    ORDER BY created_at DESC LIMIT ?
                    """,
                    (management_group_id, max(1, min(limit, 100))),
                ).fetchall()
            ]

        return await self._read(select)

    async def get_blacklist_ids(
        self,
        management_group_id: int = DEFAULT_MANAGEMENT_GROUP_ID,
    ) -> set[int]:
        def select(connection: sqlite3.Connection) -> set[int]:
            return {
                int(row["user_id"])
                for row in connection.execute(
                    """
                    SELECT user_id FROM management_group_blacklist
                    WHERE management_group_id = ?
                    """,
                    (management_group_id,),
                )
            }

        return await self._read(select)

    async def list_blacklist_ids_by_management_group(
        self,
    ) -> dict[int, frozenset[int]]:
        def select(connection: sqlite3.Connection) -> dict[int, frozenset[int]]:
            values: dict[int, set[int]] = {}
            for row in connection.execute(
                """
                SELECT management_group_id, user_id
                FROM management_group_blacklist
                """
            ):
                values.setdefault(int(row["management_group_id"]), set()).add(
                    int(row["user_id"])
                )
            return {key: frozenset(value) for key, value in values.items()}

        return await self._read(select)

    async def add_blacklist(
        self,
        user_id: int,
        reason: str,
        added_by: int,
        *,
        management_group_id: int = DEFAULT_MANAGEMENT_GROUP_ID,
    ) -> None:
        await self._write(
            lambda connection: connection.execute(
                """
                INSERT OR REPLACE INTO management_group_blacklist(
                    management_group_id, user_id, reason, added_by, created_at
                ) VALUES (?, ?, ?, ?, ?)
                """,
                (
                    management_group_id,
                    user_id,
                    reason,
                    added_by,
                    int(time.time()),
                ),
            )
        )

    async def remove_blacklist(
        self,
        user_id: int,
        *,
        management_group_id: int = DEFAULT_MANAGEMENT_GROUP_ID,
    ) -> bool:
        def delete(connection: sqlite3.Connection) -> bool:
            return connection.execute(
                """
                DELETE FROM management_group_blacklist
                WHERE management_group_id = ? AND user_id = ?
                """,
                (management_group_id, user_id),
            ).rowcount == 1

        return await self._write(delete)

    async def clear_blacklist(
        self,
        management_group_id: int = DEFAULT_MANAGEMENT_GROUP_ID,
    ) -> int:
        def delete(connection: sqlite3.Connection) -> int:
            return connection.execute(
                """
                DELETE FROM management_group_blacklist
                WHERE management_group_id = ?
                """,
                (management_group_id,),
            ).rowcount

        return await self._write(delete)

    async def add_violation(
        self,
        *,
        group_id: int,
        user_id: int,
        issuer_id: int,
        issuer_role: str,
        reason: str,
    ) -> int:
        def insert(connection: sqlite3.Connection) -> int:
            cursor = connection.execute(
                """
                INSERT INTO violations(
                    group_id, user_id, issuer_id, issuer_role, reason, created_at
                ) VALUES (?, ?, ?, ?, ?, ?)
                """,
                (group_id, user_id, issuer_id, issuer_role, reason, int(time.time())),
            )
            return int(cursor.lastrowid)

        return await self._write(insert)

    async def list_violations(
        self,
        *,
        group_id: int | None = None,
        user_id: int,
        active_only: bool = True,
        limit: int = 50,
        oldest_first: bool = False,
    ) -> list[dict[str, Any]]:
        def select(connection: sqlite3.Connection) -> list[dict[str, Any]]:
            clauses = ["user_id = ?"]
            parameters = [user_id]
            if group_id is not None:
                clauses.append("group_id = ?")
                parameters.append(group_id)
            if active_only:
                clauses.append("revoked = 0")
            order = "ASC" if oldest_first else "DESC"
            rows = connection.execute(
                f"""
                SELECT * FROM violations
                WHERE {' AND '.join(clauses)}
                ORDER BY created_at {order}, id {order} LIMIT ?
                """,
                (*parameters, max(1, min(limit, 1000))),
            ).fetchall()
            return [dict(row) for row in rows]

        return await self._read(select)

    async def revoke_violations(
        self,
        violation_ids: Sequence[int],
        *,
        revoked_by: int,
    ) -> int:
        ids = sorted({int(item) for item in violation_ids})
        if not ids:
            return 0
        revoked_at = int(time.time())

        def update(connection: sqlite3.Connection) -> int:
            placeholders = ",".join("?" for _ in ids)
            return connection.execute(
                f"""
                UPDATE violations SET revoked = 1, revoked_by = ?, revoked_at = ?
                WHERE id IN ({placeholders}) AND revoked = 0
                """,
                (revoked_by, revoked_at, *ids),
            ).rowcount

        return await self._write(update)

    async def count_active_violations(
        self,
        *,
        group_id: int | None = None,
        user_id: int | None = None,
    ) -> int:
        def select(connection: sqlite3.Connection) -> int:
            clauses = ["revoked = 0"]
            parameters: list[int] = []
            if group_id is not None:
                clauses.append("group_id = ?")
                parameters.append(group_id)
            if user_id is not None:
                clauses.append("user_id = ?")
                parameters.append(user_id)
            return int(
                connection.execute(
                    f"SELECT COUNT(*) FROM violations WHERE {' AND '.join(clauses)}",
                    parameters,
                ).fetchone()[0]
            )

        return await self._read(select)

    async def list_forbidden_words(
        self,
        group_id: int | None = None,
        *,
        management_group_id: int | None = None,
    ) -> list[dict[str, Any]]:
        def select(connection: sqlite3.Connection) -> list[dict[str, Any]]:
            if group_id is None:
                local_rows = connection.execute(
                    """
                    SELECT * FROM forbidden_words
                    WHERE group_id != 0 ORDER BY group_id, created_at
                    """
                ).fetchall()
            else:
                local_rows = connection.execute(
                    """
                    SELECT * FROM forbidden_words
                    WHERE group_id = ? ORDER BY created_at
                    """,
                    (group_id,),
                ).fetchall()
            scope_id = management_group_id
            if scope_id is None and group_id is not None:
                assignment = connection.execute(
                    """
                    SELECT management_group_id FROM management_group_members
                    WHERE group_id = ?
                    """,
                    (group_id,),
                ).fetchone()
                scope_id = (
                    int(assignment["management_group_id"])
                    if assignment is not None
                    else DEFAULT_MANAGEMENT_GROUP_ID
                )
            if scope_id is None:
                global_rows = connection.execute(
                    """
                    SELECT * FROM management_group_forbidden_words
                    ORDER BY management_group_id, created_at
                    """
                ).fetchall()
            else:
                global_rows = connection.execute(
                    """
                    SELECT * FROM management_group_forbidden_words
                    WHERE management_group_id = ? ORDER BY created_at
                    """,
                    (scope_id,),
                ).fetchall()
            values = []
            for row in local_rows:
                value = dict(row)
                value["management_group_id"] = None
                values.append(value)
            for row in global_rows:
                value = dict(row)
                value["id"] = -int(value["id"])
                value["group_id"] = 0
                values.append(value)
            return values

        return await self._read(select)

    async def add_forbidden_word(
        self,
        *,
        group_id: int,
        word: str,
        normalized_word: str,
        added_by: int,
        management_group_id: int = DEFAULT_MANAGEMENT_GROUP_ID,
    ) -> int:
        if group_id == 0:
            def upsert_global(connection: sqlite3.Connection) -> int:
                connection.execute(
                    """
                    INSERT INTO management_group_forbidden_words(
                        management_group_id, word, normalized_word,
                        added_by, created_at
                    ) VALUES (?, ?, ?, ?, ?)
                    ON CONFLICT(management_group_id, normalized_word)
                    DO UPDATE SET word = excluded.word,
                                  added_by = excluded.added_by,
                                  created_at = excluded.created_at
                    """,
                    (
                        management_group_id,
                        word,
                        normalized_word,
                        added_by,
                        int(time.time()),
                    ),
                )
                row = connection.execute(
                    """
                    SELECT id FROM management_group_forbidden_words
                    WHERE management_group_id = ? AND normalized_word = ?
                    """,
                    (management_group_id, normalized_word),
                ).fetchone()
                return int(row["id"])

            return await self._write(upsert_global)

        def insert(connection: sqlite3.Connection) -> int:
            cursor = connection.execute(
                """
                INSERT INTO forbidden_words(
                    group_id, word, normalized_word, added_by, created_at
                ) VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(group_id, normalized_word) DO UPDATE SET
                    word = excluded.word, added_by = excluded.added_by,
                    created_at = excluded.created_at
                """,
                (group_id, word, normalized_word, added_by, int(time.time())),
            )
            if cursor.lastrowid:
                return int(cursor.lastrowid)
            row = connection.execute(
                "SELECT id FROM forbidden_words WHERE group_id = ? AND normalized_word = ?",
                (group_id, normalized_word),
            ).fetchone()
            return int(row["id"])

        return await self._write(insert)

    async def delete_forbidden_word(
        self,
        *,
        group_id: int,
        normalized_word: str,
        everywhere: bool = False,
        management_group_id: int = DEFAULT_MANAGEMENT_GROUP_ID,
    ) -> int:
        def delete(connection: sqlite3.Connection) -> int:
            if everywhere:
                if management_group_id == DEFAULT_MANAGEMENT_GROUP_ID:
                    local = connection.execute(
                        """
                        DELETE FROM forbidden_words
                        WHERE normalized_word = ?
                          AND group_id NOT IN (
                              SELECT group_id FROM management_group_members
                          )
                        """,
                        (normalized_word,),
                    ).rowcount
                else:
                    local = connection.execute(
                        """
                        DELETE FROM forbidden_words
                        WHERE normalized_word = ?
                          AND group_id IN (
                              SELECT group_id FROM management_group_members
                              WHERE management_group_id = ?
                          )
                        """,
                        (normalized_word, management_group_id),
                    ).rowcount
                global_count = connection.execute(
                    """
                    DELETE FROM management_group_forbidden_words
                    WHERE management_group_id = ? AND normalized_word = ?
                    """,
                    (management_group_id, normalized_word),
                ).rowcount
                return local + global_count
            if group_id == 0:
                return connection.execute(
                    """
                    DELETE FROM management_group_forbidden_words
                    WHERE management_group_id = ? AND normalized_word = ?
                    """,
                    (management_group_id, normalized_word),
                ).rowcount
            return connection.execute(
                """
                DELETE FROM forbidden_words
                WHERE group_id = ? AND normalized_word = ?
                """,
                (group_id, normalized_word),
            ).rowcount

        return await self._write(delete)

    async def list_whitelist(self, group_id: int) -> list[dict[str, Any]]:
        def select(connection: sqlite3.Connection) -> list[dict[str, Any]]:
            return [
                dict(row)
                for row in connection.execute(
                    "SELECT * FROM detection_whitelist WHERE group_id = ? ORDER BY user_id",
                    (group_id,),
                ).fetchall()
            ]

        return await self._read(select)

    async def add_whitelist(self, group_id: int, user_id: int, added_by: int) -> None:
        await self._write(
            lambda connection: connection.execute(
                """
                INSERT OR REPLACE INTO detection_whitelist(
                    group_id, user_id, added_by, created_at
                ) VALUES (?, ?, ?, ?)
                """,
                (group_id, user_id, added_by, int(time.time())),
            )
        )

    async def remove_whitelist(self, group_id: int, user_id: int) -> bool:
        def delete(connection: sqlite3.Connection) -> bool:
            return connection.execute(
                "DELETE FROM detection_whitelist WHERE group_id = ? AND user_id = ?",
                (group_id, user_id),
            ).rowcount == 1

        return await self._write(delete)

    async def get_whitelist_pairs(self) -> set[tuple[int, int]]:
        def select(connection: sqlite3.Connection) -> set[tuple[int, int]]:
            return {
                (int(row["group_id"]), int(row["user_id"]))
                for row in connection.execute(
                    "SELECT group_id, user_id FROM detection_whitelist"
                )
            }

        return await self._read(select)

    async def set_group_lock(self, group_id: int, unlock_at: int, actor_id: int) -> None:
        await self._write(
            lambda connection: connection.execute(
                """
                INSERT INTO group_locks(group_id, unlock_at, actor_id, updated_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(group_id) DO UPDATE SET
                    unlock_at = excluded.unlock_at, actor_id = excluded.actor_id,
                    updated_at = excluded.updated_at
                """,
                (group_id, unlock_at, actor_id, int(time.time())),
            )
        )

    async def delete_group_lock(self, group_id: int) -> bool:
        return await self._delete_by_key("group_locks", "group_id", group_id)

    async def list_group_locks(self) -> list[dict[str, Any]]:
        return await self._list_table("group_locks", "unlock_at")

    async def get_group_lock(self, group_id: int) -> dict[str, Any] | None:
        def select(connection: sqlite3.Connection) -> dict[str, Any] | None:
            row = connection.execute(
                "SELECT * FROM group_locks WHERE group_id = ?",
                (group_id,),
            ).fetchone()
            return None if row is None else dict(row)

        return await self._read(select)

    async def set_group_whole_mute_state(
        self,
        *,
        group_id: int,
        is_mute: bool,
        operator_id: int,
        verification_mode_before_mute: str | None = None,
    ) -> None:
        updated_at = int(time.time())

        def write(connection: sqlite3.Connection) -> None:
            if is_mute:
                connection.execute(
                    """
                    INSERT INTO group_whole_mute_states(
                        group_id, operator_id, updated_at,
                        verification_mode_before_mute
                    ) VALUES (?, ?, ?, ?)
                    ON CONFLICT(group_id) DO UPDATE SET
                        operator_id = excluded.operator_id,
                        updated_at = excluded.updated_at,
                        verification_mode_before_mute = COALESCE(
                            group_whole_mute_states.verification_mode_before_mute,
                            excluded.verification_mode_before_mute
                        )
                    """,
                    (
                        group_id,
                        operator_id,
                        updated_at,
                        verification_mode_before_mute,
                    ),
                )
            else:
                connection.execute(
                    "DELETE FROM group_whole_mute_states WHERE group_id = ?",
                    (group_id,),
                )

        await self._write(write)

    async def is_group_whole_muted(
        self,
        group_id: int,
        *,
        now: int | None = None,
    ) -> bool:
        current = int(time.time()) if now is None else now

        def select(connection: sqlite3.Connection) -> bool:
            if connection.execute(
                "SELECT 1 FROM group_whole_mute_states WHERE group_id = ?",
                (group_id,),
            ).fetchone() is not None:
                return True
            row = connection.execute(
                "SELECT unlock_at FROM group_locks WHERE group_id = ?",
                (group_id,),
            ).fetchone()
            return row is not None and int(row["unlock_at"]) > current

        return await self._read(select)

    async def get_join_review_setting(self, group_id: int) -> dict[str, Any]:
        def operation(connection: sqlite3.Connection) -> dict[str, Any]:
            row = connection.execute(
                "SELECT * FROM join_review_settings WHERE group_id = ?", (group_id,)
            ).fetchone()
            return dict(row) if row is not None else {
                "group_id": group_id,
                "enabled": 0,
                "answer_pattern": "",
                "failure_action": "ignore",
                "notify_user_id": None,
            }

        return await self._read(operation)

    async def set_join_review_setting(
        self,
        group_id: int,
        *,
        enabled: bool,
        answer_pattern: str,
        failure_action: str,
        notify_user_id: int | None,
        updated_by: int,
    ) -> None:
        if failure_action not in {"ignore", "notify", "reject", "blacklist"}:
            raise ValueError("invalid join review failure action")
        if enabled and not answer_pattern:
            raise ValueError("join review requires an answer pattern")
        if notify_user_id is not None and notify_user_id <= 0:
            raise ValueError("invalid join review notification target")
        await self._write(lambda connection: connection.execute(
            """
            INSERT INTO join_review_settings(
                group_id, enabled, answer_pattern, failure_action,
                notify_user_id, updated_by, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(group_id) DO UPDATE SET
                enabled = excluded.enabled,
                answer_pattern = excluded.answer_pattern,
                failure_action = excluded.failure_action,
                notify_user_id = excluded.notify_user_id,
                updated_by = excluded.updated_by,
                updated_at = excluded.updated_at
            """,
            (group_id, int(enabled), answer_pattern, failure_action,
             notify_user_id, updated_by, int(time.time())),
        ).rowcount)

    async def get_verification_setting(self, group_id: int) -> dict[str, Any]:
        def select(connection: sqlite3.Connection) -> dict[str, Any]:
            row = connection.execute(
                "SELECT * FROM join_verification_settings WHERE group_id = ?",
                (group_id,),
            ).fetchone()
            if row is not None:
                return dict(row)
            return self._default_verification_setting(group_id)

        return await self._read(select)

    @staticmethod
    def _default_verification_setting(group_id: int) -> dict[str, Any]:
        return {
            "group_id": group_id,
            "mode": "off",
            "timeout_seconds": 300,
            "reject_add_request": 0,
            "updated_by": 0,
            "updated_at": 0,
        }

    async def set_verification_setting(
        self,
        *,
        group_id: int,
        mode: str,
        timeout_seconds: int,
        reject_add_request: bool,
        updated_by: int,
    ) -> None:
        if mode not in {"off", "group", "private"}:
            raise ValueError("invalid verification mode")
        if not 60 <= timeout_seconds <= 3_600:
            raise ValueError("invalid verification timeout")
        updated_at = int(time.time())

        def upsert(connection: sqlite3.Connection) -> None:
            connection.execute(
                """
                INSERT INTO join_verification_settings(
                    group_id, mode, timeout_seconds, reject_add_request,
                    updated_by, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(group_id) DO UPDATE SET
                    mode = excluded.mode,
                    timeout_seconds = excluded.timeout_seconds,
                    reject_add_request = excluded.reject_add_request,
                    updated_by = excluded.updated_by,
                    updated_at = excluded.updated_at
                """,
                (
                    group_id,
                    mode,
                    timeout_seconds,
                    int(reject_add_request),
                    updated_by,
                    updated_at,
                ),
            )
            connection.execute(
                """
                UPDATE group_whole_mute_states
                SET verification_mode_before_mute = NULL
                WHERE group_id = ?
                """,
                (group_id,),
            )

        await self._write(upsert)

    async def downgrade_group_verification_to_private(
        self,
        *,
        group_id: int,
        updated_by: int,
    ) -> bool:
        """Switch an active group-mode verification setting to private mode."""

        updated_at = int(time.time())

        def update(connection: sqlite3.Connection) -> bool:
            cursor = connection.execute(
                """
                UPDATE join_verification_settings
                SET mode = 'private', updated_by = ?, updated_at = ?
                WHERE group_id = ? AND mode = 'group'
                """,
                (updated_by, updated_at, group_id),
            )
            if cursor.rowcount == 1:
                connection.execute(
                    """
                    UPDATE group_whole_mute_states
                    SET verification_mode_before_mute = 'group'
                    WHERE group_id = ?
                    """,
                    (group_id,),
                )
            return cursor.rowcount == 1

        return await self._write(update)

    async def restore_group_verification_from_whole_mute(
        self,
        *,
        group_id: int,
        updated_by: int,
    ) -> bool:
        """Restore group-mode verification saved before whole-group mute."""

        updated_at = int(time.time())

        def update(connection: sqlite3.Connection) -> bool:
            state = connection.execute(
                """
                SELECT verification_mode_before_mute
                FROM group_whole_mute_states
                WHERE group_id = ?
                """,
                (group_id,),
            ).fetchone()
            if state is None or state["verification_mode_before_mute"] != "group":
                return False
            cursor = connection.execute(
                """
                UPDATE join_verification_settings
                SET mode = 'group', updated_by = ?, updated_at = ?
                WHERE group_id = ? AND mode = 'private'
                """,
                (updated_by, updated_at, group_id),
            )
            return cursor.rowcount == 1

        return await self._write(update)

    async def list_verification_questions(
        self,
        group_id: int,
    ) -> list[dict[str, Any]]:
        def select(connection: sqlite3.Connection) -> list[dict[str, Any]]:
            return [
                dict(row)
                for row in connection.execute(
                    "SELECT * FROM join_verification_questions WHERE group_id = ? ORDER BY id",
                    (group_id,),
                ).fetchall()
            ]

        return await self._read(select)

    async def count_verification_questions(self, group_id: int) -> int:
        def select(connection: sqlite3.Connection) -> int:
            return int(
                connection.execute(
                    "SELECT COUNT(*) FROM join_verification_questions WHERE group_id = ?",
                    (group_id,),
                ).fetchone()[0]
            )

        return await self._read(select)

    async def get_verification_easter_egg_trigger_count(self, group_id: int) -> int:
        def select(connection: sqlite3.Connection) -> int:
            row = connection.execute(
                """
                SELECT trigger_count
                FROM join_verification_easter_egg_stats
                WHERE group_id = ?
                """,
                (group_id,),
            ).fetchone()
            return 0 if row is None else int(row["trigger_count"])

        return await self._read(select)

    async def increment_verification_easter_egg_trigger_count(
        self,
        group_id: int,
    ) -> int:
        triggered_at = int(time.time())

        def increment(connection: sqlite3.Connection) -> int:
            connection.execute(
                """
                INSERT INTO join_verification_easter_egg_stats(
                    group_id, trigger_count, last_triggered_at
                ) VALUES (?, 1, ?)
                ON CONFLICT(group_id) DO UPDATE SET
                    trigger_count = trigger_count + 1,
                    last_triggered_at = excluded.last_triggered_at
                """,
                (group_id, triggered_at),
            )
            row = connection.execute(
                """
                SELECT trigger_count
                FROM join_verification_easter_egg_stats
                WHERE group_id = ?
                """,
                (group_id,),
            ).fetchone()
            return int(row["trigger_count"])

        return await self._write(increment)

    async def add_verification_question(
        self,
        *,
        group_id: int,
        prompt: str,
        answer_hashes_json: str,
        added_by: int,
        maximum: int = 100,
    ) -> int:
        created_at = int(time.time())

        def insert(connection: sqlite3.Connection) -> int:
            count = int(
                connection.execute(
                    "SELECT COUNT(*) FROM join_verification_questions WHERE group_id = ?",
                    (group_id,),
                ).fetchone()[0]
            )
            if count >= maximum:
                raise ValueError("verification question limit reached")
            cursor = connection.execute(
                """
                INSERT INTO join_verification_questions(
                    group_id, prompt, answer_hashes_json, added_by, created_at
                ) VALUES (?, ?, ?, ?, ?)
                """,
                (group_id, prompt, answer_hashes_json, added_by, created_at),
            )
            return int(cursor.lastrowid)

        return await self._write(insert)

    async def delete_verification_question(
        self,
        *,
        group_id: int,
        question_id: int,
    ) -> bool:
        def delete(connection: sqlite3.Connection) -> bool:
            return connection.execute(
                "DELETE FROM join_verification_questions WHERE group_id = ? AND id = ?",
                (group_id, question_id),
            ).rowcount == 1

        return await self._write(delete)

    async def create_verification_challenge(
        self,
        *,
        bot_id: int,
        group_id: int,
        user_id: int,
        mode: str,
        prompt: str,
        answer_hashes_json: str,
        created_at: int,
        expires_at: int,
        reject_add_request: bool,
        operation_id: str,
    ) -> int | None:
        def insert(connection: sqlite3.Connection) -> int | None:
            cursor = connection.execute(
                """
                INSERT OR IGNORE INTO join_verification_challenges(
                    bot_id, group_id, user_id, mode, prompt,
                    answer_hashes_json, created_at, expires_at,
                    reject_add_request, operation_id
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    bot_id,
                    group_id,
                    user_id,
                    mode,
                    prompt,
                    answer_hashes_json,
                    created_at,
                    expires_at,
                    int(reject_add_request),
                    operation_id,
                ),
            )
            return int(cursor.lastrowid) if cursor.rowcount == 1 else None

        return await self._write(insert)

    async def get_verification_challenge(
        self,
        challenge_id: int,
    ) -> dict[str, Any] | None:
        def select(connection: sqlite3.Connection) -> dict[str, Any] | None:
            row = connection.execute(
                "SELECT * FROM join_verification_challenges WHERE id = ?",
                (challenge_id,),
            ).fetchone()
            return dict(row) if row is not None else None

        return await self._read(select)

    async def find_verification_challenge(
        self,
        *,
        bot_id: int,
        group_id: int,
        user_id: int,
    ) -> dict[str, Any] | None:
        def select(connection: sqlite3.Connection) -> dict[str, Any] | None:
            row = connection.execute(
                """
                SELECT * FROM join_verification_challenges
                WHERE bot_id = ? AND group_id = ? AND user_id = ?
                """,
                (bot_id, group_id, user_id),
            ).fetchone()
            return dict(row) if row is not None else None

        return await self._read(select)

    async def list_verification_challenges(
        self,
        *,
        bot_id: int | None = None,
        group_id: int | None = None,
        user_id: int | None = None,
        states: Sequence[str] | None = None,
    ) -> list[dict[str, Any]]:
        def select(connection: sqlite3.Connection) -> list[dict[str, Any]]:
            clauses: list[str] = []
            parameters: list[Any] = []
            if bot_id is not None:
                clauses.append("bot_id = ?")
                parameters.append(bot_id)
            if group_id is not None:
                clauses.append("group_id = ?")
                parameters.append(group_id)
            if user_id is not None:
                clauses.append("user_id = ?")
                parameters.append(user_id)
            if states:
                clauses.append(f"state IN ({','.join('?' for _ in states)})")
                parameters.extend(states)
            where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
            rows = connection.execute(
                f"SELECT * FROM join_verification_challenges {where} ORDER BY created_at, id",
                parameters,
            ).fetchall()
            return [dict(row) for row in rows]

        return await self._read(select)

    async def count_verification_challenges(self, group_id: int) -> int:
        def select(connection: sqlite3.Connection) -> int:
            return int(
                connection.execute(
                    "SELECT COUNT(*) FROM join_verification_challenges WHERE group_id = ?",
                    (group_id,),
                ).fetchone()[0]
            )

        return await self._read(select)

    async def transition_verification_challenge(
        self,
        *,
        challenge_id: int,
        from_states: Sequence[str],
        to_state: str,
    ) -> bool:
        if not from_states:
            raise ValueError("from_states cannot be empty")

        def update(connection: sqlite3.Connection) -> bool:
            cursor = connection.execute(
                f"""
                UPDATE join_verification_challenges SET state = ?
                WHERE id = ? AND state IN ({','.join('?' for _ in from_states)})
                """,
                [to_state, challenge_id, *from_states],
            )
            return cursor.rowcount == 1

        return await self._write(update)

    async def claim_verification_pass(self, challenge_id: int, *, now: int) -> bool:
        def update(connection: sqlite3.Connection) -> bool:
            cursor = connection.execute(
                """
                UPDATE join_verification_challenges SET state = 'passing'
                WHERE id = ? AND state = 'pending' AND expires_at > ?
                """,
                (challenge_id, now),
            )
            return cursor.rowcount == 1

        return await self._write(update)

    async def claim_verification_timeout(
        self,
        challenge_id: int,
        *,
        now: int,
    ) -> bool:
        def update(connection: sqlite3.Connection) -> bool:
            cursor = connection.execute(
                """
                UPDATE join_verification_challenges SET state = 'timing_out'
                WHERE id = ? AND state = 'pending' AND expires_at <= ?
                """,
                (challenge_id, now),
            )
            return cursor.rowcount == 1

        return await self._write(update)

    async def update_verification_challenge(
        self,
        challenge_id: int,
        **values: Any,
    ) -> None:
        allowed = {"muted", "kick_done", "welcome_sent"}
        if not values or not set(values) <= allowed:
            raise ValueError("invalid verification challenge update")
        assignments = ", ".join(f"{key} = ?" for key in values)
        parameters = [
            int(value) if isinstance(value, bool) else value
            for value in values.values()
        ]
        parameters.append(challenge_id)
        await self._write(
            lambda connection: connection.execute(
                f"UPDATE join_verification_challenges SET {assignments} WHERE id = ?",
                parameters,
            )
        )

    async def increment_verification_attempts(self, challenge_id: int) -> int | None:
        def update(connection: sqlite3.Connection) -> int | None:
            cursor = connection.execute(
                """
                UPDATE join_verification_challenges
                SET wrong_attempts = wrong_attempts + 1
                WHERE id = ? AND state = 'pending'
                """,
                (challenge_id,),
            )
            if cursor.rowcount != 1:
                return None
            row = connection.execute(
                "SELECT wrong_attempts FROM join_verification_challenges WHERE id = ?",
                (challenge_id,),
            ).fetchone()
            return int(row["wrong_attempts"])

        return await self._write(update)

    async def add_verification_message(
        self,
        *,
        challenge_id: int,
        group_id: int,
        message_seq: int,
        kind: str,
    ) -> None:
        await self._write(
            lambda connection: connection.execute(
                """
                INSERT OR IGNORE INTO join_verification_messages(
                    challenge_id, group_id, message_seq, kind
                ) VALUES (?, ?, ?, ?)
                """,
                (challenge_id, group_id, message_seq, kind),
            )
        )

    async def list_verification_messages(
        self,
        challenge_id: int,
        *,
        unrecalled_only: bool = False,
    ) -> list[dict[str, Any]]:
        def select(connection: sqlite3.Connection) -> list[dict[str, Any]]:
            where = "AND recalled = 0" if unrecalled_only else ""
            return [
                dict(row)
                for row in connection.execute(
                    f"""
                    SELECT * FROM join_verification_messages
                    WHERE challenge_id = ? {where} ORDER BY id
                    """,
                    (challenge_id,),
                ).fetchall()
            ]

        return await self._read(select)

    async def mark_verification_message_recalled(self, message_id: int) -> None:
        await self._write(
            lambda connection: connection.execute(
                "UPDATE join_verification_messages SET recalled = 1 WHERE id = ?",
                (message_id,),
            )
        )

    async def delete_verification_challenge(self, challenge_id: int) -> bool:
        def delete(connection: sqlite3.Connection) -> bool:
            return connection.execute(
                "DELETE FROM join_verification_challenges WHERE id = ?",
                (challenge_id,),
            ).rowcount == 1

        return await self._write(delete)

    async def get_global_settings(
        self,
        management_group_id: int = DEFAULT_MANAGEMENT_GROUP_ID,
    ) -> dict[str, Any]:
        def select(connection: sqlite3.Connection) -> dict[str, Any]:
            row = connection.execute(
                """
                SELECT * FROM management_group_settings
                WHERE management_group_id = ?
                """,
                (management_group_id,),
            ).fetchone()
            if row is None:
                raise RuntimeError("management_group_settings row is missing")
            return dict(row)

        return await self._read(select)

    async def list_global_settings(self) -> dict[int, dict[str, Any]]:
        def select(connection: sqlite3.Connection) -> dict[int, dict[str, Any]]:
            return {
                int(row["management_group_id"]): dict(row)
                for row in connection.execute(
                    "SELECT * FROM management_group_settings"
                )
            }

        return await self._read(select)

    async def update_global_settings(
        self,
        management_group_id: int = DEFAULT_MANAGEMENT_GROUP_ID,
        **values: Any,
    ) -> None:
        allowed = {
            "forbidden_sync_enabled",
            "welcome_text",
            "welcome_enabled",
        }
        if not values or not set(values) <= allowed:
            raise ValueError("invalid global setting")
        assignments = ", ".join(f"{key} = ?" for key in values)
        parameters = [
            int(value) if isinstance(value, bool) else value
            for value in values.values()
        ]
        parameters.append(int(time.time()))

        def update(connection: sqlite3.Connection) -> None:
            connection.execute(
                f"""
                UPDATE management_group_settings
                SET {assignments}, updated_at = ?
                WHERE management_group_id = ?
                """,
                (*parameters, management_group_id),
            )

        await self._write(update)

    async def get_website_feed_cursor(self) -> str | None:
        def select(connection: sqlite3.Connection) -> str | None:
            row = connection.execute(
                "SELECT cursor FROM website_feed_state WHERE feed_key = 'default'"
            ).fetchone()
            return None if row is None else str(row["cursor"])

        return await self._read(select)

    async def initialize_website_feed_cursor(
        self,
        cursor: str,
        *,
        initialized_at: int | None = None,
    ) -> bool:
        timestamp = int(time.time()) if initialized_at is None else initialized_at

        def insert(connection: sqlite3.Connection) -> bool:
            return connection.execute(
                """
                INSERT OR IGNORE INTO website_feed_state(
                    feed_key, cursor, initialized_at, updated_at
                ) VALUES ('default', ?, ?, ?)
                """,
                (cursor, timestamp, timestamp),
            ).rowcount == 1

        return await self._write(insert)

    async def ingest_website_event_page(
        self,
        *,
        expected_cursor: str,
        next_cursor: str,
        events: Sequence[dict[str, Any]],
        group_ids: set[int],
        received_at: int | None = None,
    ) -> int:
        timestamp = int(time.time()) if received_at is None else received_at

        def ingest(connection: sqlite3.Connection) -> int:
            state = connection.execute(
                "SELECT cursor FROM website_feed_state WHERE feed_key = 'default'"
            ).fetchone()
            if state is None:
                raise RuntimeError("website feed cursor is not initialized")
            if str(state["cursor"]) != expected_cursor:
                raise RuntimeError("website feed cursor changed concurrently")

            inserted = 0
            for event in events:
                values = (
                    str(event["type"]),
                    str(event["title"]),
                    event.get("summary"),
                    event.get("markdown"),
                    str(event["url"]),
                    event.get("version"),
                    int(event["published_at"]),
                )
                existing = connection.execute(
                    """
                    SELECT event_type, title, summary, markdown, url, version, published_at
                    FROM website_notification_events
                    WHERE event_id = ?
                    """,
                    (str(event["id"]),),
                ).fetchone()
                if existing is not None:
                    stored = tuple(existing[key] for key in (
                        "event_type", "title", "summary", "markdown", "url", "version",
                        "published_at",
                    ))
                    if stored != values:
                        raise ValueError(
                            f"website event content changed: {event['id']}"
                        )
                    continue

                event_id = str(event["id"])
                connection.execute(
                    """
                    INSERT INTO website_notification_events(
                        event_id, event_type, title, summary, markdown, url, version,
                        published_at, source_cursor, received_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (event_id, *values, next_cursor, timestamp),
                )
                for group_id in sorted(group_ids):
                    connection.execute(
                        """
                        INSERT INTO website_notification_deliveries(
                            event_id, group_id, next_attempt_at
                        ) VALUES (?, ?, ?)
                        """,
                        (event_id, group_id, timestamp),
                    )
                inserted += 1

            connection.execute(
                """
                UPDATE website_feed_state
                SET cursor = ?, updated_at = ?
                WHERE feed_key = 'default'
                """,
                (next_cursor, timestamp),
            )
            return inserted

        return await self._write(ingest)

    async def cancel_website_deliveries_outside_groups(
        self,
        group_ids: set[int],
        *,
        cancelled_at: int | None = None,
    ) -> int:
        timestamp = int(time.time()) if cancelled_at is None else cancelled_at

        def cancel(connection: sqlite3.Connection) -> int:
            if group_ids:
                placeholders = ", ".join("?" for _ in group_ids)
                return connection.execute(
                    f"""
                    UPDATE website_notification_deliveries
                    SET status = 'cancelled', cancelled_at = ?, last_error = NULL
                    WHERE status = 'pending'
                      AND group_id NOT IN ({placeholders})
                    """,
                    (timestamp, *sorted(group_ids)),
                ).rowcount
            return connection.execute(
                """
                UPDATE website_notification_deliveries
                SET status = 'cancelled', cancelled_at = ?, last_error = NULL
                WHERE status = 'pending'
                """,
                (timestamp,),
            ).rowcount

        return await self._write(cancel)

    async def list_ready_website_deliveries(
        self,
        *,
        now: int | None = None,
    ) -> list[dict[str, Any]]:
        current_time = int(time.time()) if now is None else now

        def select(connection: sqlite3.Connection) -> list[dict[str, Any]]:
            return [
                dict(row)
                for row in connection.execute(
                    """
                    SELECT d.event_id, d.group_id, d.attempts,
                           e.local_sequence, e.event_type, e.title, e.summary, e.markdown,
                           e.url, e.version, e.published_at
                    FROM website_notification_deliveries AS d
                    JOIN website_notification_events AS e
                      ON e.event_id = d.event_id
                    WHERE d.status = 'pending'
                      AND d.next_attempt_at <= ?
                      AND NOT EXISTS (
                          SELECT 1
                          FROM website_notification_deliveries AS older_d
                          JOIN website_notification_events AS older_e
                            ON older_e.event_id = older_d.event_id
                          WHERE older_d.group_id = d.group_id
                            AND older_d.status = 'pending'
                            AND older_e.local_sequence < e.local_sequence
                      )
                    ORDER BY e.local_sequence, d.group_id
                    """,
                    (current_time,),
                ).fetchall()
            ]

        return await self._read(select)

    async def mark_website_delivery_sent(
        self,
        *,
        event_id: str,
        group_id: int,
        sent_at: int | None = None,
    ) -> bool:
        timestamp = int(time.time()) if sent_at is None else sent_at

        def update(connection: sqlite3.Connection) -> bool:
            return connection.execute(
                """
                UPDATE website_notification_deliveries
                SET status = 'sent', sent_at = ?, last_error = NULL
                WHERE event_id = ? AND group_id = ? AND status = 'pending'
                """,
                (timestamp, event_id, group_id),
            ).rowcount == 1

        return await self._write(update)

    async def mark_website_delivery_failed(
        self,
        *,
        event_id: str,
        group_id: int,
        next_attempt_at: int,
        error: str,
    ) -> int:
        def update(connection: sqlite3.Connection) -> int:
            changed = connection.execute(
                """
                UPDATE website_notification_deliveries
                SET attempts = attempts + 1,
                    next_attempt_at = ?, last_error = ?
                WHERE event_id = ? AND group_id = ? AND status = 'pending'
                """,
                (next_attempt_at, error[:240], event_id, group_id),
            ).rowcount
            if changed != 1:
                raise RuntimeError("website delivery is no longer pending")
            row = connection.execute(
                """
                SELECT attempts FROM website_notification_deliveries
                WHERE event_id = ? AND group_id = ?
                """,
                (event_id, group_id),
            ).fetchone()
            return int(row["attempts"])

        return await self._write(update)

    async def get_website_delivery(
        self,
        event_id: str,
        group_id: int,
    ) -> dict[str, Any] | None:
        def select(connection: sqlite3.Connection) -> dict[str, Any] | None:
            row = connection.execute(
                """
                SELECT * FROM website_notification_deliveries
                WHERE event_id = ? AND group_id = ?
                """,
                (event_id, group_id),
            ).fetchone()
            return None if row is None else dict(row)

        return await self._read(select)

    async def system_status(self) -> dict[str, int]:
        tables = (
            "messages", "analysis_reports", "group_snapshots",
            "member_snapshots", "audit_logs", "violations",
            "global_blacklist", "forbidden_words",
            "management_groups", "management_group_members",
            "management_group_blacklist", "management_group_forbidden_words",
            "website_notification_events", "website_notification_deliveries",
            "qa_entries", "qa_group_settings", "join_review_settings",
            "response_blocked_users",
        )

        def select(connection: sqlite3.Connection) -> dict[str, int]:
            return {
                table: int(connection.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0])
                for table in tables
            }

        return await self._read(select)

    async def _list_table(
        self,
        table: str,
        order_by: str,
    ) -> list[dict[str, Any]]:
        allowed = {
            "super_admins": {"created_at DESC"},
            "group_aliases": {"group_id"},
            "group_locks": {"unlock_at"},
        }
        if order_by not in allowed.get(table, set()):
            raise ValueError("invalid table ordering")

        def select(connection: sqlite3.Connection) -> list[dict[str, Any]]:
            return [
                dict(row)
                for row in connection.execute(
                    f"SELECT * FROM {table} ORDER BY {order_by}"
                ).fetchall()
            ]

        return await self._read(select)

    async def _delete_by_key(self, table: str, column: str, value: int) -> bool:
        allowed = {
            ("super_admins", "user_id"),
            ("group_aliases", "group_id"),
            ("global_blacklist", "user_id"),
            ("group_locks", "group_id"),
        }
        if (table, column) not in allowed:
            raise ValueError("invalid delete target")

        def delete(connection: sqlite3.Connection) -> bool:
            return connection.execute(
                f"DELETE FROM {table} WHERE {column} = ?", (value,)
            ).rowcount == 1

        return await self._write(delete)


plugin_config = get_plugin_config(Config)
store = Database(plugin_config.message_database_path)
